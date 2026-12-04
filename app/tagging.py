"""Tags (ID3 for MP3, MP4 atoms for M4A), station cover art, ffmpeg conversions."""
import asyncio
import logging
import re
from pathlib import Path

import httpx
from mutagen import File as MutagenFile
from mutagen.id3 import (APIC, COMM, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TRCK, TRSN,
                         TXXX, WORS, ID3NoHeaderError)
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

from .config import COVERS_DIR, USER_AGENT

log = logging.getLogger("tagging")


def safe_name(s: str, maxlen=120) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", s or "").strip(" .")
    return (s[:maxlen].rstrip(" .")) or "_"


async def run_ffmpeg(*args) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0:
        log.warning("ffmpeg failed: %s", err.decode(errors="replace").strip()[-300:])
    return proc.returncode == 0


async def convert(src: Path, dest: Path, target: str, mp3_bitrate=192) -> bool:
    if target == "m4a":
        return await run_ffmpeg("-i", str(src), "-vn", "-c:a", "copy", "-movflags", "+faststart", str(dest))
    return await run_ffmpeg("-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", f"{mp3_bitrate}k", str(dest))


def cover_path(station_id) -> Path:
    return COVERS_DIR / f"{station_id}.jpg"


async def ensure_cover(station: dict) -> Path | None:
    """Download the station logo once and store it as JPEG (players can't show webp/ico/svg)."""
    p = cover_path(station["id"])
    if p.exists():
        return p if p.stat().st_size else None
    url = station.get("favicon") or ""
    if not url.startswith(("http://", "https://")):
        return None
    raw = p.with_suffix(".src")
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True,
                                     headers={"User-Agent": USER_AGENT}) as c:
            r = await c.get(url)
            r.raise_for_status()
            if len(r.content) > 5_000_000:
                raise ValueError("logo too large")
            raw.write_bytes(r.content)
        ok = await run_ffmpeg("-i", str(raw), "-frames:v", "1",
                              "-vf", "scale='min(500,iw)':-2", "-q:v", "3", str(p))
        if not ok:
            p.write_bytes(b"")  # remember the failure, don't retry on every track
    except Exception as e:
        log.info("no cover for %s: %s", station.get("name"), e)
        p.write_bytes(b"")
    finally:
        raw.unlink(missing_ok=True)
    return p if p.exists() and p.stat().st_size else None


def forget_cover(station_id):
    cover_path(station_id).unlink(missing_ok=True)


def audio_duration(path: Path) -> float:
    try:
        f = MutagenFile(str(path))
        return float(f.info.length) if f and f.info else 0.0
    except Exception:
        return 0.0


def write_tags(path: Path, t: dict, cover: Path | None):
    """t: title, artist, album, albumartist, date, genre, comment, station, stream_url,
    homepage, stream_title, track."""
    cover_data = cover.read_bytes() if cover else None
    if path.suffix.lower() == ".m4a":
        f = MP4(str(path))
        f["\xa9nam"] = t["title"]
        if t["artist"]:
            f["\xa9ART"] = t["artist"]
        f["\xa9alb"] = t["album"]
        f["aART"] = t["albumartist"]
        f["\xa9day"] = t["date"]
        if t["genre"]:
            f["\xa9gen"] = t["genre"]
        f["\xa9cmt"] = t["comment"]
        f["\xa9too"] = "Radio Recorder"
        if t.get("track"):
            f["trkn"] = [(int(t["track"]), 0)]
        for k in ("station", "stream_url", "homepage", "stream_title"):
            if t.get(k):
                f[f"----:com.apple.iTunes:{k.upper()}"] = MP4FreeForm(t[k].encode())
        if cover_data:
            f["covr"] = [MP4Cover(cover_data, imageformat=MP4Cover.FORMAT_JPEG)]
        f.save()
        return
    # MP3 and raw AAC: ID3v2.3 (most widely supported version)
    try:
        tags = ID3(str(path))
    except ID3NoHeaderError:
        tags = ID3()
    tags.add(TIT2(encoding=3, text=t["title"]))
    if t["artist"]:
        tags.add(TPE1(encoding=3, text=t["artist"]))
    tags.add(TALB(encoding=3, text=t["album"]))
    tags.add(TPE2(encoding=3, text=t["albumartist"]))
    tags.add(TDRC(encoding=3, text=t["date"]))
    if t["genre"]:
        tags.add(TCON(encoding=3, text=t["genre"]))
    if t.get("track"):
        tags.add(TRCK(encoding=3, text=str(t["track"])))
    tags.add(TRSN(encoding=3, text=t["station"]))
    if t.get("homepage"):
        tags.add(WORS(url=t["homepage"]))
    tags.add(COMM(encoding=3, lang="eng", desc="", text=t["comment"]))
    tags.add(TXXX(encoding=3, desc="STREAM_URL", text=t["stream_url"]))
    if t.get("stream_title"):
        tags.add(TXXX(encoding=3, desc="ICY_STREAMTITLE", text=t["stream_title"]))
    if cover_data:
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Station logo", data=cover_data))
    tags.save(str(path), v2_version=3)


def read_tags(path: Path) -> dict:
    """Title/artist/album/duration of any audio file (for files not recorded by this app)."""
    out = {"title": "", "artist": "", "album": "", "duration": 0.0}
    try:
        f = MutagenFile(str(path), easy=True)
    except Exception:
        return out
    if not f:
        return out
    if f.info:
        out["duration"] = float(getattr(f.info, "length", 0) or 0)
    for k in ("title", "artist", "album"):
        v = (f.tags or {}).get(k) if f.tags else None
        if v:
            out[k] = str(v[0])
    return out


def embedded_cover(path: Path):
    """(bytes, mime) of the first embedded picture, or None."""
    try:
        if path.suffix.lower() in (".m4a", ".mp4"):
            f = MP4(str(path))
            c = (f.tags or {}).get("covr")
            if c:
                return bytes(c[0]), "image/png" if c[0].imageformat == MP4Cover.FORMAT_PNG else "image/jpeg"
            return None
        tags = ID3(str(path))
        pics = tags.getall("APIC")
        if pics:
            return pics[0].data, pics[0].mime or "image/jpeg"
    except Exception:
        return None
    return None
