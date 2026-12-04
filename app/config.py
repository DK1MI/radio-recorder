import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
RECORDINGS_DIR = Path(os.environ.get("RECORDINGS_DIR", "/recordings"))
DB_PATH = DATA_DIR / "radio.db"
COVERS_DIR = DATA_DIR / "covers"
# Temporary files of tracks being recorded live here (hidden in the library).
INCOMPLETE_DIR = RECORDINGS_DIR / ".incomplete"

USER_AGENT = "RadioRecorder/1.0"

DEFAULT_SETTINGS = {
    # Split recordings by time when a stream sends no track titles (minutes).
    "split_minutes": 60,
    # AAC streams: "m4a" (lossless remux, MP4 tags) or "mp3" (transcode, ID3 tags).
    "aac_output": "m4a",
    # MP3 bitrate when transcoding (AAC→MP3 or HLS/Ogg streams).
    "mp3_bitrate": 192,
    # Delete the first/last track of a session (started/stopped mid-song).
    "discard_partial": False,
    # Keep only the best copy of each song (by artist + title, across all stations).
    "dedupe": True,
    # Delete tracks shorter than this (jingles, ads). 0 = keep everything.
    "min_track_seconds": 0,
    # Station directory (radio-browser.info): refresh interval in hours, 0 = never automatically.
    "directory_refresh_hours": 24,
}


def ensure_dirs():
    for d in (DATA_DIR, RECORDINGS_DIR, COVERS_DIR, INCOMPLETE_DIR):
        d.mkdir(parents=True, exist_ok=True)
