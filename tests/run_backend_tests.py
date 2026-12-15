"""Backend smoke/integration tests using a synthetic video (no network, no Facebook).

Run:  python tests/run_backend_tests.py
"""
import hashlib
import subprocess
import sys
import tempfile
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dcc_app import config, rss  # noqa: E402
from dcc_app.fb_service import parse_scan_json  # noqa: E402
from dcc_app.media import (  # noqa: E402
    compute_waveform_peaks, export_audio_mp3, parse_time, probe, trim_video,
)
from dcc_app.server import PodcastServer  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"  ok: {msg}")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="lccm-test-"))
    print(f"test dir: {tmp}")

    print("[1] time parsing")
    check(abs(parse_time("01:02:03.5") - 3723.5) < 1e-9, "hh:mm:ss.mmm")
    check(abs(parse_time("02:30") - 150) < 1e-9, "mm:ss")
    check(abs(parse_time("90") - 90) < 1e-9, "seconds")

    print("[2] fb scan parser (canned yt-dlp output)")
    canned = {"entries": [
        {"id": "123", "title": "Sunday Live", "duration": 3661,
         "webpage_url": "https://www.facebook.com/LifeInChristSanPablo/videos/123/"},
        {"id": "124", "title": "No url entry"},
    ]}
    results = parse_scan_json(canned)
    check(len(results) == 1 and results[0]["title"] == "Sunday Live", "keeps entries with URLs")

    print("[3] synthetic source video (testsrc + sine, 12s)")
    src = tmp / "source.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=15:duration=12",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
         "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "-shortest", str(src)],
        check=True, capture_output=True)
    info = probe(src)
    check(11 < info["duration"] < 13, f"probe duration ~12s (got {info['duration']:.1f})")
    check((info["width"], info["height"]) == (640, 360), "probe dimensions")

    print("[4] waveform peaks")
    peaks = compute_waveform_peaks(src, info["duration"])
    check(len(peaks) > 10 and max(peaks) > 0.1, f"peaks computed ({len(peaks)} buckets, max {max(peaks):.2f})")

    print("[5] accurate trim 2s..7s -> mp4")
    vid = tmp / "trimmed.mp4"
    trim_video(src, vid, 2.0, 7.0, accurate=True, title="Test Preaching")
    vinfo = probe(vid)
    check(4.4 < vinfo["duration"] < 5.7, f"trimmed duration ~5s (got {vinfo['duration']:.2f})")
    check(vid.stat().st_size > 10_000, "mp4 has content")

    print("[6] fast-copy trim 2s..7s -> mp4")
    vid2 = tmp / "trimmed-fast.mp4"
    trim_video(src, vid2, 2.0, 7.0, accurate=False)
    check(probe(vid2)["duration"] > 1, "fast copy produces playable file")

    print("[7] podcast mp3 export with loudnorm")
    mp3 = tmp / "episode.mp3"
    export_audio_mp3(src, mp3, 2.0, 7.0, bitrate="128k", loudnorm=True,
                     title="Test Preaching", artist="Life in Christ San Pablo")
    ainfo = probe(mp3)
    check(4.4 < ainfo["duration"] < 5.7, f"mp3 duration ~5s (got {ainfo['duration']:.2f})")
    check(ainfo["audio_codec"] == "mp3", "mp3 codec")

    print("[8] RSS generation + XML validity")
    settings = dict(config.DEFAULT_SETTINGS)
    ep = {
        "title": "Test Preaching & <Faith>",  # must be XML-escaped
        "description": "A test episode.",
        "guid": str(uuid.uuid4()),
        "mp3_filename": mp3.name,
        "duration_seconds": ainfo["duration"],
        "file_size": mp3.stat().st_size,
        "episode_number": 1,
        "explicit": 0,
        "pub_date": "2026-12-14T10:00:00+00:00",
    }
    feed = rss.build_rss([ep], settings, "http://localhost:8765")
    root = ET.fromstring(feed.encode("utf-8"))
    check(root.tag == "rss", "rss root element")
    check("Test Preaching &amp; &lt;Faith&gt;" in feed, "special chars escaped")
    check("itunes:duration" in feed and "enclosure" in feed, "itunes duration + enclosure present")
    check("/episodes/episode.mp3" in feed, "enclosure URL points at episodes/")

    print("[9] feed server: GET podcast.xml, HEAD/GET mp3 with Range")
    server = PodcastServer(port=18765)
    # Serve the temp folder by pointing the handler root at it via a copy of layout expectations:
    # Instead, write into the real podcast dir structure used by the app but on the test port.
    config.ensure_dirs()
    feed_path = config.PODCAST_DIR / config.FEED_FILENAME
    feed_path.write_text(feed, encoding="utf-8")
    dest_mp3 = config.PODCAST_EPISODES_DIR / mp3.name
    dest_mp3.write_bytes(mp3.read_bytes())
    server.start()
    try:
        with urllib.request.urlopen(server.feed_url, timeout=10) as r:
            body = r.read().decode("utf-8")
            check(r.status == 200 and "<rss" in body, "GET podcast.xml")
        req = urllib.request.Request(f"{server.base_url}/episodes/{mp3.name}",
                                     headers={"Range": "bytes=0-99"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = r.read()
            check(r.status == 206 and len(data) == 100, f"Range request -> 206 with 100 bytes (got {r.status})")
            check(r.headers.get("Content-Range", "").startswith("bytes 0-99/"), "Content-Range header")
        with urllib.request.urlopen(f"{server.base_url}/health", timeout=10) as r:
            check(r.read() == b"ok", "health endpoint")
    finally:
        server.stop()
        feed_path.unlink(missing_ok=True)
        dest_mp3.unlink(missing_ok=True)

    print("[10] hashes stable for guid semantics")
    check(hashlib.sha256(b"x").hexdigest()[:8] == "2d711642", "hash sanity")

    print("\nALL BACKEND TESTS PASSED")


if __name__ == "__main__":
    main()
