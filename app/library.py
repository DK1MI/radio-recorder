"""Recordings on disk: browsing, ZIP download, deletion."""
import os
import re
import shutil
import unicodedata
import zipfile
from pathlib import Path

from . import db
from .config import RECORDINGS_DIR
from .tagging import read_tags

AUDIO_EXT = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wav"}
MIME = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg",
        ".opus": "audio/ogg", ".flac": "audio/flac", ".wav": "audio/wav"}


# a new copy must be this much longer to replace an existing copy of the same completeness
LONGER_BY = 3.0


def song_key(artist: str, title: str) -> str | None:
    def norm(x):
        x = unicodedata.normalize("NFKC", x or "").casefold()
        return re.sub(r"\s+", " ", x).strip(" \t-–—_.,;:'\"")
    a, t = norm(artist), norm(title)
    return f"{a}\x1f{t}" if t else None


def _score(partial, duration):
    return (0 if partial else 1, float(duration or 0))


def is_better(new: tuple, old: tuple) -> bool:
    """Scores are (complete, duration): complete beats incomplete, then longer wins."""
    if new[0] != old[0]:
        return new[0] > old[0]
    return new[1] > old[1] + LONGER_BY


def best_copy(key: str):
    """The best existing recording of a song, or None. Forgets index rows of vanished files."""
    best = None
    for r in db.query("SELECT * FROM recordings WHERE song_key=? ORDER BY id", (key,)):
        if not (RECORDINGS_DIR / r["path"]).exists():
            db.execute("DELETE FROM recordings WHERE id=?", (r["id"],))
            continue
        if best is None or is_better(_score(r["partial"], r["duration"]), _score(best["partial"], best["duration"])):
            best = r
    return best


def replace_copy(old_path: str, new_path: str):
    """Delete an inferior copy; playlists that contained it now point to the new one."""
    db.execute("UPDATE playlist_items SET path=? WHERE path=?", (new_path, old_path))
    db.execute("DELETE FROM recordings WHERE path=?", (old_path,))
    p = RECORDINGS_DIR / old_path
    p.unlink(missing_ok=True)
    _prune_empty(p.parent)


def remove_duplicates():
    """Keep the best copy of every song in the library; returns (files removed, bytes freed)."""
    removed, freed = 0, 0
    keys = db.query("SELECT song_key FROM recordings WHERE song_key IS NOT NULL "
                    "GROUP BY song_key HAVING COUNT(*) > 1")
    for k in keys:
        best = best_copy(k["song_key"])
        if not best:
            continue
        for r in db.query("SELECT * FROM recordings WHERE song_key=? AND id != ?", (k["song_key"], best["id"])):
            freed += r["size"] or 0
            removed += 1
            replace_copy(r["path"], best["path"])
    return removed, freed


class BadPath(Exception):
    pass


def resolve(rel: str) -> Path:
    """Map a library-relative path to disk, refusing anything outside the library."""
    rel = (rel or "").strip("/")
    root = RECORDINGS_DIR.resolve()
    p = (root / rel).resolve()
    if p != root and root not in p.parents:
        raise BadPath(rel)
    if any(part.startswith(".") for part in p.relative_to(root).parts):
        raise BadPath(rel)
    return p


def rel(p: Path) -> str:
    return p.resolve().relative_to(RECORDINGS_DIR.resolve()).as_posix()


def _meta_for(paths):
    if not paths:
        return {}
    out = {}
    paths = list(paths)
    for i in range(0, len(paths), 500):
        chunk = paths[i:i + 500]
        rows = db.query(f"SELECT * FROM recordings WHERE path IN ({','.join('?' * len(chunk))})", chunk)
        out.update({r["path"]: r for r in rows})
    return out


def file_entry(p: Path, meta: dict | None):
    st = p.stat()
    r = rel(p)
    if meta:
        return {"type": "file", "path": r, "name": p.name, "size": st.st_size, "mtime": st.st_mtime,
                "artist": meta["artist"] or "", "title": meta["title"] or "",
                "station": meta["station_name"] or "", "duration": meta["duration"] or 0,
                "partial": bool(meta["partial"]), "started_at": meta["started_at"]}
    return {"type": "file", "path": r, "name": p.name, "size": st.st_size, "mtime": st.st_mtime,
            "artist": "", "title": "", "station": "", "duration": 0, "partial": False,
            "started_at": None}


