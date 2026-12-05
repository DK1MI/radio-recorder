import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db, library, radiobrowser, scheduler
from .config import RECORDINGS_DIR, ensure_dirs
from .recorder import RecorderManager, recover_incomplete
from .streamclient import StreamError, mp3_bitrate_of, open_source, split_artist_title
from .tagging import embedded_cover, ensure_cover, forget_cover, safe_name

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

STATIC = Path(__file__).parent / "static"
manager = RecorderManager()


@asynccontextmanager
async def lifespan(app):
    ensure_dirs()
    db.conn()
    recover_incomplete()
    await asyncio.to_thread(library.prune_index)
    for s in db.query("SELECT id FROM stations WHERE record=1"):
        await manager.acquire(s["id"], "manual")
    tasks = [asyncio.create_task(scheduler.loop(manager)), asyncio.create_task(radiobrowser.loop())]
    yield
    for t in tasks:
        t.cancel()
    await manager.shutdown()


app = FastAPI(title="Radio Recorder", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def not_found(what="not found"):
    raise HTTPException(404, what)


def lib_path(path: str) -> Path:
    try:
        return library.resolve(path)
    except library.BadPath:
        raise HTTPException(400, "invalid path")


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


# ------------------------------------------------------------------ status

@app.get("/api/status")
async def status():
    return {"recorders": manager.status(), "disk": library.disk_usage(),
            "directory": radiobrowser.info(), "time": datetime.now().isoformat(timespec="seconds")}


# ------------------------------------------------------------------ stations

class StationIn(BaseModel):
    name: str
    url: str
    homepage: str = ""
    favicon: str = ""
    genre: str = ""
    country: str = ""
    codec: str = ""
    bitrate: int = 0
    rb_uuid: str = ""


def _check_station(s: StationIn):
    s.name, s.url = s.name.strip(), s.url.strip()
    if not s.name:
        raise HTTPException(400, "name is required")
    if not s.url.startswith(("http://", "https://")):
        raise HTTPException(400, "stream URL must start with http:// or https://")


@app.get("/api/stations")
async def stations():
    rows = db.query("SELECT * FROM stations ORDER BY name COLLATE NOCASE")
    counts = {r["station_id"]: r for r in db.query(
        "SELECT station_id, COUNT(*) n, SUM(size) size FROM recordings GROUP BY station_id")}
    for r in rows:
        c = counts.get(r["id"])
        r["recordings"] = c["n"] if c else 0
        r["recordings_size"] = c["size"] if c else 0
        r["folder"] = safe_name(r["name"], 80)
    return rows


@app.post("/api/stations")
async def add_station(s: StationIn):
    _check_station(s)
    if s.rb_uuid:
        existing = db.one("SELECT * FROM stations WHERE rb_uuid=?", (s.rb_uuid,))
        if existing:
            return existing
    sid = db.execute(
        "INSERT INTO stations(name, url, homepage, favicon, genre, country, codec, bitrate, rb_uuid) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (s.name, s.url, s.homepage, s.favicon, s.genre, s.country, s.codec, s.bitrate, s.rb_uuid))
    return db.one("SELECT * FROM stations WHERE id=?", (sid,))


@app.put("/api/stations/{sid}")
async def update_station(sid: int, s: StationIn):
    _check_station(s)
    old = db.one("SELECT * FROM stations WHERE id=?", (sid,)) or not_found()
    db.execute("UPDATE stations SET name=?, url=?, homepage=?, favicon=?, genre=? WHERE id=?",
               (s.name, s.url, s.homepage, s.favicon, s.genre, sid))
    if old["favicon"] != s.favicon:
        forget_cover(sid)
    return db.one("SELECT * FROM stations WHERE id=?", (sid,))


@app.delete("/api/stations/{sid}")
async def delete_station(sid: int):
    await manager.release(sid)
    db.execute("DELETE FROM stations WHERE id=?", (sid,))
    forget_cover(sid)
    return {"ok": True}


class RecordIn(BaseModel):
    on: bool


@app.post("/api/stations/{sid}/record")
async def record(sid: int, body: RecordIn):
    db.one("SELECT id FROM stations WHERE id=?", (sid,)) or not_found()
    db.execute("UPDATE stations SET record=? WHERE id=?", (int(body.on), sid))
    if body.on:
        await manager.acquire(sid, "manual")
    else:
        await manager.release(sid, "manual")
    return {"ok": True}


@app.post("/api/stations/stop-all")
async def stop_all():
    db.execute("UPDATE stations SET record=0")
    for sid in list(manager.recorders):
        await manager.release(sid)
    return {"ok": True}


@app.get("/api/stations/{sid}/logo")
async def station_logo(sid: int):
    s = db.one("SELECT * FROM stations WHERE id=?", (sid,)) or not_found()
    p = await ensure_cover(s)
    if not p:
        return Response(status_code=204)
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})


