"""LCCM Publisher web app: local HTTP server + JSON API + static front-end.

Runs entirely on 127.0.0.1 (default port 8766). Long operations (Facebook
scan/download, waveform analysis, FFmpeg export) run as background jobs the
front-end polls via GET /api/jobs/<id>. The podcast RSS feed keeps being
served by the existing PodcastServer on its own port (default 8765).
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import sys
import threading
import time
import urllib.request
import uuid
import webbrowser
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from . import config, export_service, fb_service, media, storage_service, titles as titles_module, youtube_service
from . import rss as rss_module
from . import transcription as transcription_module
from .db import Database
from .server import PodcastServer
from .tunnel import CloudflareTunnel, TunnelError

if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    STATIC_DIR = Path(sys._MEIPASS) / "web_static"
else:
    STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"


# --------------------------------------------------------------------- jobs
class JobManager:
    def __init__(self):
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()

    def start(self, fn) -> str:
        job_id = uuid.uuid4().hex
        job = {
            "id": job_id, "status": "running", "progress": 0, "message": "",
            "result": None, "error": "", "_cancel": threading.Event(),
            "started_at": time.time(), "finished_at": None,
        }
        with self._lock:
            # Prune finished jobs so a long session doesn't grow forever.
            finished = sorted(
                (j for j in self._jobs.values() if j["status"] != "running"),
                key=lambda j: j.get("finished_at") or 0)
            while len(self._jobs) > 200 and finished:
                self._jobs.pop(finished.pop(0)["id"], None)
            self._jobs[job_id] = job

        def runner():
            def progress(frac, msg):
                job["progress"] = int(max(0, min(100, frac * 100)))
                if msg:
                    job["message"] = str(msg)
            try:
                result = fn(progress, job["_cancel"].is_set)
                job["status"] = "done"
                job["progress"] = 100
                job["result"] = result
            except media.CancelledError:
                job["status"] = "failed"
                job["error"] = "Cancelled."
            except Exception as e:  # noqa: BLE001 - report to UI
                job["status"] = "failed"
                job["error"] = str(e)
            finally:
                job["finished_at"] = time.time()

        threading.Thread(target=runner, daemon=True).start()
        return job_id

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            return {k: v for k, v in job.items() if not k.startswith("_")}

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
        if job:
            job["_cancel"].set()
            return True
        return False

    def summary(self) -> dict:
        """Lightweight roll-up for the status-bar Jobs pill."""
        with self._lock:
            jobs = list(self._jobs.values())
        running = [j for j in jobs if j["status"] == "running"]
        now = time.time()
        failed_24h = [
            j for j in jobs
            if j["status"] == "failed"
            and now - (j.get("finished_at") or j.get("started_at") or now) < 86400
        ]
        return {
            "running": len(running),
            "messages": [str(j.get("message") or "") for j in running if j.get("message")][:3],
            "failed_24h": len(failed_24h),
            "total": len(jobs),
        }


# --------------------------------------------------------------------- app
class WebApp:
    def __init__(self, db: Database, settings: dict):
        self.db = db
        self.settings = settings
        self.jobs = JobManager()
        self.podcast_server = PodcastServer(port=int(settings.get("server_port") or 8765))
        self.tunnel = CloudflareTunnel()
        self.tunnel_url = ""
        self._lock = threading.Lock()
        # New process => no upload jobs are running; orphaned 'uploading'
        # slots from a previous run become retryable 'failed' entries.
        try:
            self.db.fail_orphaned_uploading_slots()
        except Exception:
            pass
        self._sweep_lock = threading.Lock()
        self._last_sweep_at = 0.0
        self.maybe_sweep(force=True)
        # Automatic fetch: background scan for new videos every
        # auto_fetch_hours (default 12) while the app is running.
        threading.Thread(target=self._auto_fetch_loop, daemon=True, name="auto-fetch").start()

    def _auto_fetch_loop(self):
        time.sleep(30)  # let startup settle before the first check
        while True:
            try:
                self._maybe_auto_fetch()
            except Exception:
                pass  # never let the scheduler thread die
            time.sleep(60)

    def _maybe_auto_fetch(self):
        if not self.settings.get("auto_fetch_enabled", True):
            return None
        try:
            hours = float(self.settings.get("auto_fetch_hours") or 12)
        except (TypeError, ValueError):
            hours = 12
        if hours <= 0:
            hours = 12
        last_raw = str(self.settings.get("last_auto_fetch_at") or "").strip()
        if last_raw:
            try:
                last = datetime.fromisoformat(last_raw.replace("Z", "+00:00"))
                if last.tzinfo is not None:
                    last = last.astimezone().replace(tzinfo=None)
                if datetime.now() - last < timedelta(hours=hours):
                    return None
            except ValueError:
                pass  # unparseable timestamp -> fetch now
        if self.jobs.summary()["running"] > 0:
            return None  # don't pile onto a busy app; retry next minute
        page_url = str(self.settings.get("page_url") or config.DEFAULT_PAGE_URL).strip()
        try:
            days = int(self.settings.get("scan_days") or 7)
        except (TypeError, ValueError):
            days = 7
        job_id = self.jobs.start(_scan_job(self, page_url, 30, days=days))
        self.settings["last_auto_fetch_at"] = datetime.now().isoformat(timespec="seconds")
        try:
            config.save_settings(self.settings)
        except Exception:
            pass
        print(f"Auto-fetch scan started (job {job_id})", flush=True)
        return job_id

    def auto_fetch_status(self) -> dict:
        try:
            hours = float(self.settings.get("auto_fetch_hours") or 12)
        except (TypeError, ValueError):
            hours = 12.0
        last_raw = str(self.settings.get("last_auto_fetch_at") or "")
        next_at = ""
        try:
            last = datetime.fromisoformat(last_raw.replace("Z", "+00:00"))
            if last.tzinfo is not None:
                last = last.astimezone().replace(tzinfo=None)
            next_at = (last + timedelta(hours=hours)).isoformat(timespec="seconds")
        except (TypeError, ValueError):
            pass
        return {
            "enabled": bool(self.settings.get("auto_fetch_enabled", True)),
            "interval_hours": hours,
            "last_at": last_raw,
            "next_at": next_at,
        }

    def maybe_sweep(self, force: bool = False):
        """Run storage sweep (schedule published-episode purges, delete due
        files) at most once a minute unless forced. Returns sweep result."""
        with self._sweep_lock:
            now = time.time()
            if not force and now - self._last_sweep_at < 60:
                return None
            self._last_sweep_at = now
            try:
                return storage_service.sweep(self.db, self.regenerate_feed)
            except Exception:
                return None

    # -- feed ---------------------------------------------------------------
    def regenerate_feed(self) -> int:
        config.ensure_dirs()
        episodes = [e for e in self.db.list_episodes()
                    if (config.PODCAST_EPISODES_DIR / (e.get("video_filename") or e.get("mp3_filename") or "")).exists()]
        rss_module.write_feed(episodes, self.settings, rss_module.effective_base_url(self.settings))
        return len(episodes)

    def podcast_status(self) -> dict:
        public = self.tunnel_url or (self.settings.get("public_base_url") or "")
        return {
            "server_running": self.podcast_server.is_running,
            "local_feed_url": self.podcast_server.feed_url,
            "tunnel_running": self.tunnel.is_running,
            "public_feed_url": f"{public.rstrip('/')}/{config.FEED_FILENAME}" if public else "",
            "feed_url_in_use": rss_module.effective_base_url(self.settings) + f"/{config.FEED_FILENAME}",
        }

    def start_podcast_server(self):
        self.podcast_server.port = int(self.settings.get("server_port") or 8765)
        self.podcast_server.start()
        self.regenerate_feed()

    def stop_podcast_server(self):
        if self.tunnel.is_running:
            self.tunnel.stop()
            self._clear_tunnel()
        self.podcast_server.stop()

    def _clear_tunnel(self):
        self.tunnel_url = ""
        self.settings["public_base_url"] = ""
        try:
            config.save_settings(self.settings)
        except OSError:
            pass
        self.regenerate_feed()

    def start_tunnel(self):
        if not self.podcast_server.is_running:
            self.start_podcast_server()

        def on_url(url):
            with self._lock:
                self.tunnel_url = url.rstrip("/")
                self.settings["public_base_url"] = self.tunnel_url
                try:
                    config.save_settings(self.settings)
                except OSError:
                    pass
            self.regenerate_feed()

        def on_exit(_msg):
            if self.tunnel_url:
                with self._lock:
                    self.tunnel_url = ""
                self._clear_tunnel()

        self.tunnel.start(self.podcast_server.base_url, on_url=on_url, on_exit=on_exit)


# --------------------------------------------------------------------- jobs impl
_VIDEO_LINK_RE = re.compile(r"(?:/videos/(?:[^/?#]+/)?\d+|/reel/\d+|fb\.watch/[\w-]+)")


def _filter_video_links(links: list[str], limit: int) -> list[str]:
    out = []
    for u in links or []:
        if u and _VIDEO_LINK_RE.search(u) and u not in out:
            out.append(u)
        if len(out) >= limit:
            break
    return out


def _probe_links(limit: int) -> list[str]:
    """Video links previously extracted by lifestream_browser.py, if present."""
    candidates = [
        config.DATA_DIR / "lifestream_probe.json",
    ]
    seen_paths = set()
    for cand in candidates:
        if str(cand) in seen_paths:
            continue
        seen_paths.add(str(cand))
        try:
            if cand.exists():
                data = json.loads(cand.read_text(encoding="utf-8"))
                links = ((data.get("facebook") or {}).get("videoLinks") or [])
                filtered = _filter_video_links(links, limit)
                if filtered:
                    return filtered
        except Exception:
            continue
    return []


@contextmanager
def _profile_lock(profile_dir: Path):
    """Same O_EXCL lock-file protocol as the AI video scheduler (mbs.py)."""
    lock_file = profile_dir.parent / (profile_dir.name + ".lock")
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time()}".encode("utf-8"))
            os.close(fd)
            break
        except FileExistsError:
            try:
                raw = lock_file.read_text(encoding="utf-8").strip().split()
                owner = int(raw[0]) if raw else 0
                stale = time.time() - lock_file.stat().st_mtime > 6 * 3600
                alive = True
                if owner:
                    try:
                        os.kill(owner, 0)
                    except PermissionError:
                        alive = True
                    except (ProcessLookupError, ValueError, OSError):
                        alive = False
                if stale or not alive:
                    lock_file.unlink(missing_ok=True)
                else:
                    raise TimeoutError(f"LifeStream profile is busy (PID {owner}) — try Scan again shortly.")
            except (OSError, ValueError):
                pass
            time.sleep(0.25)
    try:
        yield
    finally:
        try:
            lock_file.unlink(missing_ok=True)
        except OSError:
            pass


def _playwright_links(app: WebApp, page_url: str, limit: int, progress, should_cancel) -> list[str] | None:
    """Discover video links on the page via the signed-in LifeStream profile
    (headless Chromium). Returns None when Playwright/profile unavailable
    (e.g. packaged exe without browsers) so callers can fall back."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None
    profile = Path(app.settings.get("scheduler_mbs_profile") or config.DEFAULT_SETTINGS["scheduler_mbs_profile"])
    if not profile.exists():
        return None
    url = page_url.rstrip("/")
    if not url.endswith("/videos"):
        url = url + "/videos/"
    links: list[str] = []
    try:
        with _profile_lock(profile):
            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(
                    str(profile), headless=True,
                    viewport={"width": 1320, "height": 900}, locale="en-PH",
                    user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
                    args=["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"])
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=120000)
                    page.wait_for_timeout(7000)
                    for round_no in range(4):
                        if should_cancel():
                            raise media.CancelledError("Scan cancelled.")
                        found = page.evaluate("""() => [...document.querySelectorAll('a[href*="/videos/"], a[href*="fb.watch"], a[href*="/reel/"]')]
                          .map(a => a.href).filter(h => h.includes('facebook.com') || h.includes('fb.watch'))""")
                        for u in _filter_video_links(found or [], limit):
                            if u not in links:
                                links.append(u)
                        progress(0.05 + 0.1 * (round_no + 1) / 4, f"Found {len(links)} video link(s) in browser…")
                        if len(links) >= limit:
                            break
                        try:
                            page.mouse.wheel(0, 2200)
                        except Exception:
                            pass
                        page.wait_for_timeout(2500)
                finally:
                    ctx.close()
    except media.CancelledError:
        raise
    except Exception:
        return None
    return links or None