def browse(rel_dir: str):
    d = resolve(rel_dir)
    if not d.is_dir():
        raise FileNotFoundError(rel_dir)
    dirs, files = [], []
    for p in d.iterdir():
        if p.name.startswith("."):
            continue
        if p.is_dir():
            n_files, size = 0, 0
            for root, dnames, fnames in os.walk(p):
                dnames[:] = [x for x in dnames if not x.startswith(".")]
                for f in fnames:
                    if Path(f).suffix.lower() in AUDIO_EXT:
                        n_files += 1
                        try:
                            size += os.path.getsize(os.path.join(root, f))
                        except OSError:
                            pass
            dirs.append({"type": "dir", "path": rel(p), "name": p.name, "files": n_files,
                         "size": size, "mtime": p.stat().st_mtime})
        elif p.suffix.lower() in AUDIO_EXT:
            files.append(p)
    meta = _meta_for(rel(p) for p in files)
    entries = [file_entry(p, meta.get(rel(p))) for p in files]
    dirs.sort(key=lambda e: e["name"].lower())
    entries.sort(key=lambda e: e["name"].lower())
    return {"path": rel(d) if d != RECORDINGS_DIR.resolve() else "", "dirs": dirs, "files": entries}


def audio_files(rel_path: str) -> list[Path]:
    p = resolve(rel_path)
    if p.is_file():
        return [p]
    out = []
    for root, dnames, fnames in os.walk(p):
        dnames[:] = sorted(x for x in dnames if not x.startswith("."))
        for f in sorted(fnames):
            if Path(f).suffix.lower() in AUDIO_EXT:
                out.append(Path(root) / f)
    return out


def tracks_for(paths: list[Path]):
    """Player-ready entries (with tags) for a list of files."""
    meta = _meta_for(rel(p) for p in paths)
    out = []
    for p in paths:
        m = meta.get(rel(p))
        if m:
            out.append(file_entry(p, m))
        else:
            e = file_entry(p, None)
            t = read_tags(p)
            e.update(title=t["title"], artist=t["artist"], station=t["album"], duration=t["duration"])
            out.append(e)
    return out


def search(q: str, limit=300):
    where, args = [], []
    for w in q.split():
        where.append("(artist LIKE ? OR title LIKE ? OR station_name LIKE ? OR path LIKE ?)")
        args += [f"%{w}%"] * 4
    if not where:
        return []
    rows = db.query(f"SELECT * FROM recordings WHERE {' AND '.join(where)} "
                    f"ORDER BY started_at DESC LIMIT ?", args + [limit])
    out = []
    for r in rows:
        p = RECORDINGS_DIR / r["path"]
        if p.exists():
            out.append(file_entry(p, r))
    return out


def delete(rel_path: str):
    p = resolve(rel_path)
    if p == RECORDINGS_DIR.resolve():
        raise BadPath("refusing to delete the library root")
    r = rel(p)
    if p.is_dir():
        shutil.rmtree(p)
        db.execute("DELETE FROM recordings WHERE path LIKE ? ESCAPE '\\'",
                   (r.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%",))
        db.execute("DELETE FROM playlist_items WHERE path LIKE ? ESCAPE '\\'",
                   (r.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%",))
    else:
        p.unlink()
        db.execute("DELETE FROM recordings WHERE path=?", (r,))
        db.execute("DELETE FROM playlist_items WHERE path=?", (r,))
    _prune_empty(p.parent)


def _prune_empty(parent: Path):
    """Remove now-empty folders (e.g. an emptied day folder) up to the library root."""
    root = RECORDINGS_DIR.resolve()
    parent = parent.resolve()
    while parent != root and root in parent.parents and parent.exists() and not any(parent.iterdir()):
        parent.rmdir()
        parent = parent.parent


def prune_index():
    """Forget recordings whose files were removed outside the app."""
    for r in db.query("SELECT id, path FROM recordings"):
        if not (RECORDINGS_DIR / r["path"]).exists():
            db.execute("DELETE FROM recordings WHERE id=?", (r["id"],))


class _Sink:
    """Write-only file object for zipfile that hands out what has been written so far."""

    def __init__(self):
        self.buf = bytearray()
        self.pos = 0

    def write(self, b):
        self.buf += b
        self.pos += len(b)
        return len(b)

    def tell(self):
        return self.pos

    def flush(self):
        pass

    def take(self):
        b = bytes(self.buf)
        self.buf.clear()
        return b


def zip_stream(files: list[tuple[Path, str]]):
    """Generator of ZIP bytes (stored, no compression: audio doesn't compress)."""
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
        for path, arcname in files:
            info = zipfile.ZipInfo.from_file(path, arcname)
            info.compress_type = zipfile.ZIP_STORED
            with open(path, "rb") as src, z.open(info, "w", force_zip64=True) as dst:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    dst.write(chunk)
                    if len(sink.buf) >= 1 << 20:
                        yield sink.take()
            yield sink.take()
    yield sink.take()


def disk_usage():
    u = shutil.disk_usage(RECORDINGS_DIR)
    return {"total": u.total, "used": u.used, "free": u.free}
