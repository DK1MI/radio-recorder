"""Recording engine: one Recorder per station, kept alive while it has at least one reason
("manual" or "sched:<id>"). Streams are split into one file per track on ICY title changes,
or by time when the stream sends no titles."""
import asyncio
import logging
import os
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path

from . import db, library
from .config import INCOMPLETE_DIR, RECORDINGS_DIR
from .streamclient import StreamError, find_sync, open_source, split_artist_title
from .tagging import (audio_duration, convert, ensure_cover, safe_name, write_tags)

log = logging.getLogger("recorder")

MAX_SPLIT_WAIT = 64 * 1024  # bytes to search for a frame boundary before cutting anyway
# serializes the duplicate check with the move into the library (two stations, same song)
_dedupe_lock = asyncio.Lock()


class Track:
    def __init__(self, fmt, stream_title, partial, number):
        self.fmt = fmt
        self.stream_title = stream_title  # None = no title received yet
        self.partial = partial
        self.number = number
        self.started = datetime.now()
        self.started_mono = time.monotonic()
        self.tmp = INCOMPLETE_DIR / f"{uuid.uuid4().hex}.{fmt}"
        self.fh = open(self.tmp, "wb")
        self.size = 0
        self.time_split = False  # piece of a longer track cut by time: never deduplicated

    def write(self, data):
        if data:
            self.fh.write(data)
            self.size += len(data)


