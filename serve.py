import hashlib
import hmac
import json
import os
import re
import tempfile
import threading
import time
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("PORT", 8000))
HOST = os.environ.get("HOST") or ("0.0.0.0" if "PORT" in os.environ else "127.0.0.1")
# Off: official Streamable embed. On: direct MP4 (private use only, see README).
DIRECT = os.environ.get("STREAMABLE_DIRECT") == "1"
PAGE = Path(__file__).with_name("index.html").read_bytes()

LIMIT, WINDOW, TTL = 60, 60, 300  # upstream lookups per window (s), cache life (s)
lock = threading.Lock()
hits = deque()
cache = {}

DATA = Path(os.environ.get("DATA_DIR", Path(__file__).with_name("data")))
MEDIA, INDEX = DATA / "media", DATA / "codes.json"
MEDIA.mkdir(parents=True, exist_ok=True)
KEY = os.environ.get("UPLOAD_KEY", "")
MAX_FILE = int(os.environ.get("MAX_MB", 200)) << 20
MAX_TOTAL = int(os.environ.get("MAX_TOTAL_MB", 2000)) << 20
TYPES = {"mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm", "ogv": "video/ogg"}
codes = json.loads(INDEX.read_text()) if INDEX.exists() else {}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Rejected(Exception):
    pass


def find(key):
    return next((c for c, e in list(codes.items()) if e["key"] == key), None)


def title_for(kind, src):
    url = (f"https://www.youtube.com/oembed?format=json&url=https://youtu.be/{src}" if kind == "yt"
           else f"https://api.streamable.com/oembed.json?url=https://streamable.com/{src}")
    try:
        with urllib.request.urlopen(url, timeout=8) as res:
            return json.load(res).get("title") or "video"
    except Exception:
        return "video"


def register(kind, key, src, title, temp=None, ext=None, size=0):
    """One code per video: the same key always returns the first code."""
    with lock:
        if code := find(key):
            return code
        if temp and size + sum(e.get("size", 0) for e in codes.values()) > MAX_TOTAL:
            raise Rejected("Server storage is full")
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower())[:32].strip("-") or "video"
        digest = hashlib.sha256(key.encode()).hexdigest()
        n = 6
        while (code := f"{kind}-{slug}-{digest[:n]}") in codes:
            n += 2
        entry = {"type": kind, "key": key, "src": src, "title": title}
        if temp:
            entry.update(file=f"{code}.{ext}", size=size)
            os.replace(temp, MEDIA / entry["file"])
        codes[code] = entry
        swap = INDEX.with_suffix(".tmp")
        swap.write_text(json.dumps(codes))
        os.replace(swap, INDEX)
        return code


def lookup(code):
    """Return the MP4 URL, or None when the rate limit is hit."""
    now = time.monotonic()
    with lock:
        if code in cache and cache[code][1] > now:
            return cache[code][0]
        while hits and hits[0] <= now - WINDOW:
            hits.popleft()
        if len(hits) >= LIMIT:
            return None
        hits.append(now)

    req = urllib.request.Request(
        f"https://api.streamable.com/videos/{code}",
        headers={"User-Agent": "video-viewer"},
    )
    with urllib.request.urlopen(req, timeout=10) as res:
        files = json.load(res)["files"]
    src = (files.get("mp4") or files["mp4-mobile"])["url"]
    if src.startswith("//"):
        src = "https:" + src

    with lock:
        if len(cache) >= 500:
            cache.clear()
        cache[code] = (src, now + TTL)
    return src


