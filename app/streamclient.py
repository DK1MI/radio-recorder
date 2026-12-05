"""Minimal streaming HTTP client for internet radio.

Python HTTP libraries reject SHOUTcast's "ICY 200 OK" status line, so this module speaks
HTTP/1.0 over a raw asyncio connection and handles ICY metadata itself. HLS and formats that
cannot be cut at arbitrary byte positions (Ogg, FLAC, ...) are read through ffmpeg instead.
"""
import asyncio
import re
import ssl
from urllib.parse import urljoin, urlsplit

from .config import USER_AGENT

READ_TIMEOUT = 30
CONNECT_TIMEOUT = 15
MAX_PLAYLIST = 256 * 1024


class StreamError(Exception):
    pass


def content_format(ctype: str) -> str:
    c = (ctype or "").split(";")[0].strip().lower()
    if c in ("audio/mpeg", "audio/mp3", "audio/mpeg3", "audio/x-mpeg", "audio/mpg"):
        return "mp3"
    if c in ("audio/aac", "audio/aacp", "audio/x-aac", "audio/x-aacp", "audio/aac-adts"):
        return "aac"
    if c in ("audio/x-scpls", "application/pls+xml", "audio/scpls"):
        return "pls"
    if c in ("audio/x-mpegurl", "audio/mpegurl", "application/x-mpegurl",
             "application/vnd.apple.mpegurl", "application/vnd.apple.mpegurl.audio"):
        return "m3u"
    if c.startswith("text/html"):
        return "html"
    if c.startswith("text/") or c in ("application/octet-stream", ""):
        return "unknown"
    return "other"  # ogg, flac, opus, ...


def sniff_format(data: bytes) -> str:
    head = data[:16].lstrip()
    if head.startswith(b"#EXTM3U") or head.lower().startswith(b"http"):
        return "m3u"
    if head.lower().startswith(b"[playlist]"):
        return "pls"
    if data[:3] == b"ID3":
        return "mp3"
    if data[:4] == b"OggS" or data[:4] == b"fLaC":
        return "other"
    i = find_sync(data, "aac")
    if 0 <= i < 4096:
        return "aac"
    i = find_sync(data, "mp3")
    if 0 <= i < 4096:
        return "mp3"
    if data[:1] == b"<":
        return "html"
    return "other"


# ---------------------------------------------------------------- frame sync

