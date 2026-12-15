"""Facebook discovery/download via yt-dlp.

Reality check (also shown in the app): facebook.com redirects logged-out
visitors to a login page, so listing a public page's videos needs a
logged-in session — either --cookies-from-browser (Chrome/Edge/Firefox where
you are already logged in to Facebook) or a cookies.txt exported from your
browser. Pasting an individual video/live link is the most reliable path.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

from . import config
from .media import CancelledError

ProgressCb = Callable[[float, str], None]


class FbError(RuntimeError):
    pass


def _yt_dlp_cmd() -> list[str]:
    exe = config.find_tool("yt-dlp")
    if exe:
        return [exe]
    # Fall back to the bundled/pip yt_dlp module.
    try:
        import yt_dlp  # noqa: F401
    except Exception:
        raise FbError(
            "yt-dlp was not found. Install it with:  pip install yt-dlp\n"
            "or:  winget install yt-dlp.yt-dlp") from None
    if getattr(sys, "frozen", False):
        # Frozen exe runs itself as the yt-dlp worker (handled in main()).
        return [sys.executable, "--yt-dlp-worker"]
    return [sys.executable, "-m", "yt_dlp"]


def normalize_page_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise FbError("Enter the Facebook page URL first.")
    if "://" not in url:
        url = "https://" + url
    return url.rstrip("/")


def cookie_args(settings: dict) -> list[str]:
    source = settings.get("cookie_source", "none")
    if source == "scheduler":
        # Reuse the AI video scheduler project's signed-in LifeStream
        # Playwright profile (bundled-Chromium profile; yt-dlp reads its
        # cookies via the "chromium" browser with an explicit profile path).
        prof = Path(settings.get("scheduler_mbs_profile") or config.DEFAULT_SETTINGS["scheduler_mbs_profile"])
        if not prof.exists():
            # Degrade gracefully on PCs without the scheduler project:
            # proceed without cookies (pasted public links usually still work).
            return []
        return ["--cookies-from-browser", f"chromium:{prof}"]
    if source in ("chrome", "edge", "firefox"):
        profile = str(settings.get("cookie_profile") or "").strip()
        value = f"{source}:{profile}" if profile else source
        return ["--cookies-from-browser", value]
    if source == "file":
        path = Path(settings.get("cookies_file", ""))
        if path.exists():
            return ["--cookies", str(path)]
        raise FbError("Cookies file not found. Pick your exported cookies.txt again.")
    return []


def _run_json(args: list[str], timeout: int = 300) -> dict:
    cmd = _yt_dlp_cmd() + args
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, **config.no_window_kwargs())
    except subprocess.TimeoutExpired:
        raise FbError("Facebook took too long to respond. Check your connection and try again.") from None
    if proc.returncode != 0:
        raise FbError(_friendly_error(proc.stderr or proc.stdout))
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise FbError("Unexpected response from Facebook/yt-dlp. Try again or paste the video link directly.") from None


def _friendly_error(text: str) -> str:
    t = (text or "")
    tail = "\n".join([ln for ln in t.splitlines() if ln.strip()][-4:])
    if "login" in t.lower() or "cookies" in t.lower() and "facebook" in t.lower():
        return ("Facebook is asking for a login (public pages redirect to login when logged out), "
                "or its page listing is not readable this way.\n"
                "Fix: on the Fetch page (Advanced settings) choose a cookie source — the LifeStream "
                "Playwright profile, or Chrome while logged into Facebook there (close the browser first), "
                "or a cookies.txt file. Tip: pasting a single public video/live link usually works "
                "without any of this.\n\n"
                f"Details: {tail}")
    if "DPAPI" in t or "decrypt" in t.lower():
        return ("This Chrome version uses app-bound cookie encryption, so yt-dlp cannot import its "
                "cookies directly.\nFix options:\n"
                "1) In that Chrome profile, export cookies.txt (e.g. the “Get cookies.txt LOCALLY” extension), "
                "choose “Cookies file” on the Fetch page, and paste its path — this works with every Chrome version.\n"
                "2) Or set the cookie source to None and paste a single public video/live link — those usually "
                "work without any login.\n\n"
                f"Details: {tail}")
    if "Unsupported URL" in t:
        return ("Facebook doesn't allow listing a page's videos directly this way (the page link "
                "bounces to login even when signed in).\n"
                "What works instead:\n"
                "• Scan (it discovers links via the signed-in LifeStream browser profile), or\n"
                "• Paste a single video/live link below — public links work without any login.\n\n"
                f"Details: {tail}")
    return f"yt-dlp could not read that Facebook link:\n{tail or t[-600:]}"


def _normalize_entry(entry: dict) -> dict | None:
    if not isinstance(entry, dict):
        return None
    url = entry.get("webpage_url") or entry.get("url") or ""
    if not url or url.startswith("http://") is False and "facebook.com" not in url:
        # Flat-playlist entries sometimes carry only a relative/id url; rebuild below.
        if entry.get("id") and ("facebook" in str(entry.get("extractor", "")) or entry.get("webpage_url")):
            url = str(entry.get("webpage_url") or "")
    if not url:
        return None
    duration = entry.get("duration")
    return {
        "fb_id": str(entry.get("id") or ""),
        "url": url,
        "title": (entry.get("title") or "Untitled Facebook video").strip(),
        "duration_seconds": float(duration) if isinstance(duration, (int, float)) else 0.0,
        "upload_date": str(entry.get("upload_date") or ""),
        "thumbnail_url": str(entry.get("thumbnail") or ""),
        "description": str(entry.get("description") or ""),
    }


def parse_scan_json(data: dict) -> list[dict]:
    """Pure parser (unit-testable with canned yt-dlp output)."""
    entries = data.get("entries") if isinstance(data, dict) else None
    out = []
    if entries:
        for e in entries:
            norm = _normalize_entry(e)
            if norm:
                out.append(norm)
    elif data.get("id") or data.get("webpage_url"):
        norm = _normalize_entry(data)
        if norm:
            out.append(norm)
    return out


def scan_page(page_url: str, settings: dict, limit: int = 30) -> list[dict]:
    page_url = normalize_page_url(page_url)
    candidates = [page_url, page_url + "/videos/"]
    last_err: Exception | None = None
    for cand in candidates:
        try:
            data = _run_json(
                ["--flat-playlist", "--playlist-end", str(limit), "-J",
                 "--no-warnings"] + cookie_args(settings) + [cand])
            results = parse_scan_json(data)
            if results:
                return results
        except FbError as e:
            last_err = e
    if last_err:
        raise last_err
    raise FbError("No videos were returned for that page. Try again with a logged-in cookie source, "
                  "or paste a specific video/live link instead.")


def fetch_video_info(url: str, settings: dict) -> dict:
    url = (url or "").strip()
    if "facebook.com" not in url and "fb.watch" not in url:
        raise FbError("That does not look like a Facebook video link. Paste a facebook.com or fb.watch link.")
    data = _run_json(["-J", "--no-playlist", "--no-warnings"] + cookie_args(settings) + [url])
    norm = _normalize_entry(data)
    if not norm:
        raise FbError("Could not read that video. Try again, or check the cookie source setting.")
    norm["url"] = url
    return norm


def download_video(url: str, dest_dir: str | Path, settings: dict,
                   info: dict | None = None,
                   progress_cb: ProgressCb | None = None,
                   should_cancel: Callable[[], bool] | None = None) -> tuple[Path, dict]:
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    if not info:
        info = fetch_video_info(url, settings)
    fb_id = re.sub(r"[^A-Za-z0-9_-]", "_", info.get("fb_id") or "video")
    outtmpl = str(dest_dir / f"{fb_id}.%(ext)s")
    args = (["-f", "bv*[height<=1080]+ba/b[height<=1080]/best",
             "--merge-output-format", "mp4", "--no-playlist", "--newline",
             "-o", outtmpl, "--no-warnings"]
            + cookie_args(settings) + [url])
    cmd = _yt_dlp_cmd() + args
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **config.no_window_kwargs())
    assert proc.stdout is not None
    last_pct = -1.0
    try:
        # Binary readline avoids text-mode pipe buffering delaying progress.
        while True:
            raw = proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace")
            if should_cancel and should_cancel():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise CancelledError("Download cancelled.")
            m = re.search(r"(\d+(?:\.\d+)?)%", line)
            if m and "Downloading" in line or (m and "%" in line):
                try:
                    pct = float(m.group(1)) / 100.0
                except (ValueError, AttributeError):
                    continue
                if progress_cb and abs(pct - last_pct) > 0.005:
                    last_pct = pct
                    progress_cb(pct, line.strip()[-80:])
        proc.wait(timeout=60)
    except CancelledError:
        raise
    if proc.returncode != 0:
        raise FbError("Download failed. Facebook may require a logged-in session — "
                      "set a cookie source on the Fetch page and try again.")
    matches = sorted(dest_dir.glob(f"{fb_id}.*"), key=lambda p: p.stat().st_mtime if p.exists() else 0)
    media = [p for p in matches if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")]
    if not media:
        raise FbError("Download finished but the video file was not found in the downloads folder.")
    path = media[-1]
    if progress_cb:
        progress_cb(1.0, "Download complete.")
    return path, info