class Handler(BaseHTTPRequestHandler):
    timeout = 30  # drop stalled connections

    def drain(self, length):
        while length > 0 and (chunk := self.rfile.read(min(length, 65536))):
            length -= len(chunk)

    def store(self, stream, limit, title, kind, key=None, ext="", length=None):
        """Stream to disk, check it is a video, then register it."""
        if ext not in TYPES:
            raise Rejected("Use MP4, MOV, WebM or OGV")
        digest, head, size = hashlib.sha256(), b"", 0
        fd, temp = tempfile.mkstemp(dir=MEDIA, suffix=".part")
        try:
            with os.fdopen(fd, "wb") as out:
                while size < limit and (chunk := stream.read(min(limit - size, 65536))):
                    head = head or chunk[:12]
                    digest.update(chunk)
                    out.write(chunk)
                    size += len(chunk)
            if length is not None and size != length:
                raise Rejected("Upload was cut off")
            if size > MAX_FILE:
                raise Rejected("Video is too large")
            if not (head[4:8] in (b"ftyp", b"moov") or head[:4] in (b"\x1aE\xdf\xa3", b"OggS")):
                raise Rejected("That is not a video file")
            return register(kind, key or f"{kind}:{digest.hexdigest()}", None, title, temp, ext, size)
        finally:
            if os.path.exists(temp):
                os.remove(temp)

    def save_discord(self, src, title):
        url = urlparse(src)
        match = re.fullmatch(r"/attachments/\d+/\d+/[^/]+\.(mp4|mov|webm|ogv)", url.path, re.I)
        if url.scheme != "https" or url.netloc != "cdn.discordapp.com" or not match:
            raise Rejected("Not a Discord video link")
        key = f"dc:{url.path}"
        if code := find(key):
            return code
        try:
            req = urllib.request.Request(src, headers={"User-Agent": "video-viewer"})
            with OPENER.open(req, timeout=20) as res:
                return self.store(res, MAX_FILE + 1, title, "dc", key, match[1].lower())
        except OSError as e:
            self.log_error("Discord download failed: %r", e)
            raise Rejected("Could not download it. The Discord link may have expired.")

    def do_POST(self):
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        length = int(self.headers.get("Content-Length") or 0)
        if url.path != "/api/save" or not 0 <= length <= MAX_FILE:
            return self.send(413 if length > MAX_FILE else 404, {"error": "Rejected (too large?)"})
        given = self.headers.get("X-Upload-Key", "").encode()
        # A public server with no key set refuses all saves.
        if not (hmac.compare_digest(given, KEY.encode()) if KEY else HOST == "127.0.0.1"):
            self.drain(length)
            return self.send(403, {"error": "Wrong or missing upload key"})
        kind, src = query.get("type"), query.get("src", "")
        title = query.get("title", "").strip()[:80]
        try:
            if kind == "fl":
                code = self.store(self.rfile, length, title or "video", "fl", ext=query.get("ext", "").lower(), length=length)
            elif kind == "dc":
                code = self.save_discord(src, title or "video")
            else:
                pattern = {"yt": r"[A-Za-z0-9_-]{11}", "st": r"[a-z0-9]{1,16}"}.get(kind)
                if not pattern or not re.fullmatch(pattern, src):
                    raise Rejected("Bad video")
                key = f"{kind}:{src}"
                code = find(key) or register(kind, key, src, title or title_for(kind, src))
        except Rejected as e:
            return self.send(400, {"error": str(e)})
        self.send(200, {"code": code, "title": codes[code]["title"]})

    def media(self, code):
        entry = codes.get(code)
        if not entry or "file" not in entry:
            return self.send(404, {"error": "Unknown code"})
        path = MEDIA / entry["file"]
        size = path.stat().st_size
        start, end, status = 0, size - 1, 200
        # Range support is what makes seeking and reverse work.
        if m := re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "")):
            a, b = m.groups()
            if a:
                start, end = int(a), min(int(b), end) if b else end
            elif b:
                start = max(size - int(b), 0)
            if start > end:
                return self.send(416, {"error": "Bad range"})
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", TYPES[path.suffix[1:]])
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Content-Type-Options", "nosniff")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with path.open("rb") as f:
                f.seek(start)
                left = end - start + 1
                while left and (chunk := f.read(min(left, 65536))):
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except OSError:
            pass  # the player dropped the connection to seek

    def send(self, status, body, ctype="application/json"):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            return self.send(200, PAGE, "text/html; charset=utf-8")
        if url.path == "/health":
            return self.send(200, {"ok": True})
        if url.path.startswith("/media/"):
            return self.media(url.path[7:])
        if url.path == "/api/code":
            code = parse_qs(url.query).get("c", [""])[0].lower()
            entry = codes.get(code)
            if not entry:
                return self.send(404, {"error": "Unknown code"})
            return self.send(200, {"code": code, "type": entry["type"], "src": entry["src"], "title": entry["title"]})
        if url.path != "/api/streamable":
            return self.send(404, {"error": "Not found"})

        code = parse_qs(url.query).get("id", [""])[0]
        if not re.fullmatch(r"[a-z0-9]{1,16}", code):
            return self.send(400, {"error": "Bad Streamable code"})
        if not DIRECT:
            return self.send(200, {"embed": f"https://streamable.com/e/{code}"})
        try:
            src = lookup(code)
        except Exception as e:
            self.log_error("Streamable lookup failed: %r", e)
            return self.send(502, {"error": "Streamable lookup failed"})
        if src is None:
            return self.send(429, {"error": "Too many lookups, try again in a minute"})
        self.send(200, {"url": src})


if __name__ == "__main__":
    print(f"Video viewer on {HOST}:{PORT} (direct Streamable: {DIRECT})", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
