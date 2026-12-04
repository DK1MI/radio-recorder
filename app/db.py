import json
import sqlite3
import threading

from .config import DB_PATH, DEFAULT_SETTINGS

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    homepage TEXT DEFAULT '',
    favicon TEXT DEFAULT '',
    genre TEXT DEFAULT '',
    country TEXT DEFAULT '',
    codec TEXT DEFAULT '',
    bitrate INTEGER DEFAULT 0,
    rb_uuid TEXT DEFAULT '',
    record INTEGER DEFAULT 0,      -- continuous recording on (resumed after restart)
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id INTEGER NOT NULL REFERENCES stations(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,            -- 'once' | 'weekly'
    start_at TEXT DEFAULT '',      -- once: 'YYYY-MM-DDTHH:MM'
    end_at TEXT DEFAULT '',
    days TEXT DEFAULT '',          -- weekly: '0,1,2' (0 = Monday)
    start_time TEXT DEFAULT '',    -- weekly: 'HH:MM'
    end_time TEXT DEFAULT '',      -- weekly: 'HH:MM' (<= start means next day)
    enabled INTEGER DEFAULT 1,
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,     -- relative to RECORDINGS_DIR
    station_id INTEGER,
    station_name TEXT,
    artist TEXT,
    title TEXT,
    stream_title TEXT,
    started_at TEXT,
    duration REAL DEFAULT 0,
    size INTEGER DEFAULT 0,
    partial INTEGER DEFAULT 0,
    song_key TEXT                  -- normalized artist+title; NULL = not deduplicated
);
CREATE INDEX IF NOT EXISTS idx_rec_station ON recordings(station_id);
CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS playlist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS directory (
    uuid TEXT PRIMARY KEY,
    name TEXT, url TEXT, homepage TEXT, favicon TEXT, tags TEXT,
    country TEXT, countrycode TEXT, state TEXT, language TEXT,
    codec TEXT, bitrate INTEGER, hls INTEGER, votes INTEGER, clickcount INTEGER
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
        _conn.executescript(SCHEMA)
        _migrate(_conn)
    return _conn


def _migrate(c):
    cols = {r[1] for r in c.execute("PRAGMA table_info(recordings)")}
    if "song_key" not in cols:
        c.execute("ALTER TABLE recordings ADD COLUMN song_key TEXT")
        from .library import song_key  # late import: library imports db
        for r in c.execute("SELECT id, artist, title FROM recordings WHERE stream_title != ''").fetchall():
            c.execute("UPDATE recordings SET song_key=? WHERE id=?", (song_key(r[1], r[2]), r[0]))
    c.execute("CREATE INDEX IF NOT EXISTS idx_rec_song ON recordings(song_key)")


def query(sql, args=()):
    with _lock:
        return [dict(r) for r in conn().execute(sql, args).fetchall()]


def one(sql, args=()):
    rows = query(sql, args)
    return rows[0] if rows else None


def execute(sql, args=()):
    with _lock:
        cur = conn().execute(sql, args)
        return cur.lastrowid


def executemany(sql, rows):
    with _lock:
        conn().executemany(sql, rows)


class transaction:
    def __enter__(self):
        _lock.acquire()
        conn().execute("BEGIN")
        return conn()

    def __exit__(self, exc_type, exc, tb):
        try:
            conn().execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            _lock.release()


def get_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    for r in query("SELECT key, value FROM settings"):
        if r["key"] in s:
            s[r["key"]] = json.loads(r["value"])
    return s


def save_settings(values: dict):
    for k, v in values.items():
        if k in DEFAULT_SETTINGS:
            execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (k, json.dumps(v)))


def get_meta(key, default=None):
    r = one("SELECT value FROM meta WHERE key=?", (key,))
    return r["value"] if r else default


def set_meta(key, value):
    execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(value)))
