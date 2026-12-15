"""Tiny HTTP server for the podcast feed with HTTP Range support.

Spotify (and podcast apps) download MP3s with Range requests, which Python's
http.server.SimpleHTTPRequestHandler does not support — hence this handler.
It only serves files under data/podcast_feed (podcast.xml + episodes/*.mp3).
"""
from __future__ import annotations

import mimetypes
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import config

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


class _Handler(BaseHTTPRequestHandler):
    root: Path = config.PODCAST_DIR
    server_version = "LCCMPublisher/1.0"

    def log_message(self, fmt, *args):  # keep console quiet-ish
        pass

    def _resolve(self) -> Path | None:
        raw = unquote(urlparse(self.path).path)
        if raw in ("/", ""):
            raw = "/" + config.FEED_FILENAME
        target = (self.root / raw.lstrip("/")).resolve()
        try:
            target.relative_to(self.root.resolve())
        except ValueError:
            return None
        return target

    def _handle(self, head_only: bool) -> None:
        if urlparse(self.path).path in ("/health",):
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
            return
        target = self._resolve()
        if target is None or not target.is_file():
            self.send_error(404, "Not found")
            return
        size = target.stat().st_size
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.suffix.lower() == ".xml":
            ctype = "application/rss+xml; charset=utf-8"
        range_header = self.headers.get("Range", "")
        m = _RANGE_RE.match(range_header) if range_header else None
        if m and not head_only or (m and head_only):
            start_s, end_s = m.group(1), m.group(2)
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
            if start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            end = min(end, size - 1)
            length = end - start + 1
            self.send_response(206)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(length))
            self.end_headers()
            if not head_only:
                with target.open("rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(1024 * 64, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        if not head_only:
            with target.open("rb") as fh:
                while True:
                    chunk = fh.read(1024 * 64)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

    def do_GET(self):
        self._handle(False)

    def do_HEAD(self):
        self._handle(True)


class PodcastServer:
    def __init__(self, port: int = 8765):
        self.port = int(port)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._httpd is not None

    @property
    def base_url(self) -> str:
        return f"http://localhost:{self.port}"

    @property
    def feed_url(self) -> str:
        return f"{self.base_url}/{config.FEED_FILENAME}"

    def start(self) -> None:
        if self._httpd is not None:
            return
        config.ensure_dirs()
        handler = type("BoundHandler", (_Handler,), {"root": config.PODCAST_DIR})
        self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
            self._thread = None
