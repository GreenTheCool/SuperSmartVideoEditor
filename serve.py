#!/usr/bin/env python3
import json
import os
import re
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
    timeout = 15  # drop stalled connections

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