class UrlIn(BaseModel):
    url: str


@app.post("/api/stations/test")
async def test_stream(body: UrlIn):
    """Connect to a stream and report its format and the current title (waits up to ~20 s)."""
    try:
        src = await asyncio.wait_for(open_source(body.url.strip()), 30)
    except (StreamError, OSError, asyncio.TimeoutError) as e:
        return {"ok": False, "error": str(e) or "timeout"}
    title = None
    received = 0
    try:
        async def first_title():
            nonlocal title, received
            async for kind, data in src.events():
                if kind == "meta":
                    title = data
                    return
                received += len(data)
                if not src.has_meta and received > 32768:
                    return
        await asyncio.wait_for(first_title(), 20)
    except (StreamError, OSError, asyncio.TimeoutError):
        pass
    finally:
        await src.close()
    return {"ok": received > 0, "format": src.fmt, "titles": src.has_meta, "title": title,
            "name": getattr(src, "icy_name", ""), "genre": getattr(src, "icy_genre", ""),
            "error": "" if received else "no audio received"}


# Live listening: titles per session (session id chosen by the browser), each with the audio
# position where it starts, so the player can switch titles in step with what is heard.
# (Stations send ~15 s of buffered audio on connect, so titles would otherwise show up early.)
live_sessions: dict[str, dict] = {}


def _stream_bitrate(src, first: bytes) -> int:
    """kbps of a stream: from the ICY headers, else from the first MP3 frame header."""
    h = getattr(src, "headers", {}) or {}
    for v in (h.get("icy-br", ""), dict(kv.split("=", 1) for kv in h.get("icy-audio-info", "").split(";")
                                       if "=" in kv).get("ice-bitrate", "")):
        v = v.split(",")[0].strip()
        if v.isdigit() and 8 <= int(v) <= 640:
            return int(v)
    if src.fmt == "mp3" and not getattr(src, "headers", None):
        return getattr(src, "mp3_bitrate", 0) or 0  # ffmpeg transcode
    return mp3_bitrate_of(first) if src.fmt == "mp3" else 0


@app.get("/api/listen")
async def listen(url: str, sid: str = ""):
    """Proxy a stream for live listening (avoids CORS/mixed content/ICY quirks in browsers).
    Track titles are kept for /api/listen/now; the audio is passed on without them."""
    try:
        src = await asyncio.wait_for(open_source(url), 30)
    except (StreamError, OSError, asyncio.TimeoutError) as e:
        raise HTTPException(502, str(e) or "timeout")
    sid = sid[:64]

    async def gen():
        pos = 0
        session = None
        try:
            async for kind, data in src.events():
                if kind == "audio":
                    if session is None and sid:
                        session = live_sessions[sid] = {"kbps": _stream_bitrate(src, data), "titles": []}
                    pos += len(data)
                    yield data
                elif session is not None:
                    session["titles"] = (session["titles"] + [(pos, data)])[-20:]
        except (StreamError, OSError, asyncio.TimeoutError):
            pass
        finally:
            live_sessions.pop(sid, None)
            await src.close()

    return StreamingResponse(gen(), media_type="audio/mpeg" if src.fmt == "mp3" else "audio/aac",
                             headers={"Cache-Control": "no-store"})


