"""Free public URL for the local podcast feed via a Cloudflare quick tunnel.

`cloudflared tunnel --url http://localhost:8765` needs no account and no cost,
but the trycloudflare.com hostname changes every time the tunnel restarts.
Spotify therefore needs updating (or a named tunnel) when it changes — this
is documented in the app and README. A stable alternative is a named tunnel
with a free Cloudflare account + your own domain, or hosting the same folder
on Cloudflare R2's free tier.
"""
from __future__ import annotations

import re
import subprocess
import threading
from typing import Callable

from . import config

_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

INSTALL_HINT = "winget install --id Cloudflare.cloudflared"


class TunnelError(RuntimeError):
    pass


class CloudflareTunnel:
    def __init__(self):
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.url: str = ""

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self, local_url: str, on_url: Callable[[str], None],
              on_log: Callable[[str], None] | None = None,
              on_exit: Callable[[str], None] | None = None) -> None:
        exe = config.find_tool("cloudflared")
        if not exe:
            raise TunnelError(
                f"cloudflared is not installed. Install it free with:\n  {INSTALL_HINT}\n"
                "then restart the app.")
        if self.is_running:
            return
        self._proc = subprocess.Popen(
            [exe, "tunnel", "--url", local_url],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **config.no_window_kwargs())
        assert self._proc.stdout is not None

        def reader():
            assert self._proc is not None and self._proc.stdout is not None
            # Binary readline(): text-mode iteration can buffer pipe output and
            # delay the trycloudflare URL line for a long time.
            while True:
                raw = self._proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip()
                if on_log:
                    on_log(line)
                m = _URL_RE.search(line)
                if m and not self.url:
                    self.url = m.group(0)
                    on_url(self.url)
            code = self._proc.poll() if self._proc else None
            if on_exit:
                on_exit(f"Tunnel stopped (exit {code}).")

        self._thread = threading.Thread(target=reader, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        self.url = ""