def _parse_upload_date(value) -> date | None:
    """Parse yt-dlp/Facebook upload dates (YYYYMMDD, ISO, or epoch)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # milliseconds
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts).date()
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if re.fullmatch(r"\d{8}", s):
        try:
            return datetime.strptime(s, "%Y%m%d").date()
        except ValueError:
            return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _scan_job(app: WebApp, page_url: str, limit: int, days: int = 7):
    def run(progress, should_cancel):
        try:
            days_int = int(days)
        except (TypeError, ValueError):
            days_int = 7
        cutoff = (datetime.now().date() - timedelta(days=max(0, days_int - 1))) if days_int > 0 else None

        def _keep(info: dict) -> bool:
            if cutoff is None:
                return True
            d = _parse_upload_date((info or {}).get("upload_date"))
            return d is None or d >= cutoff

        progress(0.05, f"Discovering videos from the last {days_int} day(s)…")
        links = _playwright_links(app, page_url, limit, progress, should_cancel)
        source = "LifeStream browser profile"
        if not links:
            links = _probe_links(limit)
            source = "saved browser results"
        if links:
            settings = dict(app.settings)
            ids, skipped, skipped_old = [], 0, 0
            consecutive_old = 0
            for i, link in enumerate(links):
                if should_cancel():
                    raise media.CancelledError("Scan cancelled.")
                progress(0.15 + 0.8 * (i / max(1, len(links))), f"Reading video {i + 1}/{len(links)}…")
                try:
                    info = fb_service.fetch_video_info(link, settings)
                except Exception:
                    skipped += 1
                    continue
                if not _keep(info):
                    skipped_old += 1
                    consecutive_old += 1
                    if consecutive_old >= 3:
                        progress(0.9, f"Reached videos older than {days_int} day(s) — stopping scan here.")
                        break
                    continue
                consecutive_old = 0
                ids.append(app.db.upsert_video(info))
            progress(1.0, f"Found {len(ids)} video(s) from the last {days_int} day(s) via {source}.")
            return {"count": len(ids), "ids": ids, "source": source, "skipped": skipped,
                    "skipped_old": skipped_old, "days": days_int,
                    "cutoff": cutoff.isoformat() if cutoff else None}
        progress(0.2, "Scanning Facebook page via yt-dlp…")
        results = fb_service.scan_page(page_url, dict(app.settings), limit=limit)
        ids, skipped_old = [], 0
        for r in results:
            if not _keep(r):
                skipped_old += 1
                continue
            ids.append(app.db.upsert_video(r))
        progress(1.0, f"Found {len(ids)} video(s) from the last {days_int} day(s).")
        return {"count": len(ids), "ids": ids, "source": "yt-dlp", "skipped_old": skipped_old,
                "days": days_int, "cutoff": cutoff.isoformat() if cutoff else None}
    return run


def _info_job(app: WebApp, url: str):
    def run(progress, _cancel):
        progress(0.4, "Reading video info…")
        info = fb_service.fetch_video_info(url, dict(app.settings))
        vid = app.db.upsert_video(info)
        progress(1.0, "Video info ready.")
        return app.db.get_video(vid)
    return run


def _download_job(app: WebApp, video_ids: list[int]):
    def run(progress, should_cancel):
        settings = dict(app.settings)
        items = []
        for vid in video_ids:
            v = app.db.get_video(int(vid))
            if v:
                items.append((int(vid), v))
        if not items:
            raise ValueError("None of the selected videos exist.")
        total = len(items)
        done_paths = []
        for idx, (vid, v) in enumerate(items):
            if should_cancel():
                raise media.CancelledError("Download cancelled.")
            base = idx / total
            span = 1.0 / total

            def cb(frac, msg, _b=base, _s=span):
                progress(min(0.999, _b + frac * _s), msg)

            info = {"url": v["url"], "title": v["title"], "fb_id": v["fb_id"]}
            path, info2 = fb_service.download_video(
                v["url"], config.DOWNLOADS_DIR, settings, info=info,
                progress_cb=cb, should_cancel=should_cancel)
            size = path.stat().st_size if path.exists() else 0
            # Backfill duration via ffprobe when yt-dlp didn't report it.
            if not v.get("duration_seconds") and info2.get("duration_seconds"):
                merged = dict(v)
                merged["duration_seconds"] = info2["duration_seconds"]
                app.db.upsert_video(merged)
            elif not v.get("duration_seconds"):
                try:
                    merged = dict(v)
                    merged["duration_seconds"] = media.probe(path)["duration"]
                    app.db.upsert_video(merged)
                except Exception:
                    pass
            app.db.set_downloaded(vid, str(path), size)
            done_paths.append(str(path))
        progress(1.0, f"Downloaded {len(done_paths)} video(s).")
        return {"count": len(done_paths), "paths": done_paths}
    return run


def _waveform_job(app: WebApp, video_id: int):
    def run(progress, should_cancel):
        v = app.db.get_video(video_id)
        if not v or not v.get("local_path"):
            raise ValueError("Video not found or not downloaded.")
        path = v["local_path"]
        cached = media.load_cached_peaks(path)
        if cached:
            progress(1.0, "Waveform loaded from cache.")
            return {"peaks": cached, "duration": float(v.get("duration_seconds") or 0), "cached": True}
        info = media.probe(path)
        duration = info["duration"] or float(v.get("duration_seconds") or 0)
        peaks = media.compute_waveform_peaks(path, duration, progress_cb=progress,
                                             should_cancel=should_cancel)
        media.save_peaks_cache(path, peaks)
        progress(1.0, "Waveform ready.")
        return {"peaks": peaks, "duration": duration, "cached": False}
    return run


def _trim_job(app: WebApp, params: dict):
    def run(progress, should_cancel):
        result = export_service.do_trim(params, progress_cb=progress,
                                        should_cancel=should_cancel)
        progress(1.0, "Trim complete.")
        return result
    return run


def _export_job(app: WebApp, params: dict):
    def run(progress, should_cancel):
        summary = export_service.do_export(app.db, params, progress_cb=progress,
                                           should_cancel=should_cancel)
        count = app.regenerate_feed()
        summary["feed_episodes"] = count
        return summary
    return run


def _llm_settings(app: WebApp) -> dict:
    return {k: app.settings.get(k, "") for k in ("llm_enabled", "llm_api_key", "llm_model", "llm_base_url",
                                                  "claude_enabled", "claude_chat_url", "duckduckgo_enabled")}


_YOUTUBE_JOB_LOCK = threading.Lock()


def _youtube_job(app: WebApp, params: dict):
    def run(progress, should_cancel):
        # Serialize: parallel uploads share one Playwright profile and clash.
        with _YOUTUBE_JOB_LOCK:
            return _youtube_job_locked(app, params, progress, should_cancel)
    return run


def _youtube_job_locked(app: WebApp, params: dict, progress, should_cancel):
        slot_id = params.get("slot_id")
        try:
            result = youtube_service.upload_video(
                params["video_path"], params["title"], description=params.get("description", ""),
                tags=params.get("tags", ""), premiere_at=params.get("premiere_at"),
                public_now=bool(params.get("public_now")), headless=True,
                publish=bool(params.get("publish", True)),
                progress_cb=progress, should_cancel=should_cancel,
                shot_dir=config.DATA_DIR / "youtube_shots")
        except Exception:
            if slot_id:
                # Keep the row visible in the YouTube queue as failed (slot time freed).
                app.db.update_premiere_slot(int(slot_id), status="failed")
            raise
        if slot_id:
            if result.get("stopped_at_visibility"):
                app.db.update_premiere_slot(int(slot_id), status="draft")
                result["slot_released"] = True
            elif result.get("video_id"):
                app.db.update_premiere_slot(int(slot_id), status="scheduled",
                                            youtube_video_id=str(result["video_id"]))
                result["premiere_slot_id"] = int(slot_id)
        return result


def _spotify_publish_job(app: WebApp, episode_id: int):
    def run(progress, should_cancel):
        from . import spotify_service
        ep = next((e for e in app.db.list_episodes() if e["id"] == episode_id), None)
        if not ep:
            raise ValueError("Episode not found.")
        media_file = config.PODCAST_EPISODES_DIR / (ep.get("video_filename") or ep.get("mp3_filename") or "")
        if not media_file.exists():
            raise ValueError(f"Episode media file missing: {media_file.name}")
        app.db.update_episode_spotify(episode_id, status="publishing")
        try:
            result = spotify_service.upload_episode(
                media_file, ep["title"], ep.get("description") or ep["title"],
                headless=True, publish=True, progress_cb=progress,
                should_cancel=should_cancel, shot_dir=config.DATA_DIR / "spotify_shots")
        except Exception:
            app.db.update_episode_spotify(episode_id, status="failed")
            raise
        if result.get("published"):
            app.db.update_episode_spotify(
                episode_id, status="published", url=result.get("spotify_url") or "",
                published_at=datetime.now().isoformat(timespec="seconds"))
            # Schedule the local-file purge (published + 3 days) right away.
            app.maybe_sweep(force=True)
        result["episode_id"] = episode_id
        return result
    return run


def _transcribe_episode_job(app: WebApp, episode_id: int):
    def run(progress, should_cancel):
        ep = next((e for e in app.db.list_episodes() if e["id"] == episode_id), None)
        if not ep:
            raise ValueError("Episode not found.")
        mp3 = config.PODCAST_EPISODES_DIR / (ep.get("video_filename") or ep.get("mp3_filename") or "")
        if not mp3.exists():
            raise ValueError(f"Episode media file missing: {mp3.name}")
        result = transcription_module.transcribe_file(
            mp3, model_size=str(app.settings.get("whisper_model") or "small"),
            progress_cb=progress, should_cancel=should_cancel)
        files = transcription_module.write_transcript_files(result, mp3.with_suffix(""))
        suggested = titles_module.suggest_titles(
            result.get("text", ""), _llm_settings(app),
            progress_cb=(lambda f, m: progress(0.98, m)), should_cancel=should_cancel)
        return {"episode_id": episode_id, "episode_title": ep["title"],
                "transcript_txt": files["txt"], "transcript_srt": files["srt"],
                "language": result.get("language", ""),
                "titles": suggested.get("titles", []), "title_source": suggested.get("source", ""),
                "ai_title": suggested.get("ai_title", ""), "ai_description": suggested.get("ai_description", ""),
                "claude_title": suggested.get("ai_title", ""), "claude_description": suggested.get("ai_description", "")}
    return run


def _transcribe_segment_job(app: WebApp, video_id: int, in_point: float, out_point: float):
    def run(progress, should_cancel):
        v = app.db.get_video(video_id)
        if not v or not v.get("local_path") or not Path(v["local_path"]).exists():
            raise ValueError("Video not found or not downloaded.")
        config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = config.CACHE_DIR / f"txseg_{video_id}_{int(in_point)}_{int(out_point)}.mp3"

        def acb(frac, msg):
            progress(frac * 0.15, msg)

        media.export_audio_mp3(v["local_path"], tmp, in_point, out_point,
                               bitrate="128k", loudnorm=False,
                               progress_cb=acb, should_cancel=should_cancel)

        def xcb(frac, msg):
            progress(0.15 + frac * 0.85, msg)

        try:
            result = transcription_module.transcribe_file(
                tmp, model_size=str(app.settings.get("whisper_model") or "small"),
                progress_cb=xcb, should_cancel=should_cancel)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        title_safe = config.sanitize_filename(v.get("title") or "episode")
        base = config.VIDEO_EXPORT_DIR / title_safe
        files = transcription_module.write_transcript_files(result, base)
        suggested = titles_module.suggest_titles(
            result.get("text", ""), _llm_settings(app),
            progress_cb=(lambda f, m: progress(0.98, m)), should_cancel=should_cancel)
        return {"video_id": video_id, "transcript_txt": files["txt"], "transcript_srt": files["srt"],
                "language": result.get("language", ""),
                "titles": suggested.get("titles", []), "title_source": suggested.get("source", ""),
                "ai_title": suggested.get("ai_title", ""), "ai_description": suggested.get("ai_description", ""),
                "claude_title": suggested.get("ai_title", ""), "claude_description": suggested.get("ai_description", "")}
    return run


# --------------------------------------------------------------------- HTTP
class _Handler(BaseHTTPRequestHandler):
    server_version = "LCCMPublisher/1.0"

    @property
    def app(self) -> WebApp:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):
        pass

    # -- helpers ------------------------------------------------------------
    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, msg, status=400):
        self._json({"error": str(msg)}, status=status)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def _serve_static(self, rel: str):
        target = (STATIC_DIR / rel).resolve()
        try:
            target.relative_to(STATIC_DIR.resolve())
        except ValueError:
            self._error("Not found", 404)
            return
        if not target.is_file():
            self._error("Not found", 404)
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.suffix == ".webmanifest":
            ctype = "application/manifest+json"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _serve_video(self, path_str: str):
        path = Path(path_str)
        if not path.is_file():
            self._error("Video file missing", 404)
            return
        size = path.stat().st_size
        range_header = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)", range_header) if range_header else None
        ctype = mimetypes.guess_type(str(path))[0] or "video/mp4"
        if m:
            start = int(m.group(1)) if m.group(1) else 0
            end = int(m.group(2)) if m.group(2) else size - 1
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
            with path.open("rb") as fh:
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
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(1024 * 64)
                if not chunk:
                    break
                self.wfile.write(chunk)

    # -- routing --------------------------------------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)
        app = self.app
        try:
            if path in ("/", "/index.html"):
                self._serve_static("index.html")
            elif path.startswith("/api/"):
                self._api_get(path, qs)
            elif path.startswith("/icons/") or path in ("/style.css", "/app.js", "/sw.js", "/manifest.webmanifest", "/favicon.ico"):
                self._serve_static(path.lstrip("/"))
            else:
                self._serve_static(path.lstrip("/"))
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            try:
                self._error(e, 500)
            except Exception:
                pass

    def _api_get(self, path, qs):
        app = self.app
        if path == "/api/status":
            app.maybe_sweep()
            self._json({
                "app": config.APP_NAME, "version": "2.0.0",
                "tools": config.tool_status(),
                "settings": app.settings,
                "podcast": app.podcast_status(),
                "jobs": app.jobs.summary(),
                "auto_fetch": app.auto_fetch_status(),
            })
            return
        if path == "/api/storage":
            app.maybe_sweep()
            self._json(storage_service.storage_summary(app.db))
            return
        if path == "/api/settings":
            self._json(app.settings)
            return
        if path == "/api/videos":
            downloaded = (qs.get("downloaded") or ["all"])[0]
            videos = app.db.list_videos(downloaded_only=(downloaded == "1"))
            self._json(videos)
            return
        m = re.match(r"^/api/videos/(\d+)$", path)
        if m:
            v = app.db.get_video(int(m.group(1)))
            self._json(v) if v else self._error("Video not found", 404)
            return
        m = re.match(r"^/api/videos/(\d+)/stream$", path)
        if m:
            v = app.db.get_video(int(m.group(1)))
            if not v or not v.get("local_path"):
                self._error("Video not found", 404)
                return
            self._serve_video(v["local_path"])
            return
        m = re.match(r"^/api/videos/(\d+)/waveform$", path)
        if m:
            v = app.db.get_video(int(m.group(1)))
            if not v:
                self._error("Video not found", 404)
                return
            peaks = media.load_cached_peaks(v["local_path"]) if v.get("local_path") else None
            dur = float(v.get("duration_seconds") or 0)
            if not dur and v.get("local_path") and Path(v["local_path"]).exists():
                try:
                    dur = media.probe(v["local_path"])["duration"]
                except Exception:
                    dur = 0.0
            self._json({"peaks": peaks, "duration": dur})
            return
        m = re.match(r"^/api/videos/(\d+)/thumbnail$", path)
        if m:
            v = app.db.get_video(int(m.group(1)))
            if not v or not v.get("local_path") or not Path(v["local_path"]).exists():
                self._error("Video not found", 404); return
            thumb = config.THUMBNAILS_DIR / f"video_{v['id']}.jpg"
            if not thumb.exists():
                at = 5.0
                try:
                    dur = media.probe(v["local_path"])["duration"]
                    if dur:
                        at = min(5.0, max(0.5, dur / 10))
                except Exception:
                    pass
                media.make_thumbnail(v["local_path"], thumb, at_seconds=at)
            if not thumb.exists():
                self._error("Thumbnail unavailable", 404); return
            data = thumb.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/episodes":
            app.maybe_sweep()
            self._json(app.db.list_episodes())
            return
        if path == "/api/premieres/next":
            slots = app.db.list_premiere_slots()
            nxt = youtube_service.next_available_7pm(youtube_service.active_taken_slots(app.db))
            self._json({"next_premiere_at": nxt.isoformat(timespec="minutes"), "slots": slots})
            return
        if path == "/api/youtube/queue":
            app.db.mark_stale_uploading_failed()
            queue = []
            for s in app.db.list_premiere_slots():
                row = dict(s)
                row["title"] = s.get("video_title") or s.get("title") or ""
                row["status"] = s.get("status") or "uploading"
                yid = s.get("youtube_video_id") or ""
                row["youtube_url"] = f"https://www.youtube.com/watch?v={yid}" if yid else ""
                queue.append(row)
            self._json({"queue": queue})
            return
        m = re.match(r"^/api/jobs/([0-9a-f]+)$", path)
        if m:
            job = app.jobs.get(m.group(1))
            self._json(job) if job else self._error("Job not found", 404)
            return
        self._error("Not found", 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        app = self.app
        try:
            if path == "/api/settings":
                self._post_settings()
            elif path == "/api/scan":
                body = self._body()
                page_url = (body.get("page_url") or app.settings.get("page_url") or config.DEFAULT_PAGE_URL).strip()
                app.settings["page_url"] = page_url
                config.save_settings(app.settings)
                try:
                    _days = int(body.get("days") or app.settings.get("scan_days") or 7)
                except (TypeError, ValueError):
                    _days = 7
                job_id = app.jobs.start(_scan_job(app, page_url, int(body.get("limit") or 30), days=_days))
                self._json({"job_id": job_id}, status=202)
            elif path == "/api/videos/info":
                body = self._body()
                url = (body.get("url") or "").strip()
                if not url:
                    self._error("url is required")
                    return
                job_id = app.jobs.start(_info_job(app, url))
                self._json({"job_id": job_id}, status=202)
            elif path == "/api/videos/clear-discovered":
                self._body()
                cleared = app.db.delete_discovered_videos()
                self._json({"cleared": cleared})
            elif path == "/api/downloads":
                body = self._body()
                ids = body.get("video_ids") or []
                if not ids:
                    self._error("video_ids is required")
                    return
                job_id = app.jobs.start(_download_job(app, [int(x) for x in ids]))
                self._json({"job_id": job_id}, status=202)
            elif re.match(r"^/api/videos/(\d+)/waveform$", path):
                vid = int(re.match(r"^/api/videos/(\d+)/waveform$", path).group(1))  # type: ignore
                job_id = app.jobs.start(_waveform_job(app, vid))
                self._json({"job_id": job_id}, status=202)
            elif path == "/api/exports":
                self._post_export()
            elif re.match(r"^/api/videos/(\d+)/youtube$", path):
                vid = int(re.match(r"^/api/videos/(\d+)/youtube$", path).group(1))  # type: ignore
                v = app.db.get_video(vid)
                if not v or not v.get("local_path") or not Path(v["local_path"]).exists():
                    self._error("Video not found or not downloaded", 404); return
                body = self._body()
                public_now = bool(body.get("public_now"))
                premiere_raw = body.get("premiere")
                slot_id = None
                if premiere_raw:
                    try:
                        premiere_at = datetime.strptime(str(premiere_raw), "%Y-%m-%d %H:%M")
                    except ValueError:
                        self._error('premiere must be "YYYY-MM-DD HH:MM"'); return
                elif public_now:
                    premiere_at = None
                elif bool(body.get("publish", True)):
                    # One premiere per 7 PM day: reserve the next free slot.
                    slot_id, premiere_at = youtube_service.allocate_premiere_slot(
                        app.db, video_id=vid, title=str(body.get("title") or v.get("title") or ""),
                        local_path=str(v.get("local_path") or ""))
                else:
                    premiere_at = youtube_service.next_available_7pm(youtube_service.active_taken_slots(app.db))
                title = str(body.get("title") or v.get("title") or "Untitled")
                desc = str(body.get("description") or (
                    f"{title}\n\nMessage from Life in Christ San Pablo.\n\n"
                    f"Watch the original live replay on Facebook: {v.get('url', '')} "
                    f"#LifeInChristSanPablo #Preaching"))
                params = {
                    "video_path": v["local_path"], "title": title, "description": desc,
                    "tags": str(body.get("tags") or "Life in Christ San Pablo, preaching, worship, LCCM"),
                    "premiere_at": premiere_at, "public_now": public_now,
                    "publish": bool(body.get("publish", True)),
                    "slot_id": slot_id,
                }
                job_id = app.jobs.start(_youtube_job(app, params))
                self._json({"job_id": job_id, "premiere_at": premiere_at.isoformat(timespec="minutes") if premiere_at else None,
                            "premiere_slot_id": params.get("slot_id")}, status=202)
            elif re.match(r"^/api/episodes/(\d+)/metadata$", path):
                body = self._body()
                ep_id = int(re.match(r"^/api/episodes/(\d+)/metadata$", path).group(1))  # type: ignore
                title = str(body.get("title") or "").strip()
                if not title:
                    self._error("title is required"); return
                _ep_now = next((e for e in app.db.list_episodes() if e["id"] == ep_id), None)
                if _ep_now and (_ep_now.get("spotify_status") or "") == "publishing":
                    self._error("Episode is currently publishing to Spotify — wait for it to finish before editing the title.", 409); return
                app.db.update_episode_metadata(
                    ep_id, title=title,
                    description=str(body["description"]) if body.get("description") is not None else None)
                try:
                    app.regenerate_feed()
                except Exception:
                    pass
                self._json({"ok": True, "episode_id": ep_id})
            elif path == "/api/storage/purge":
                self._body()
                result = app.maybe_sweep(force=True) or {"scheduled": 0, "purged": []}
                self._json({"ok": True, "result": result,
                            "storage": storage_service.storage_summary(app.db)})
            elif re.match(r"^/api/storage/pending/(\d+)/cancel$", path):
                self._body()
                pid = int(re.match(r"^/api/storage/pending/(\d+)/cancel$", path).group(1))  # type: ignore
                row = app.db.get_pending_deletion(pid)
                if not row:
                    self._error("Pending deletion not found", 404); return
                if row.get("kind") == "episode_media":
                    # Published episode: don't fight the rule — postpone 3 days.
                    due = datetime.now() + timedelta(days=storage_service.EPISODE_PURGE_AFTER_PUBLISH_DAYS)
                    app.db.reschedule_pending(pid, due.isoformat(timespec="seconds"))
                    action = "postponed"
                else:
                    app.db.delete_pending(pid)
                    action = "cancelled"
                self._json({"ok": True, "action": action,
                            "storage": storage_service.storage_summary(app.db)})
            elif re.match(r"^/api/episodes/(\d+)/spotify-publish$", path):
                self._body()
                ep_id = int(re.match(r"^/api/episodes/(\d+)/spotify-publish$", path).group(1))  # type: ignore
                _ep_now = next((e for e in app.db.list_episodes() if e["id"] == ep_id), None)
                if _ep_now and (_ep_now.get("spotify_status") or "") in ("publishing", "published"):
                    self._error(f"Episode is already {_ep_now.get('spotify_status')} on Spotify.", 409); return
                job_id = app.jobs.start(_spotify_publish_job(app, ep_id))
                self._json({"job_id": job_id}, status=202)
            elif re.match(r"^/api/episodes/(\d+)/transcribe$", path):
                self._body()
                ep_id = int(re.match(r"^/api/episodes/(\d+)/transcribe$", path).group(1))  # type: ignore
                job_id = app.jobs.start(_transcribe_episode_job(app, ep_id))
                self._json({"job_id": job_id}, status=202)
            elif re.match(r"^/api/videos/(\d+)/trim$", path):
                # Step 1 (separate from Export): trim only, no episode yet.
                vid = int(re.match(r"^/api/videos/(\d+)/trim$", path).group(1))  # type: ignore
                v = app.db.get_video(vid)
                if not v or not v.get("local_path") or not Path(v["local_path"]).exists():
                    self._error("Video not found or not downloaded"); return
                body = self._body()
                try:
                    ip, op = float(body.get("in_point") or 0), float(body.get("out_point") or 0)
                except (TypeError, ValueError):
                    self._error("in_point/out_point must be numbers"); return
                if op - ip < 1:
                    self._error("Selected range is too short (minimum 1 second)"); return
                params = {
                    "video_id": vid, "source_path": v["local_path"],
                    "in_point": ip, "out_point": op,
                    "accurate": bool(body.get("accurate", True)),
                    "title": str(body.get("title") or v.get("title") or ""),
                    "replace_path": str(body.get("replace_path") or ""),
                    "transcribe": bool(body.get("transcribe", False)),
                    "whisper_model": str(body.get("whisper_model") or app.settings.get("whisper_model") or "small"),
                    "llm": _llm_settings(app),
                }
                job_id = app.jobs.start(_trim_job(app, params))
                self._json({"job_id": job_id}, status=202)
            elif re.match(r"^/api/videos/(\d+)/transcribe-segment$", path):
                vid = int(re.match(r"^/api/videos/(\d+)/transcribe-segment$", path).group(1))  # type: ignore
                body = self._body()
                try:
                    ip, op = float(body.get("in_point") or 0), float(body.get("out_point") or 0)
                except (TypeError, ValueError):
                    self._error("in_point/out_point must be numbers"); return
                if op - ip < 1:
                    self._error("Selected range is too short (minimum 1 second)"); return
                job_id = app.jobs.start(_transcribe_segment_job(app, vid, ip, op))
                self._json({"job_id": job_id}, status=202)
            elif path == "/api/titles/suggest":
                body = self._body()
                text = str(body.get("text") or "")[:200000]
                if not text.strip():
                    self._error("text is required"); return
                self._json(titles_module.suggest_titles(text, _llm_settings(app)))
            elif path == "/api/podcast/server/start":
                self._body()
                app.start_podcast_server()
                self._json(app.podcast_status())
            elif path == "/api/podcast/server/stop":
                self._body()
                app.stop_podcast_server()
                self._json(app.podcast_status())
            elif path == "/api/podcast/tunnel/start":
                self._body()
                if app.tunnel.is_running:
                    self._json(app.podcast_status())
                    return
                app.start_tunnel()
                self._json(app.podcast_status())
            elif path == "/api/podcast/tunnel/stop":
                self._body()
                app.tunnel.stop()
                app._clear_tunnel()
                self._json(app.podcast_status())
            elif path == "/api/feed/rebuild":
                self._body()
                count = app.regenerate_feed()
                self._json({"episodes": count, "feed_url": app.podcast_status()["feed_url_in_use"]})
            elif path == "/api/open-folder":
                self._post_open_folder()
            elif re.match(r"^/api/jobs/([0-9a-f]+)/cancel$", path):
                self._body()
                jid = re.match(r"^/api/jobs/([0-9a-f]+)/cancel$", path).group(1)  # type: ignore
                self._json({"cancelled": app.jobs.cancel(jid)})
            else:
                self._error("Not found", 404)
        except TunnelError as e:
            self._error(e, 400)
        except Exception as e:  # noqa: BLE001
            self._error(e, 500)

    def _post_settings(self):
        app = self.app
        body = self._body()
        allowed = set(config.DEFAULT_SETTINGS.keys())
        changed_podcast = False
        for k, v in body.items():
            if k in allowed:
                app.settings[k] = v
                if k.startswith("podcast_") or k in ("server_port", "public_base_url"):
                    changed_podcast = True
        config.save_settings(app.settings)
        if int(app.settings.get("server_port") or 8765) != app.podcast_server.port:
            was_running = app.podcast_server.is_running
            app.podcast_server.stop()
            app.podcast_server = PodcastServer(port=int(app.settings.get("server_port") or 8765))
            if was_running:
                app.podcast_server.start()
        if changed_podcast:
            app.regenerate_feed()
        self._json(app.settings)

    def _post_export(self):
        app = self.app
        body = self._body()
        vid = int(body.get("video_id") or 0)
        v = app.db.get_video(vid) if vid else None
        if not v or not v.get("local_path") or not Path(v["local_path"]).exists():
            self._error("Video not found or not downloaded")
            return
        if not str(body.get("title") or "").strip():
            self._error("title is required")
            return
        try:
            start = float(body.get("in_point") or 0)
            end = float(body.get("out_point") or 0)
        except (TypeError, ValueError):
            self._error("in_point/out_point must be numbers")
            return
        if end - start < 1:
            self._error("Selected range is too short (minimum 1 second)")
            return
        params = {
            "video_id": vid,
            "source_path": v["local_path"],
            "source_url": v["url"],
            "title": str(body["title"]).strip(),
            "description": str(body.get("description") or ""),
            "tags": str(body.get("tags") or ""),
            "episode_number": int(body.get("episode_number") or 0),
            "explicit": bool(body.get("explicit")),
            "in_point": start, "out_point": end,
            "accurate": bool(body.get("accurate", True)),
            "loudnorm": bool(body.get("loudnorm", True)),
            "bitrate": str(body.get("bitrate") or app.settings.get("mp3_bitrate", "128k")),
            "artist": app.settings.get("podcast_author", ""),
            "want_video": bool(body.get("want_video", True)),
            "want_audio": bool(body.get("want_audio", True)),
            "media_type": str(body.get("media_type") or "audio"),
            "transcribe": bool(body.get("transcribe", False)),
            "whisper_model": str(body.get("whisper_model") or app.settings.get("whisper_model") or "small"),
            "llm": _llm_settings(app),
        }
        if not params["want_video"] and not params["want_audio"]:
            self._error("Nothing to export: enable video and/or podcast audio")
            return
        pre = str(body.get("pretrimmed_path") or "")
        if pre:
            pp = Path(pre)
            try:
                inside = pp.resolve().parent == config.PODCAST_EPISODES_DIR.resolve()
            except Exception:
                inside = False
            if not inside or not pp.exists():
                self._error("Trimmed file not found — click Trim first, then Export.")
                return
            params["pretrimmed_path"] = str(pp)
        job_id = app.jobs.start(_export_job(app, params))
        self._json({"job_id": job_id}, status=202)

    def _post_open_folder(self):
        body = self._body()
        targets = {
            "downloads": config.DOWNLOADS_DIR,
            "videos": config.VIDEO_EXPORT_DIR,
            "feed": config.PODCAST_DIR,
            "podcast_episodes": config.PODCAST_EPISODES_DIR,
        }
        target = targets.get(str(body.get("target") or ""))
        if target is None:
            self._error("Unknown folder target")
            return
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(target))  # type: ignore[attr-defined]  # Windows
        except Exception as e:  # noqa: BLE001
            self._error(e, 500)
            return
        self._json({"ok": True})

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        app = self.app
        m = re.match(r"^/api/youtube/queue/(\d+)$", path)
        if m:
            slot_id = int(m.group(1))
            slot = next((s for s in app.db.list_premiere_slots() if int(s["id"]) == slot_id), None)
            if not slot:
                self._error("Queue entry not found", 404); return
            if str(slot.get("status") or "") not in ("failed", "draft"):
                self._error("Only failed/draft queue entries can be cleared (scheduled premieres stay on YouTube).", 409); return
            app.db.delete_premiere_slot(slot_id)
            self._json({"ok": True})
            return
        m = re.match(r"^/api/episodes/(\d+)$", path)
        if m:
            removed = app.db.delete_episode(int(m.group(1)))
            if not removed:
                self._error("Episode not found", 404)
                return
            app.db.delete_pending_for_ref("episode_media", int(m.group(1)))
            for _fn in (removed.get("video_filename"), removed.get("mp3_filename")):
                if _fn:
                    try:
                        (config.PODCAST_EPISODES_DIR / _fn).unlink(missing_ok=True)
                    except OSError:
                        pass
            app.regenerate_feed()
            self._json({"ok": True})
            return
        m = re.match(r"^/api/videos/(\d+)$", path)
        if m:
            vid = int(m.group(1))
            # Clearing a Fetch video schedules its local file for deletion
            # in 2 days (Settings → Storage can cancel). The ?file=1 flag
            # is accepted for compatibility but no longer deletes instantly.
            v = app.db.get_video(vid)
            scheduled = None
            if v and v.get("local_path"):
                try:
                    scheduled = storage_service.schedule_video_deletion(app.db, v)
                except Exception:
                    scheduled = None
            app.db.delete_video(vid)
            self._json({"ok": True, "file_deletion_scheduled": scheduled})
            return
        self._error("Not found", 404)


class _WebServer(ThreadingHTTPServer):
    daemon_threads = True
    app: WebApp  # set per-instance


def make_server(app: WebApp, port: int, host: str = "127.0.0.1") -> _WebServer:
    httpd = _WebServer((host, int(port)), _Handler)
    httpd.app = app
    return httpd


# --------------------------------------------------------------------- entry
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--yt-dlp-worker" in argv:
        idx = argv.index("--yt-dlp-worker")
        import yt_dlp
        return int(yt_dlp.main(argv[idx + 1:]) or 0)

    smoke = "--smoke-test" in argv
    no_browser = "--no-browser" in argv or smoke
    port_override = None
    if "--port" in argv:
        try:
            port_override = int(argv[argv.index("--port") + 1])
        except (IndexError, ValueError):
            pass

    config.ensure_dirs()
    settings = config.load_settings()
    db = Database()
    app = WebApp(db, settings)
    app.regenerate_feed()
    if settings.get("auto_start_server", True):
        try:
            app.start_podcast_server()
        except OSError as e:
            print(f"Podcast feed server could not start: {e}", flush=True)

    web_port = port_override or int(settings.get("web_port") or 8766)
    httpd = make_server(app, web_port)
    url = f"http://127.0.0.1:{web_port}/"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    if smoke:
        try:
            for check_path in ("/", "/api/status", "/manifest.webmanifest"):
                with urllib.request.urlopen(url.rstrip("/") + check_path, timeout=10) as r:
                    assert r.status == 200, (check_path, r.status)
            print("WEB_SMOKE_OK", url, flush=True)
        finally:
            httpd.shutdown()
            app.podcast_server.stop()
        return 0

    print(f"{config.APP_NAME} web UI: {url}", flush=True)
    print(f"Podcast feed: {app.podcast_status()['feed_url_in_use']}", flush=True)
    if not no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        try:
            app.stop_podcast_server()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