_BR = {
    (1, 1): [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448],
    (1, 2): [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384],
    (1, 3): [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
    (2, 1): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256],
    (2, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
}
_SR = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def _mp3_frame_len(b, i):
    if b[i] != 0xFF or (b[i + 1] & 0xE0) != 0xE0:
        return 0
    ver = (b[i + 1] >> 3) & 3
    layer_bits = (b[i + 1] >> 1) & 3
    if ver == 1 or layer_bits == 0:
        return 0
    bri = (b[i + 2] >> 4) & 0xF
    sri = (b[i + 2] >> 2) & 3
    pad = (b[i + 2] >> 1) & 1
    if bri in (0, 15) or sri == 3:
        return 0
    layer = 4 - layer_bits
    v = 1 if ver == 3 else 2
    br = _BR[(1, layer) if v == 1 else (2, 1 if layer == 1 else 2)][bri] * 1000
    sr = _SR[ver][sri]
    if layer == 1:
        return (12 * br // sr + pad) * 4
    if layer == 3 and v == 2:
        return 72 * br // sr + pad
    return 144 * br // sr + pad


def _adts_frame_len(b, i):
    if b[i] != 0xFF or (b[i + 1] & 0xF6) != 0xF0:
        return 0
    if ((b[i + 2] >> 2) & 0xF) > 12:  # sampling frequency index
        return 0
    n = ((b[i + 3] & 3) << 11) | (b[i + 4] << 3) | (b[i + 5] >> 5)
    return n if n >= 7 else 0


def mp3_bitrate_of(buf: bytes) -> int:
    """Bitrate (kbps) from the first valid MP3 frame header in buf, or 0."""
    i = find_sync(buf, "mp3")
    if i < 0:
        return 0
    ver = (buf[i + 1] >> 3) & 3
    layer = 4 - ((buf[i + 1] >> 1) & 3)
    bri = (buf[i + 2] >> 4) & 0xF
    return _BR[(1, layer) if ver == 3 else (2, 1 if layer == 1 else 2)][bri]


def find_sync(buf: bytes, fmt: str) -> int:
    """Offset of the first plausible frame header in buf, or -1.

    A header counts when the following frame header also checks out, or when the following
    frame lies beyond the buffer."""
    fl = _mp3_frame_len if fmt == "mp3" else _adts_frame_len
    n = len(buf)
    i = buf.find(b"\xff")
    while 0 <= i < n - 6:
        ln = fl(buf, i)
        if ln:
            j = i + ln
            if j >= n - 6 or fl(buf, j):
                return i
        i = buf.find(b"\xff", i + 1)
    return -1


# ---------------------------------------------------------------- ICY metadata

_TITLE_RE = re.compile(rb"StreamTitle='(.*?)';(?=[A-Za-z]+=|\s*$)", re.S)


def parse_icy_meta(block: bytes):
    block = block.rstrip(b"\x00")
    m = _TITLE_RE.search(block)
    if not m:
        return None
    raw = m.group(1)
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace").strip()


def split_artist_title(stream_title: str):
    if not stream_title:
        return "", ""
    for sep in (" - ", " – ", " — ", " | "):
        if sep in stream_title:
            a, t = stream_title.split(sep, 1)
            return a.strip(), t.strip()
    return "", stream_title.strip()


# ---------------------------------------------------------------- sources

class IcyStream:
    has_meta_support = True

    def __init__(self, reader, writer, headers, fmt, first: bytes, url):
        self.reader, self.writer, self.headers = reader, writer, headers
        self.fmt, self._first, self.url = fmt, first, url
        self.metaint = int(headers.get("icy-metaint") or 0)
        self.has_meta = self.metaint > 0
        self.icy_name = headers.get("icy-name", "")
        self.icy_genre = headers.get("icy-genre", "")

    async def _read(self, n):
        if self._first:
            d, self._first = self._first[:n], self._first[n:]
            return d
        d = await asyncio.wait_for(self.reader.read(n), READ_TIMEOUT)
        if not d:
            raise StreamError("stream ended")
        return d

    async def _read_exact(self, n):
        out = bytearray()
        while len(out) < n:
            out += await self._read(n - len(out))
        return bytes(out)

    async def events(self):
        """Yields ('audio', bytes) and ('meta', title) tuples."""
        if not self.metaint:
            while True:
                yield "audio", await self._read(16384)
        while True:
            left = self.metaint
            while left:
                d = await self._read(min(left, 16384))
                left -= len(d)
                yield "audio", d
            ln = (await self._read_exact(1))[0] * 16
            if ln:
                title = parse_icy_meta(await self._read_exact(ln))
                if title is not None:
                    yield "meta", title

    async def close(self):
        try:
            self.writer.close()
        except Exception:
            pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        await self.close()


class FfmpegStream:
    """Reads a stream through ffmpeg: copy AAC to ADTS (HLS) or transcode to MP3."""

    has_meta = False

    def __init__(self, url, mode, mp3_bitrate=192):
        self.url, self.mode = url, mode
        self.fmt = "aac" if mode == "adts" else "mp3"
        self.mp3_bitrate = mp3_bitrate
        self.proc = None
        self.icy_name = self.icy_genre = ""

    async def start(self):
        if self.mode == "adts":
            out = ["-c:a", "copy", "-f", "adts"]
        else:
            out = ["-c:a", "libmp3lame", "-b:a", f"{self.mp3_bitrate}k", "-f", "mp3"]
        args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                "-user_agent", USER_AGENT, "-reconnect", "1", "-reconnect_streamed", "1",
                "-reconnect_delay_max", "10", "-rw_timeout", str(READ_TIMEOUT * 1_000_000),
                "-i", self.url, "-vn", "-map", "0:a:0", *out, "pipe:1"]
        self.proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL)
        first = await asyncio.wait_for(self.proc.stdout.read(16384), 60)
        if not first:
            err = (await self.proc.stderr.read()).decode(errors="replace").strip()
            await self.close()
            raise StreamError(f"ffmpeg: {err.splitlines()[-1] if err else 'no audio'}")
        self._first = first
        return self

    async def events(self):
        if self._first:
            d, self._first = self._first, b""
            yield "audio", d
        while True:
            d = await asyncio.wait_for(self.proc.stdout.read(16384), READ_TIMEOUT * 2)
            if not d:
                raise StreamError("ffmpeg stream ended")
            yield "audio", d

    async def close(self):
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
            await self.proc.wait()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        await self.close()


