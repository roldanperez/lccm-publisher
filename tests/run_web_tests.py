"""Web app integration test: real HTTP API, jobs, waveform, export, feed, streaming.

Run:  python tests/run_web_tests.py
"""
import json
import subprocess
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dcc_app import config  # noqa: E402
from dcc_app.db import Database  # noqa: E402
from dcc_app.webapp import WebApp, make_server  # noqa: E402

BASE = "http://127.0.0.1:18767"


def call(method, path, body=None, headers=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            payload = r.read()
            return r.status, (payload if raw else json.loads(payload.decode("utf-8")))
    except urllib.error.HTTPError as e:
        payload = e.read()
        return e.code, (payload if raw else json.loads(payload.decode("utf-8") or "{}"))


def poll_job(job_id, timeout_s=180):
    start = time.time()
    while time.time() - start < timeout_s:
        status, job = call("GET", f"/api/jobs/{job_id}")
        assert status == 200, (status, job)
        if job["status"] == "done":
            return job["result"]
        if job["status"] == "failed":
            raise AssertionError(f"job failed: {job['error']}")
        time.sleep(0.3)
    raise AssertionError("job timed out")


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"  ok: {msg}")


def main():
    config.ensure_dirs()
    settings = config.load_settings()
    orig_title = settings.get("podcast_title")
    orig_port = settings.get("server_port")
    settings["server_port"] = 18765  # podcast feed test port (not persisted globally except settings endpoint)
    db = Database()
    app = WebApp(db, settings)
    app.regenerate_feed()
    httpd = make_server(app, 18767)
    import threading
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    time.sleep(0.3)

    created_files = []
    ep_id = None
    ep2_id = None
    vid = None
    try:
        print("[1] static shell + PWA")
        status, body = call("GET", "/", raw=True)
        check(status == 200 and b"LCCM Publisher" in body, "GET / serves the app shell")
        status, manifest = call("GET", "/manifest.webmanifest", raw=True)
        check(status == 200 and b"LCCM Publisher" in manifest, "manifest served")
        status, sw = call("GET", "/sw.js", raw=True)
        check(status == 200 and b"service" in sw.lower(), "service worker served")
        status, _ = call("GET", "/icons/icon-512.png", raw=True)
        check(status == 200, "512 icon served")

        print("[2] status/tools")
        status, st = call("GET", "/api/status")
        check(status == 200 and st["tools"]["ffmpeg"], "ffmpeg detected (bundled or PATH)")
        check(st["tools"]["yt_dlp"], "yt-dlp detected")

        print("[3] synthetic downloaded video + waveform job")
        src = config.DOWNLOADS_DIR / "webtest_source.mp4"
        created_files.append(src)
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=15:duration=12",
             "-f", "lavfi", "-i", "sine=frequency=330:duration=12",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
             "-c:a", "aac", "-shortest", str(src)],
            check=True, capture_output=True)
        vid = db.upsert_video({"url": "https://www.facebook.com/LifeInChristSanPablo/videos/888888/",
                               "title": "Web Test Preaching", "duration_seconds": 12})
        db.set_downloaded(vid, str(src), src.stat().st_size)
        status, lst = call("GET", "/api/videos?downloaded=1")
        check(any(v["id"] == vid for v in lst), "downloaded library lists the video")

        status, wf = call("GET", f"/api/videos/{vid}/waveform")
        check(status == 200 and wf["peaks"] is None, "waveform not cached yet")
        status, job = call("POST", f"/api/videos/{vid}/waveform", {})
        check(status == 202, "waveform job accepted")
        result = poll_job(job["job_id"])
        check(len(result["peaks"]) > 20, f"waveform peaks computed ({len(result['peaks'])})")
        status, wf2 = call("GET", f"/api/videos/{vid}/waveform")
        check(wf2["peaks"] and len(wf2["peaks"]) == len(result["peaks"]), "waveform now cached")

        print("[3b] video thumbnail")
        status, thumb = call("GET", f"/api/videos/{vid}/thumbnail", raw=True)
        check(status == 200 and thumb[:2] == b"\xff\xd8", "thumbnail generated (JPEG)")

        print("[4] video streaming with Range")
        status, chunk = call("GET", f"/api/videos/{vid}/stream", headers={"Range": "bytes=0-99"}, raw=True)
        check(status == 206 and len(chunk) == 100, "stream Range -> 206 with 100 bytes")

        print("[5] export job (video + podcast)")
        status, job = call("POST", "/api/exports", {
            "video_id": vid, "title": "Web Test Episode", "description": "Web test desc",
            "tags": "test, preaching", "episode_number": 7, "explicit": False,
            "in_point": 2.0, "out_point": 7.0, "accurate": True, "loudnorm": True,
            "bitrate": "128k", "want_video": True, "want_audio": True})
        check(status == 202, "export job accepted")
        summary = poll_job(job["job_id"])
        mp4 = Path(summary["video_path"]); mp3 = Path(summary["mp3_path"])
        created_files += [mp4, mp3, mp4.with_suffix(".txt")]
        check(mp4.exists() and mp4.stat().st_size > 10000, "trimmed mp4 exists")
        check(mp3.exists() and mp3.stat().st_size > 5000, "podcast mp3 exists")
        ep_id = summary["episode"]["id"]
        status, eps = call("GET", "/api/episodes")
        check(any(e["id"] == ep_id for e in eps), "episode listed via API")
        feed = (config.PODCAST_DIR / config.FEED_FILENAME).read_text(encoding="utf-8")
        check(quote(mp3.name) in feed, "feed references the mp3")

        print("[5b] podcast VIDEO export (media_type=video, no separate audio)")
        status, job = call("POST", "/api/exports", {
            "video_id": vid, "title": "Web Test Video Episode", "description": "Web test video desc",
            "tags": "test, preaching", "episode_number": 8, "explicit": False,
            "in_point": 2.0, "out_point": 7.0, "accurate": True,
            "want_video": False, "want_audio": True, "media_type": "video", "transcribe": False})
        check(status == 202, "video export job accepted")
        summary2 = poll_job(job["job_id"])
        vmp4 = Path(summary2["media_path"])
        created_files.append(vmp4)
        ep2_id = summary2["episode"]["id"]
        check(vmp4.exists() and vmp4.suffix == ".mp4" and vmp4.stat().st_size > 10000, "trimmed podcast mp4 exists")
        check(summary2["episode"].get("media_type") == "video" and summary2["episode"].get("video_filename") == vmp4.name,
              "episode recorded as video media")
        feed2 = (config.PODCAST_DIR / config.FEED_FILENAME).read_text(encoding="utf-8")
        check(quote(vmp4.name) in feed2 and "video/mp4" in feed2, "feed references the video enclosure")

        print("[6] podcast server start/stop via API")
        status, pst = call("POST", "/api/podcast/server/start", {})
        check(pst["server_running"] is True, "podcast server started")
        with urllib.request.urlopen(pst["local_feed_url"], timeout=10) as r:
            check(r.status == 200 and b"<rss" in r.read(), "local feed URL serves RSS")
        status, pst = call("POST", "/api/podcast/server/stop", {})
        check(pst["server_running"] is False, "podcast server stopped")

        print("[7] settings update")
        status, saved = call("POST", "/api/settings", {"podcast_title": "Web Test Show"})
        check(saved["podcast_title"] == "Web Test Show", "settings saved")
        call("POST", "/api/settings", {"podcast_title": orig_title})

        print("[7b] title suggestions from transcript text")
        sample = ("Welcome to Life in Christ San Pablo. Today our preaching is about Building Strong "
                  "Foundation. Jesus is the beginning and the end. In John 1:1 the Bible says in the "
                  "beginning was the Word. A strong foundation is built on faith in Jesus Christ. "
                  "Building strong foundation means putting Jesus first in our daily life. "
                  "When storms come, faith in Jesus Christ will hold us. "
                  "From Genesis 1:1, God created the heavens and the earth.")
        status, sug = call("POST", "/api/titles/suggest", {"text": sample})
        check(status == 200 and sug["titles"] and any("Foundation" in t for t in sug["titles"]),
              f"titles suggested: {sug.get('titles')}")
        check(any("John 1:1" in t for t in sug["titles"]), "scripture-aware title present")

        print("[7c] youtube endpoint validation")
        status, err = call("POST", "/api/videos/999999/youtube", {"publish": True})
        check(status == 404, "youtube upload for unknown video -> 404")

        print("[7d] next premiere slot endpoint")
        status, nx = call("GET", "/api/premieres/next")
        check(status == 200 and nx.get("next_premiere_at") and nx["next_premiere_at"].endswith("T19:00"),
              f"next premiere slot: {nx.get('next_premiere_at')}")

        print("[7e] youtube queue endpoint")
        status, q = call("GET", "/api/youtube/queue")
        check(status == 200 and isinstance(q.get("queue"), list), f"queue endpoint returns list ({len(q.get('queue') or [])} entries)")

        print("[7f] queue clear (failed/draft only)")
        _sid = db.reserve_premiere_slot("2027-06-01T19:00", vid, title="Queue Clear Test", status="failed")
        status, _r = call("DELETE", f"/api/youtube/queue/{_sid}")
        check(status == 200, "failed queue entry cleared")
        status, q2 = call("GET", "/api/youtube/queue")
        check(all(e["id"] != _sid for e in q2["queue"]), "cleared entry gone from queue")

        print("[8] error handling")
        status, err = call("POST", "/api/exports", {"video_id": 999999, "title": "x", "in_point": 0, "out_point": 5})
        check(status == 400, "export with unknown video -> 400")

        print("\nALL WEB TESTS PASSED")
    finally:
        httpd.shutdown()
        app.podcast_server.stop()
        if ep_id:
            db.delete_episode(ep_id)
        if ep2_id:
            db.delete_episode(ep2_id)
        for f in created_files:
            try:
                Path(f).unlink(missing_ok=True)
            except OSError:
                pass
        if vid:
            db.delete_video(vid)
        # restore settings that the test may have touched, then rebuild clean feed
        _, cur = call("GET", "/api/status") if False else (None, None)
        settings["podcast_title"] = orig_title
        settings["server_port"] = orig_port
        try:
            config.save_settings(settings)
        except OSError:
            pass
        app.regenerate_feed()


if __name__ == "__main__":
    main()