@app.get("/api/listen/now")
async def listen_now(sid: str):
    """Titles of a live session; `at` = seconds into the audio (null when the bitrate is unknown)."""
    s = live_sessions.get(sid)
    if not s:
        return {"titles": []}
    out = []
    for pos, stream_title in s["titles"]:
        artist, title = split_artist_title(stream_title)
        out.append({"at": pos * 8 / (s["kbps"] * 1000) if s["kbps"] else None,
                    "stream_title": stream_title, "artist": artist, "title": title})
    return {"titles": out}


# ------------------------------------------------------------------ schedules

class ScheduleIn(BaseModel):
    station_id: int
    kind: str
    start_at: str = ""
    end_at: str = ""
    days: str = ""
    start_time: str = ""
    end_time: str = ""
    enabled: bool = True
    note: str = ""


def _sched_out(s, now):
    w = scheduler.next_window(s, now)
    s["active"] = scheduler.is_active(s, now)
    s["next_start"] = w[0].isoformat(timespec="minutes") if w else None
    s["next_end"] = w[1].isoformat(timespec="minutes") if w else None
    return s


@app.get("/api/schedules")
async def schedules():
    now = datetime.now()
    rows = db.query("SELECT sc.*, st.name station_name FROM schedules sc "
                    "JOIN stations st ON st.id = sc.station_id ORDER BY st.name, sc.id")
    return [_sched_out(s, now) for s in rows]


def _check_schedule(s: ScheduleIn):
    d = s.model_dump()
    err = scheduler.validate(d)
    if err:
        raise HTTPException(400, err)
    db.one("SELECT id FROM stations WHERE id=?", (s.station_id,)) or not_found("station not found")


@app.post("/api/schedules")
async def add_schedule(s: ScheduleIn):
    _check_schedule(s)
    sid = db.execute("INSERT INTO schedules(station_id, kind, start_at, end_at, days, start_time, "
                     "end_time, enabled, note) VALUES (?,?,?,?,?,?,?,?,?)",
                     (s.station_id, s.kind, s.start_at, s.end_at, s.days, s.start_time,
                      s.end_time, int(s.enabled), s.note))
    await scheduler.apply(manager)
    return {"id": sid}


@app.put("/api/schedules/{sid}")
async def update_schedule(sid: int, s: ScheduleIn):
    _check_schedule(s)
    old = db.one("SELECT * FROM schedules WHERE id=?", (sid,)) or not_found()
    if old["station_id"] != s.station_id:
        await manager.release(old["station_id"], f"sched:{sid}")
    db.execute("UPDATE schedules SET station_id=?, kind=?, start_at=?, end_at=?, days=?, "
               "start_time=?, end_time=?, enabled=?, note=? WHERE id=?",
               (s.station_id, s.kind, s.start_at, s.end_at, s.days, s.start_time, s.end_time,
                int(s.enabled), s.note, sid))
    await scheduler.apply(manager)
    return {"ok": True}


@app.delete("/api/schedules/{sid}")
async def delete_schedule(sid: int):
    old = db.one("SELECT * FROM schedules WHERE id=?", (sid,)) or not_found()
    db.execute("DELETE FROM schedules WHERE id=?", (sid,))
    await manager.release(old["station_id"], f"sched:{sid}")
    return {"ok": True}


# ------------------------------------------------------------------ station directory

@app.get("/api/directory")
async def directory(q: str = "", country: str = "", tag: str = "", codec: str = "",
                    language: str = "", order: str = "votes", limit: int = 50, offset: int = 0):
    return await asyncio.to_thread(radiobrowser.search, q, country, tag, codec, language,
                                   order, limit, offset)


@app.get("/api/directory/facets")
async def directory_facets():
    return await asyncio.to_thread(radiobrowser.facets)


@app.post("/api/directory/refresh")
async def directory_refresh():
    if not radiobrowser.state["running"]:
        asyncio.create_task(radiobrowser.refresh())
    return radiobrowser.info()


@app.post("/api/directory/{uuid}/add")
async def directory_add(uuid: str):
    d = db.one("SELECT * FROM directory WHERE uuid=?", (uuid,)) or not_found()
    existing = db.one("SELECT * FROM stations WHERE rb_uuid=?", (uuid,))
    if existing:
        return existing
    genre = ", ".join(t.strip().title() for t in (d["tags"] or "").split(",")[:3] if t.strip())
    return await add_station(StationIn(
        name=d["name"], url=d["url"], homepage=d["homepage"] or "", favicon=d["favicon"] or "",
        genre=genre, country=d["country"] or "", codec=d["codec"] or "",
        bitrate=d["bitrate"] or 0, rb_uuid=uuid))