async def _connect(url, want_meta):
    """Open url and return (reader, writer, status, headers, final_url), following redirects."""
    for _ in range(8):
        u = urlsplit(url)
        if u.scheme not in ("http", "https"):
            raise StreamError(f"unsupported URL scheme: {u.scheme or url}")
        port = u.port or (443 if u.scheme == "https" else 80)
        ctx = ssl.create_default_context() if u.scheme == "https" else None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(u.hostname, port, ssl=ctx,
                                        server_hostname=u.hostname if ctx else None,
                                        limit=1 << 20),
                CONNECT_TIMEOUT)
        except (OSError, asyncio.TimeoutError) as e:
            raise StreamError(f"cannot connect to {u.hostname}: {e or 'timeout'}") from e
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        host = u.hostname if not u.port else f"{u.hostname}:{u.port}"
        meta_hdr = "Icy-MetaData: 1\r\n" if want_meta else ""
        req = (f"GET {path} HTTP/1.0\r\nHost: {host}\r\nUser-Agent: {USER_AGENT}\r\n"
               f"Accept: */*\r\n{meta_hdr}Connection: close\r\n\r\n")
        writer.write(req.encode())
        await writer.drain()
        try:
            status_line = await asyncio.wait_for(reader.readline(), READ_TIMEOUT)
            headers = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), READ_TIMEOUT)
                line = line.strip()
                if not line:
                    break
                if b":" in line:
                    k, v = line.split(b":", 1)
                    headers[k.decode("latin-1").strip().lower()] = v.decode("utf-8", "replace").strip()
        except (asyncio.TimeoutError, OSError, ValueError) as e:
            writer.close()
            raise StreamError(f"bad response from {u.hostname}") from e
        parts = status_line.decode("latin-1").split()
        if len(parts) < 2 or not parts[1].isdigit():
            writer.close()
            raise StreamError(f"bad status line: {status_line[:60]!r}")
        status = int(parts[1])
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            writer.close()
            url = urljoin(url, headers["location"])
            continue
        if status != 200:
            writer.close()
            raise StreamError(f"HTTP {status} from {u.hostname}")
        return reader, writer, headers, url
    raise StreamError("too many redirects")


def _playlist_urls(text: str, base: str):
    urls = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        if "=" in line and line.lower().startswith("file"):
            line = line.split("=", 1)[1].strip()
        elif "=" in line and not line.lower().startswith("http"):
            continue
        urls.append(urljoin(base, line))
    return [u for u in urls if u.startswith(("http://", "https://"))]


def _is_hls(text: str) -> bool:
    return "#EXT-X-" in text


async def open_source(url: str, mp3_bitrate=192, want_meta=True, depth=0):
    """Open a station URL. Resolves PLS/M3U playlists; returns an IcyStream or FfmpegStream."""
    if depth > 3:
        raise StreamError("playlist nesting too deep")
    if urlsplit(url).path.lower().endswith(".m3u8"):
        return await _ffmpeg_hls(url, mp3_bitrate)
    reader, writer, headers, final = await _connect(url, want_meta)
    fmt = content_format(headers.get("content-type", ""))
    first = b""
    if fmt in ("unknown", "m3u", "pls"):
        try:
            first = await asyncio.wait_for(reader.read(16384), READ_TIMEOUT)
        except asyncio.TimeoutError:
            first = b""
        if fmt == "unknown":
            fmt = sniff_format(first)
    if fmt in ("m3u", "pls"):
        data = bytearray(first)
        try:
            while len(data) < MAX_PLAYLIST:
                d = await asyncio.wait_for(reader.read(65536), 10)
                if not d:
                    break
                data += d
        except asyncio.TimeoutError:
            pass
        writer.close()
        text = data.decode("utf-8", "replace")
        if _is_hls(text):
            return await _ffmpeg_hls(final, mp3_bitrate)
        for u in _playlist_urls(text, final):
            try:
                return await open_source(u, mp3_bitrate, want_meta, depth + 1)
            except StreamError:
                continue
        raise StreamError("playlist contains no working stream")
    if fmt == "html":
        writer.close()
        raise StreamError("URL returns a web page, not an audio stream")
    if fmt == "other":
        writer.close()
        s = FfmpegStream(final, "mp3", mp3_bitrate)
        return await s.start()
    return IcyStream(reader, writer, headers, fmt, first, final)


async def _ffmpeg_hls(url, mp3_bitrate):
    try:
        return await FfmpegStream(url, "adts", mp3_bitrate).start()
    except StreamError:
        return await FfmpegStream(url, "mp3", mp3_bitrate).start()
