"""Live-test the free Cloudflare quick tunnel -> public podcast.xml URL."""
import sys
import threading
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dcc_app import config, rss  # noqa: E402
from dcc_app.server import PodcastServer  # noqa: E402
from dcc_app.tunnel import CloudflareTunnel  # noqa: E402


def main():
    settings = config.load_settings()
    config.ensure_dirs()
    rss.write_feed([], settings, "http://localhost:18766")
    server = PodcastServer(port=18766)
    server.start()
    print("local feed:", server.feed_url, flush=True)
    with urllib.request.urlopen(server.feed_url, timeout=10) as r:
        assert r.status == 200, r.status
    print("local feed OK", flush=True)

    found = {}
    event = threading.Event()

    def on_url(u):
        found["url"] = u
        event.set()
        print("public base:", u, flush=True)

    tun = CloudflareTunnel()
    try:
        tun.start(server.base_url, on_url=on_url,
                  on_log=lambda s: print("cf:", s[:160], flush=True) if "trycloudflare" in s or "error" in s.lower() else None)
        ok = event.wait(timeout=90)
        assert ok, "tunnel URL not received within 90s"
        public_feed = found["url"] + "/podcast.xml"
        print("fetching public feed:", public_feed, flush=True)
        import time
        body = None
        last_err = None
        for attempt in range(12):
            try:
                with urllib.request.urlopen(public_feed, timeout=20) as r:
                    body = r.read().decode("utf-8", "replace")
                    print(f"public status: {r.status} bytes: {len(body)} (attempt {attempt + 1})", flush=True)
                    break
            except Exception as e:  # DNS/tunnel warm-up is normal for the first seconds
                last_err = e
                print(f"attempt {attempt + 1} failed ({e}); retrying…", flush=True)
                time.sleep(5)
        assert body and "<rss" in body, f"public feed should contain RSS (last error: {last_err})"
        print("TUNNEL TEST PASSED", flush=True)
    finally:
        tun.stop()
        server.stop()


if __name__ == "__main__":
    main()
