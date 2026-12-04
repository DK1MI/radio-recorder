"""Timed recordings. Schedules are evaluated in the container's local time (TZ)."""
import asyncio
import logging
from datetime import date, datetime, time, timedelta

from . import db

log = logging.getLogger("scheduler")


def _t(s: str) -> time:
    h, m = s.split(":")[:2]
    return time(int(h), int(m))


def _windows(s: dict, around: datetime, days_back=1, days_fwd=8):
    """(start, end) windows of a schedule near `around`."""
    if s["kind"] == "once":
        try:
            yield datetime.fromisoformat(s["start_at"]), datetime.fromisoformat(s["end_at"])
        except (ValueError, TypeError):
            pass
        return
    try:
        st, et = _t(s["start_time"]), _t(s["end_time"])
    except (ValueError, AttributeError):
        return
    days = {int(d) for d in (s["days"] or "").split(",") if d.strip().isdigit()}
    for off in range(-days_back, days_fwd):
        d: date = around.date() + timedelta(days=off)
        if d.weekday() not in days:
            continue
        start = datetime.combine(d, st)
        end = datetime.combine(d, et)
        if end <= start:
            end += timedelta(days=1)
        yield start, end


def is_active(s: dict, now: datetime) -> bool:
    return bool(s["enabled"]) and any(a <= now < b for a, b in _windows(s, now))


def next_window(s: dict, now: datetime):
    """Current or next (start, end) window, or None."""
    if not s["enabled"]:
        return None
    future = sorted(w for w in _windows(s, now) if w[1] > now)
    return future[0] if future else None


def validate(s: dict) -> str | None:
    if s["kind"] == "once":
        try:
            a, b = datetime.fromisoformat(s["start_at"]), datetime.fromisoformat(s["end_at"])
        except (ValueError, TypeError):
            return "start and end date/time are required"
        if b <= a:
            return "end must be after start"
    elif s["kind"] == "weekly":
        try:
            _t(s["start_time"]), _t(s["end_time"])
        except (ValueError, AttributeError):
            return "start and end time are required (HH:MM)"
        if not [d for d in (s["days"] or "").split(",") if d.strip().isdigit()]:
            return "choose at least one weekday"
        if s["start_time"] == s["end_time"]:
            return "start and end time must differ"
    else:
        return "unknown schedule type"
    return None


async def apply(manager):
    now = datetime.now()
    schedules = db.query("SELECT * FROM schedules")
    active = {(s["station_id"], f"sched:{s['id']}") for s in schedules if is_active(s, now)}
    # stop schedule reasons that are no longer active
    for sid in list(manager.recorders):
        for reason in manager.reasons(sid):
            if reason.startswith("sched:") and (sid, reason) not in active:
                await manager.release(sid, reason)
    for sid, reason in active:
        if reason not in manager.reasons(sid):
            await manager.acquire(sid, reason)


async def loop(manager):
    while True:
        try:
            await apply(manager)
        except Exception:
            log.exception("scheduler")
        await asyncio.sleep(10)