# ------------------------------------------------------------------ library

@app.get("/api/library")
async def browse(path: str = ""):
    lib_path(path)
    try:
        return await asyncio.to_thread(library.browse, path)
    except FileNotFoundError:
        not_found("folder not found")


@app.get("/api/library/search")
async def library_search(q: str):
    return await asyncio.to_thread(library.search, q)


@app.get("/api/library/recent")
async def library_recent(limit: int = 30):
    rows = db.query("SELECT * FROM recordings ORDER BY id DESC LIMIT ?", (min(limit, 200),))
    out = []
    for r in rows:
        p = RECORDINGS_DIR / r["path"]
        if p.exists():
            out.append(library.file_entry(p, r))
    return out


@app.get("/api/library/tracks")
async def library_tracks(path: str = ""):
    """All playable files below a path (for 'play folder')."""
    p = lib_path(path)
    if not p.exists():
        not_found()
    files = await asyncio.to_thread(library.audio_files, path)
    return await asyncio.to_thread(library.tracks_for, files[:5000])


@app.delete("/api/library")
async def library_delete(path: str):
    p = lib_path(path)
    if not p.exists():
        not_found()
    try:
        await asyncio.to_thread(library.delete, path)
    except library.BadPath as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/library/dedupe")
async def library_dedupe():
    """Keep only the best copy of every song already in the library."""
    removed, freed = await asyncio.to_thread(library.remove_duplicates)
    return {"removed": removed, "freed": freed}


@app.get("/api/file/{path:path}")
async def get_file(path: str, download: bool = False):
    p = lib_path(path)
    if not p.is_file():
        not_found()
    return FileResponse(p, media_type=library.MIME.get(p.suffix.lower(), "application/octet-stream"),
                        filename=p.name, content_disposition_type="attachment" if download else "inline")


@app.get("/api/cover/{path:path}")
async def get_cover(path: str):
    p = lib_path(path)
    if not p.is_file():
        not_found()
    c = await asyncio.to_thread(embedded_cover, p)
    if not c:
        return Response(status_code=204)
    return Response(c[0], media_type=c[1], headers={"Cache-Control": "max-age=86400"})


def _zip_response(files, name):
    return StreamingResponse(
        library.zip_stream(files), media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}.zip"})


@app.get("/api/zip")
async def zip_folder(path: str = ""):
    p = lib_path(path)
    if not p.is_dir():
        not_found()
    files = await asyncio.to_thread(library.audio_files, path)
    base = p
    entries = [(f, f.relative_to(base).as_posix()) for f in files]
    return _zip_response(entries, p.name if path else "recordings")


# ------------------------------------------------------------------ playlists

class NameIn(BaseModel):
    name: str


class PathsIn(BaseModel):
    paths: list[str]


class OrderIn(BaseModel):
    item_ids: list[int]


@app.get("/api/playlists")
async def playlists():
    return db.query("SELECT p.*, COUNT(i.id) items FROM playlists p LEFT JOIN playlist_items i "
                    "ON i.playlist_id = p.id GROUP BY p.id ORDER BY p.name COLLATE NOCASE")


@app.post("/api/playlists")
async def create_playlist(body: NameIn):
    if not body.name.strip():
        raise HTTPException(400, "name is required")
    pid = db.execute("INSERT INTO playlists(name) VALUES (?)", (body.name.strip(),))
    return db.one("SELECT * FROM playlists WHERE id=?", (pid,))


@app.put("/api/playlists/{pid}")
async def rename_playlist(pid: int, body: NameIn):
    db.one("SELECT id FROM playlists WHERE id=?", (pid,)) or not_found()
    db.execute("UPDATE playlists SET name=? WHERE id=?", (body.name.strip() or "Playlist", pid))
    return {"ok": True}


@app.delete("/api/playlists/{pid}")
async def delete_playlist(pid: int):
    db.execute("DELETE FROM playlists WHERE id=?", (pid,))
    return {"ok": True}


