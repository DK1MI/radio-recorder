"""Station directory from radio-browser.info, cached locally in SQLite and refreshed periodically."""
import asyncio
import logging
import random
import time

import httpx

from . import db
from .config import USER_AGENT

log = logging.getLogger("directory")

FALLBACK_SERVERS = ["de1.api.radio-browser.info", "de2.api.radio-browser.info",
                    "fi1.api.radio-browser.info", "nl1.api.radio-browser.info"]
PAGE = 10000

state = {"running": False, "progress": 0, "error": ""}


async def _servers(client):
    try:
        r = await client.get("https://all.api.radio-browser.info/json/servers", timeout=15)
        names = sorted({s["name"] for s in r.json() if s.get("name")})
        if names:
            random.shuffle(names)
            return names
    except Exception as e:
        log.info("server list unavailable (%s), using fallbacks", e)
    names = FALLBACK_SERVERS[:]
    random.shuffle(names)
    return names


def _row(s):
    return (s.get("stationuuid"), (s.get("name") or "").strip(),
            s.get("url_resolved") or s.get("url") or "", s.get("homepage") or "",
            s.get("favicon") or "", s.get("tags") or "", s.get("country") or "",
            s.get("countrycode") or "", s.get("state") or "", s.get("language") or "",
            (s.get("codec") or "").upper(), int(s.get("bitrate") or 0), int(s.get("hls") or 0),
            int(s.get("votes") or 0), int(s.get("clickcount") or 0))


async def refresh():
    """Download the full station list (paged) and replace the local copy."""
    if state["running"]:
        return
    state.update(running=True, progress=0, error="")
    try:
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=120,
                                     follow_redirects=True) as client:
            last = None
            for server in await _servers(client):
                try:
                    rows, offset = [], 0
                    while True:
                        r = await client.get(f"https://{server}/json/stations", params={
                            "hidebroken": "true", "order": "stationuuid",
                            "limit": PAGE, "offset": offset})
                        r.raise_for_status()
                        page = r.json()
                        rows += [_row(s) for s in page if s.get("stationuuid")]
                        state["progress"] = len(rows)
                        if len(page) < PAGE:
                            break
                        offset += PAGE
                    break
                except Exception as e:
                    last = e
                    log.warning("directory download from %s failed: %s", server, e)
            else:
                raise RuntimeError(f"all directory servers failed: {last}")
        rows = [r for r in rows if r[1] and r[2]]
        await asyncio.to_thread(_store, rows)
        db.set_meta("directory_updated", int(time.time()))
        log.info("station directory updated: %d stations", len(rows))
    except Exception as e:
        state["error"] = str(e)
        log.error("directory refresh failed: %s", e)
    finally:
        state["running"] = False


def _store(rows):
    with db.transaction() as c:
        c.execute("DELETE FROM directory")
        c.executemany("INSERT OR REPLACE INTO directory VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)


def info():
    updated = db.get_meta("directory_updated")
    return {"count": db.one("SELECT COUNT(*) n FROM directory")["n"],
            "updated": int(updated) if updated else None, **state}


def search(q="", country="", tag="", codec="", language="", order="votes", limit=50, offset=0):
    where, args = [], []
    for word in q.split():
        where.append("(name LIKE ? OR tags LIKE ?)")
        args += [f"%{word}%", f"%{word}%"]
    if country:
        where.append("countrycode = ?")
        args.append(country)
    if tag:
        where.append("(',' || tags || ',') LIKE ?")
        args.append(f"%,{tag},%")
    if codec:
        where.append("codec = ?")
        args.append(codec.upper())
    if language:
        where.append("language LIKE ?")
        args.append(f"%{language}%")
    order_sql = {"votes": "votes DESC", "clicks": "clickcount DESC", "name": "name COLLATE NOCASE",
                 "bitrate": "bitrate DESC"}.get(order, "votes DESC")
    w = ("WHERE " + " AND ".join(where)) if where else ""
    total = db.one(f"SELECT COUNT(*) n FROM directory {w}", args)["n"]
    rows = db.query(f"SELECT * FROM directory {w} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                    args + [min(int(limit), 200), int(offset)])
    return {"total": total, "items": rows}


def facets():
    countries = db.query("SELECT countrycode code, MAX(country) name, COUNT(*) n FROM directory "
                         "WHERE countrycode != '' GROUP BY countrycode ORDER BY name")
    codecs = db.query("SELECT codec, COUNT(*) n FROM directory WHERE codec != '' "
                      "GROUP BY codec ORDER BY n DESC LIMIT 20")
    return {"countries": countries, "codecs": [c["codec"] for c in codecs]}


async def loop():
    """Refresh at startup when empty or stale, then whenever the interval has passed."""
    await asyncio.sleep(3)
    while True:
        try:
            hours = float(db.get_settings()["directory_refresh_hours"] or 0)
            updated = db.get_meta("directory_updated")
            empty = db.one("SELECT COUNT(*) n FROM directory")["n"] == 0
            stale = hours > 0 and (not updated or time.time() - int(updated) > hours * 3600)
            if (empty and not updated) or stale:
                await refresh()
        except Exception:
            log.exception("directory loop")
        await asyncio.sleep(600)