class Recorder:
    def __init__(self, manager, station: dict):
        self.manager = manager
        self.station = dict(station)
        self.reasons: set[str] = set()
        self.stop_event = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.state = "starting"
        self.error = ""
        self.track: Track | None = None
        self.session_started = datetime.now()
        self.bytes_total = 0
        self.track_count = 0
        self.fmt = ""
        self.has_meta = False
        self.cover = None

    # ---------------------------------------------------------------- status
    def status(self):
        t = self.track
        artist, title = split_artist_title(t.stream_title) if t and t.stream_title else ("", "")
        return {
            "station_id": self.station["id"],
            "state": self.state,
            "error": self.error,
            "reasons": sorted(self.reasons),
            "since": self.session_started.isoformat(timespec="seconds"),
            "bytes": self.bytes_total,
            "tracks": self.track_count,
            "format": self.fmt,
            "has_meta": self.has_meta,
            "now": {"stream_title": t.stream_title or "", "artist": artist, "title": title,
                    "elapsed": round(time.monotonic() - t.started_mono), "size": t.size} if t else None,
        }

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        self.task = asyncio.create_task(self._run(), name=f"rec-{self.station['id']}")

    async def stop(self):
        self.stop_event.set()
        if self.task:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 15)
            except asyncio.TimeoutError:
                self.task.cancel()
                try:
                    await self.task
                except BaseException:
                    pass

    async def _run(self):
        backoff = 5
        try:
            self.cover = await ensure_cover(self.station)
        except Exception:
            self.cover = None
        while not self.stop_event.is_set():
            settings = db.get_settings()
            self.state = "connecting"
            src = None
            try:
                src = await open_source(self.station["url"], settings["mp3_bitrate"])
                self.fmt = src.fmt
                self.has_meta = src.has_meta
                self.state = "recording"
                self.error = ""
                await self._consume(src, settings)
                backoff = 5
            except asyncio.CancelledError:
                self._finish_track(partial=True)
                raise
            except (StreamError, OSError, asyncio.TimeoutError) as e:
                self.error = str(e) or e.__class__.__name__
                log.warning("%s: %s", self.station["name"], self.error)
            except Exception as e:  # keep recording no matter what
                self.error = f"{e.__class__.__name__}: {e}"
                log.exception("%s: unexpected error", self.station["name"])
            finally:
                if src:
                    await src.close()
            # connection lost or stop requested: the current song is cut off
            self._finish_track(partial=True)
            if self.stop_event.is_set():
                break
            self.state = "retrying"
            try:
                await asyncio.wait_for(self.stop_event.wait(), backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 120)
        self.state = "stopped"

    # ---------------------------------------------------------------- recording
    def _new_track(self, title, partial):
        self.track_count += 1
        self.track = Track(self.fmt, title, partial, self.track_count)

    def _finish_track(self, partial=None):
        t = self.track
        self.track = None
        if not t:
            return
        if partial is not None and self.has_meta:
            t.partial = t.partial or partial
        t.fh.close()
        self.manager.spawn_finalize(t, dict(self.station), self.has_meta, self.cover)

    async def _consume(self, src, settings):
        split_seconds = max(1, int(settings["split_minutes"])) * 60
        pending = None   # (title, by_time) awaiting a frame boundary to start the next track
        pending_bytes = 0
        first_of_connection = True
        stop_wait = asyncio.ensure_future(self.stop_event.wait())
        try:
            agen = src.events().__aiter__()
            while True:
                nxt = asyncio.ensure_future(agen.__anext__())
                done, _ = await asyncio.wait({nxt, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
                if stop_wait in done:
                    nxt.cancel()
                    try:
                        await nxt
                    except BaseException:
                        pass
                    return
                try:
                    kind, data = nxt.result()
                except StopAsyncIteration:
                    raise StreamError("stream ended")

                if kind == "meta":
                    if self.track is None:
                        pending = (data, False)
                    elif self.track.stream_title is None:
                        self.track.stream_title = data
                    elif data != self.track.stream_title and (pending is None or pending[0] != data):
                        pending = (data, False)
                        pending_bytes = 0
                    continue

                self.bytes_total += len(data)
                if self.track is None:
                    i = find_sync(data, self.fmt)
                    if i < 0:
                        continue  # wait for the first frame header
                    title = pending[0] if pending else None
                    pending = None
                    # the first song of a connection started before we tuned in
                    self._new_track(title, partial=first_of_connection and self.has_meta)
                    first_of_connection = False
                    self.track.write(data[i:])
                    continue

                # time split: streams without titles, and very long tracks (talk shows)
                if pending is None and time.monotonic() - self.track.started_mono >= split_seconds:
                    pending = (self.track.stream_title, True)
                    pending_bytes = 0

                if pending is not None:
                    i = find_sync(data, self.fmt)
                    if i < 0 and pending_bytes + len(data) < MAX_SPLIT_WAIT:
                        self.track.write(data)
                        pending_bytes += len(data)
                        continue
                    i = max(i, 0)
                    self.track.write(data[:i])
                    by_time = pending[1]
                    if by_time:
                        self.track.time_split = True
                    self._finish_track()
                    self._new_track(pending[0], partial=False)
                    self.track.time_split = by_time
                    pending = None
                    self.track.write(data[i:])
                    continue

                self.track.write(data)
        finally:
            stop_wait.cancel()


class RecorderManager:
    def __init__(self):
        self.recorders: dict[int, Recorder] = {}
        self.finalizers: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()

    async def acquire(self, station_id: int, reason: str):
        async with self._lock:
            r = self.recorders.get(station_id)
            if r and r.stop_event.is_set():
                await r.stop()
                r = None
            if not r:
                station = db.one("SELECT * FROM stations WHERE id=?", (station_id,))
                if not station:
                    return
                r = Recorder(self, station)
                self.recorders[station_id] = r
                r.reasons.add(reason)
                r.start()
                log.info("recording %s (%s)", station["name"], reason)
            else:
                r.reasons.add(reason)

    async def release(self, station_id: int, reason: str | None = None):
        """Remove one reason (or all with reason=None); stop when none is left."""
        async with self._lock:
            r = self.recorders.get(station_id)
            if not r:
                return
            if reason is None:
                r.reasons.clear()
            else:
                r.reasons.discard(reason)
            if r.reasons:
                return
            del self.recorders[station_id]
        log.info("stopping %s", r.station["name"])
        await r.stop()

    def reasons(self, station_id):
        r = self.recorders.get(station_id)
        return set(r.reasons) if r else set()

    def status(self):
        return {sid: r.status() for sid, r in self.recorders.items()}

    async def shutdown(self):
        for sid in list(self.recorders):
            r = self.recorders.pop(sid)
            await r.stop()
        if self.finalizers:
            await asyncio.wait(self.finalizers, timeout=60)

    def spawn_finalize(self, track, station, has_meta, cover):
        t = asyncio.create_task(finalize(track, station, has_meta, cover))
        self.finalizers.add(t)
        t.add_done_callback(self.finalizers.discard)


async def finalize(t: Track, station: dict, has_meta: bool, cover):
    """Turn a temp file into a tagged recording in the library."""
    try:
        settings = db.get_settings()
        tmp = t.tmp
        if not tmp.exists() or tmp.stat().st_size < 4096:
            tmp.unlink(missing_ok=True)
            return
        if has_meta and t.partial and settings["discard_partial"]:
            tmp.unlink(missing_ok=True)
            return
        duration = await asyncio.to_thread(audio_duration, tmp)
        min_s = int(settings["min_track_seconds"] or 0)
        if has_meta and min_s and duration and duration < min_s:
            tmp.unlink(missing_ok=True)
            return

        artist, title = split_artist_title(t.stream_title or "")
        partial = bool(t.partial and has_meta)
        key = None
        if settings["dedupe"] and has_meta and t.stream_title and not t.time_split:
            key = library.song_key(artist, title)
        if key:
            # cheap early check, so a duplicate isn't converted and tagged for nothing
            best = library.best_copy(key)
            if best and not library.is_better((int(not partial), duration),
                                              (int(not best["partial"]), best["duration"] or 0)):
                log.info("duplicate skipped: %s (have %s)", t.stream_title, best["path"])
                tmp.unlink(missing_ok=True)
                return
        if not title:
            title = f"{station['name']} {t.started:%Y-%m-%d %H:%M}"
        station_dir = safe_name(station["name"], 80)
        rel_dir = Path(station_dir) / f"{t.started:%Y-%m-%d}"
        base = f"{t.started:%H-%M-%S} - " + safe_name(f"{artist} - {title}" if artist else title, 150)

        # target format
        work = tmp
        ext = t.fmt
        if t.fmt == "aac":
            target = "mp3" if settings["aac_output"] == "mp3" else "m4a"
            out = tmp.with_suffix("." + target)
            if await convert(tmp, out, target, settings["mp3_bitrate"]):
                tmp.unlink(missing_ok=True)
                work, ext = out, target
            else:
                out.unlink(missing_ok=True)  # keep the raw AAC; it gets an ID3 tag

        dest_dir = RECORDINGS_DIR / rel_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{base}.{ext}"
        n = 2
        while dest.exists():
            dest = dest_dir / f"{base} ({n}).{ext}"
            n += 1

        tags = {
            "title": title,
            "artist": artist,
            "album": station["name"],
            "albumartist": station["name"],
            "date": t.started.strftime("%Y-%m-%dT%H:%M:%S"),
            "genre": station.get("genre") or "",
            "comment": f"Recorded from {station['name']} on {t.started:%Y-%m-%d %H:%M:%S}"
                       + (" (incomplete)" if t.partial and has_meta else ""),
            "station": station["name"],
            "stream_url": station["url"],
            "homepage": station.get("homepage") or "",
            "stream_title": t.stream_title or "",
            "track": t.number,
        }
        try:
            await asyncio.to_thread(write_tags, work, tags, cover)
        except Exception:
            log.exception("tagging failed for %s", dest.name)
        if ext != t.fmt or not duration:
            duration = await asyncio.to_thread(audio_duration, work)
        async with _dedupe_lock:
            replaced = []
            if key:
                # check again: another copy may have been finished meanwhile
                for r in db.query("SELECT * FROM recordings WHERE song_key=?", (key,)):
                    if not (RECORDINGS_DIR / r["path"]).exists():
                        continue
                    if not library.is_better((int(not partial), duration),
                                             (int(not r["partial"]), r["duration"] or 0)):
                        log.info("duplicate skipped: %s (have %s)", t.stream_title, r["path"])
                        work.unlink(missing_ok=True)
                        return
                    replaced.append(r["path"])
            shutil.move(str(work), str(dest))
            try:
                os.chmod(dest, 0o644)
            except OSError:
                pass
            new_rel = dest.relative_to(RECORDINGS_DIR).as_posix()
            db.execute(
                "INSERT OR REPLACE INTO recordings(path, station_id, station_name, artist, title, "
                "stream_title, started_at, duration, size, partial, song_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (new_rel, station["id"], station["name"], artist, title, t.stream_title or "",
                 t.started.isoformat(timespec="seconds"), duration, dest.stat().st_size,
                 int(partial), key))
            for old in replaced:
                log.info("better copy of %s replaces %s", t.stream_title, old)
                library.replace_copy(old, new_rel)
    except Exception:
        log.exception("finalizing a track failed")


def recover_incomplete():
    """Temp files left by a crash: move them into the library so nothing is lost."""
    leftovers = [p for p in INCOMPLETE_DIR.glob("*") if p.is_file()]
    if not leftovers:
        return
    dest = RECORDINGS_DIR / "_recovered"
    dest.mkdir(exist_ok=True)
    for p in leftovers:
        if p.stat().st_size < 4096:
            p.unlink(missing_ok=True)
            continue
        ts = datetime.fromtimestamp(p.stat().st_mtime)
        shutil.move(str(p), str(dest / f"{ts:%Y-%m-%d %H-%M-%S} {p.stem[:8]}{p.suffix}"))