def _playlist_items(pid):
    items = db.query("SELECT * FROM playlist_items WHERE playlist_id=? ORDER BY position, id", (pid,))
    existing = [(i, RECORDINGS_DIR / i["path"]) for i in items]
    existing = [(i, p) for i, p in existing if p.is_file()]
    tracks = library.tracks_for([p for _, p in existing])
    for (i, _), t in zip(existing, tracks):
        t["item_id"] = i["id"]
    return tracks


@app.get("/api/playlists/{pid}")
async def playlist(pid: int):
    p = db.one("SELECT * FROM playlists WHERE id=?", (pid,)) or not_found()
    p["tracks"] = await asyncio.to_thread(_playlist_items, pid)
    return p


@app.post("/api/playlists/{pid}/items")
async def add_items(pid: int, body: PathsIn):
    db.one("SELECT id FROM playlists WHERE id=?", (pid,)) or not_found()
    files = []
    for path in body.paths:
        lib_path(path)
        files += await asyncio.to_thread(library.audio_files, path)
    pos = db.one("SELECT COALESCE(MAX(position), 0) m FROM playlist_items WHERE playlist_id=?", (pid,))["m"]
    rows = [(pid, library.rel(f), pos + n + 1) for n, f in enumerate(files)]
    db.executemany("INSERT INTO playlist_items(playlist_id, path, position) VALUES (?,?,?)", rows)
    return {"added": len(rows)}


@app.delete("/api/playlists/{pid}/items/{item_id}")
async def remove_item(pid: int, item_id: int):
    db.execute("DELETE FROM playlist_items WHERE id=? AND playlist_id=?", (item_id, pid))
    return {"ok": True}


@app.put("/api/playlists/{pid}/order")
async def reorder(pid: int, body: OrderIn):
    with db.transaction() as c:
        for n, iid in enumerate(body.item_ids):
            c.execute("UPDATE playlist_items SET position=? WHERE id=? AND playlist_id=?", (n, iid, pid))
    return {"ok": True}


@app.get("/api/playlists/{pid}/m3u")
async def playlist_m3u(pid: int, request: Request):
    p = db.one("SELECT * FROM playlists WHERE id=?", (pid,)) or not_found()
    tracks = await asyncio.to_thread(_playlist_items, pid)
    base = str(request.base_url)
    lines = ["#EXTM3U", f"#PLAYLIST:{p['name']}"]
    for t in tracks:
        label = f"{t['artist']} - {t['title']}" if t["artist"] else (t["title"] or t["name"])
        lines.append(f"#EXTINF:{int(t['duration'] or -1)},{label}")
        lines.append(base + "api/file/" + quote(t["path"]))
    return PlainTextResponse("\n".join(lines) + "\n", media_type="audio/x-mpegurl", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe_name(p['name']))}.m3u"})


@app.get("/api/playlists/{pid}/zip")
async def playlist_zip(pid: int):
    p = db.one("SELECT * FROM playlists WHERE id=?", (pid,)) or not_found()
    tracks = await asyncio.to_thread(_playlist_items, pid)
    entries = [(RECORDINGS_DIR / t["path"], f"{n:03d} - {t['name']}") for n, t in enumerate(tracks, 1)]
    return _zip_response(entries, safe_name(p["name"]))


# ------------------------------------------------------------------ settings

@app.get("/api/settings")
async def get_settings():
    return db.get_settings()


@app.put("/api/settings")
async def put_settings(values: dict):
    clean = {}
    s = db.get_settings()
    for k, v in values.items():
        if k not in s:
            continue
        if isinstance(s[k], bool):
            clean[k] = bool(v)
        elif isinstance(s[k], int):
            try:
                clean[k] = max(0, int(v))
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a number")
        else:
            clean[k] = str(v)
    if clean.get("aac_output", "m4a") not in ("m4a", "mp3"):
        raise HTTPException(400, "aac_output must be m4a or mp3")
    if "split_minutes" in clean:
        clean["split_minutes"] = max(1, clean["split_minutes"])
    if "mp3_bitrate" in clean:
        clean["mp3_bitrate"] = min(320, max(64, clean["mp3_bitrate"]))
    db.save_settings(clean)
    return db.get_settings()
