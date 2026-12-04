# Radio Recorder

Self-hosted web app that records internet radio streams into tagged audio files, one file per song.

- **Stations**: add any number of stream URLs (MP3/AAC Icecast/SHOUTcast streams, PLS/M3U
  playlists, HLS `.m3u8`), or pick them from the **station directory** (about 65,000 stations from
  [radio-browser.info](https://www.radio-browser.info), downloaded locally, searchable by name/genre,
  country, codec, and refreshed automatically every 24 h).
- **Recording**: record any number of stations at the same time, continuously or on a **schedule**
  (once, or weekly on chosen days, also past midnight). Continuous recordings resume after a
  restart. Dropped connections reconnect automatically.
- **One file per track**: the stream is cut at every title change (ICY metadata), at an MPEG/ADTS
  frame boundary, so no glitches. Streams without titles are split every N minutes.
- **Tags**: title, artist, album (= station), album artist, date/time, genre, track number,
  internet radio station name (TRSN), station homepage (WORS), stream URL, raw stream title,
  comment, and the **station logo as cover art**. MP3: ID3v2.3. AAC: remuxed losslessly to M4A
  with MP4 tags (or re-encoded to MP3 with ID3 tags, see Settings).
- **No duplicates** (on by default): songs are matched by artist + title across all stations and
  only the best copy is kept. A complete copy replaces an incomplete one, a copy at least 3 s longer
  replaces a shorter one, otherwise the new copy is discarded. Playlists follow the replacement.
  Recordings split by time and streams without titles are never deduplicated. Settings has a button
  to clean up duplicates already in the library.
- **Library**: `/recordings/<Station>/<YYYY-MM-DD>/<HH-MM-SS> - Artist - Title.mp3`. Browse,
  search, play in the browser (a single file, a whole folder, or a playlist, with a queue),
  download single files or folders as ZIP, delete.
- **Playlists**: build playlists from recordings, reorder, play/shuffle, download as M3U (links
  to this server, e.g. for VLC) or as ZIP.
- **Listen live** to any station before you record it.

No login, single user. **Don't expose it to the internet unprotected**: anyone who can reach it
can control it. If you need remote access, put it behind a reverse proxy with authentication or a VPN.

## Run

The image is built by GitHub Actions and published to the GitHub Container Registry for
`linux/amd64` and `linux/arm64` (e.g. Raspberry Pi 4/5):

```sh
mkdir radio-recorder && cd radio-recorder
curl -O https://raw.githubusercontent.com/DK1MI/radio-recorder/main/docker-compose.yml
docker compose up -d
```

Open http://localhost:8000. Update with `docker compose pull && docker compose up -d`.

`docker-compose.yml`:

| Setting | Meaning |
|---|---|
| `TZ` | Time zone for schedules and file names (e.g. `Europe/Berlin`) |
| `PUID` / `PGID` | Owner of the recorded files on the host (default 1000) |
| `./recordings:/recordings` | Audio files |
| `./data:/data` | SQLite database, settings, cached station logos |

Without compose:

```sh
docker run -d --name radio-recorder -p 8000:8000 -e TZ=Europe/Berlin \
  -v "$PWD/data:/data" -v "$PWD/recordings:/recordings" --restart unless-stopped \
  ghcr.io/dk1mi/radio-recorder:latest
```

Build it yourself instead: clone the repository and run `docker compose up -d --build` after
replacing `image:` with `build: .` in `docker-compose.yml`.

### Image tags

| Tag | Built from |
|---|---|
| `latest` | every push to `main` |
| `1.2.3`, `1.2` | git tags `v1.2.3` |
| `sha-abc1234` | every published commit |

Pull requests are built (both architectures) but not published.

## Settings (in the web UI)

- **Split every … minutes**: for streams without track titles, and for very long "tracks" (talk shows).
- **AAC output**: M4A (lossless, MP4 tags) or MP3 (re-encoded, ID3 tags).
- **Delete incomplete tracks**: the song that was already playing when recording started, and the
  one cut off when it stopped, are marked *incomplete*; this option deletes them instead.
- **Keep only the best copy of each song**: deduplication (see above). Turn it off if you record
  shows or news whose title repeats although the content differs.
- **Delete tracks shorter than … seconds**: drops jingles and station IDs.
- **Directory refresh interval** (0 = only via the "Update list" button).

## Notes and limits

- Track boundaries follow the stream's title updates, which some stations send a few seconds
  early or late, so a file may start/end slightly off the song.
- HLS streams and Ogg/Opus/FLAC streams are read through ffmpeg. They carry no ICY titles, so they
  are split by time (Ogg/Opus/FLAC are converted to MP3).
- Files that crashed mid-recording (power loss) are moved to `recordings/_recovered/` on the next start.
- Files you copy into `/recordings` yourself show up in the library and can be played as well.

## Development

```sh
pip install -r requirements.txt   # ffmpeg must be installed
DATA_DIR=./data RECORDINGS_DIR=./recordings uvicorn app.main:app --reload
```

Backend: FastAPI + SQLite (`app/`); the stream client (`streamclient.py`) speaks raw HTTP/ICY
because standard HTTP libraries reject SHOUTcast's `ICY 200 OK`. Frontend: plain JS module in
`app/static/`, no build step.
