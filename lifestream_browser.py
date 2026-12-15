"""Playwright sessions on the AI video scheduler's LifeStream profiles.

Reuses the existing dedicated profiles from the AI video scheduler project
(the sibling "AI video scheduler" project's ``data/browser/`` folder):

- ``mbs_profile`` — LifeStream's own Facebook/Meta profile (logged in).
  Launched like app/mbs.py in that project (bundled Chromium, en-PH,
  Chrome/126 UA) under the same cross-process lock file
  (``mbs_profile.lock`` next to the profile), so the scheduler and this
  app never open it concurrently.
- ``tiktok_profile`` — shared Google-session profile (YouTube Studio
  channel "Life in Christ Christian Ministries"). Launched like
  app/youtube.py there (real Chrome preferred, then Edge, then bundled).

Usage:
    python lifestream_browser.py                    # probe FB + YouTube + Spotify states, extract FB links
    python lifestream_browser.py --wait-spotify 900 # keep the Google-profile window open up to 15 min
                                                    # while you log into Spotify for Creators

Requires Playwright (pip install playwright; browsers already installed
for the scheduler project). Results go to data/lifestream_probe.json.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import sync_playwright

SCHEDULER_ROOT = Path(os.environ.get("LCCM_SCHEDULER_ROOT", Path(__file__).resolve().parent.parent / "AI video scheduler"))
FB_URL = "https://www.facebook.com/LifeInChristSanPablo/videos/"
SPOTIFY_URL = "https://creators.spotify.com/home/show/2kLjfd8FW6i3qin2Fcq3ot"
YOUTUBE_URL = "https://studio.youtube.com/"
OUT_PATH = Path(__file__).resolve().parent / "data" / "lifestream_probe.json"

MBS_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
HEADLESS_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, ValueError, OSError):
        return False


@contextmanager
def profile_lock(profile_dir: Path):
    """Same O_EXCL lock-file protocol as AI video scheduler app/mbs.py:
    <profile>.lock next to the profile dir, stale after 6h or dead PID."""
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
                if stale or (owner and not pid_alive(owner)):
                    lock_file.unlink(missing_ok=True)
                else:
                    raise TimeoutError(
                        f"Profile {profile_dir.name} is in use by PID {owner} "
                        f"(lock {lock_file}). The AI video scheduler (or SPCU App) may be running it — try again shortly.")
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


def launch_google_profile(p, profile: Path, headless: bool):
    """app/youtube.py pattern: real Chrome -> Edge -> bundled Chromium."""
    args = ["--disable-blink-features=AutomationControlled", "--mute-audio"]
    common = dict(headless=headless, args=args, viewport={"width": 1400, "height": 900},
                  accept_downloads=False)
    if headless:
        common["user_agent"] = HEADLESS_UA
    last = None
    for channel in ("chrome", "msedge", None):
        try:
            if channel:
                return p.chromium.launch_persistent_context(str(profile), channel=channel, **common)
            return p.chromium.launch_persistent_context(str(profile), **common)
        except Exception as e:  # noqa: BLE001
            last = e
    raise RuntimeError(f"Could not launch Google profile {profile}: {last}")


def launch_mbs_profile(p, profile: Path, headless: bool):
    """app/mbs.py pattern: bundled Chromium, en-PH, Chrome/126 UA."""
    return p.chromium.launch_persistent_context(
        str(profile), headless=headless,
        viewport={"width": 1320, "height": 900}, locale="en-PH", user_agent=MBS_UA,
        args=["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"])


def fb_extract(page) -> dict:
    return page.evaluate("""() => {
      const links = [...document.querySelectorAll('a[href*="/videos/"], a[href*="fb.watch"], a[href*="/reel/"]')]
        .map(a => a.href).filter(h => h.includes('facebook.com') || h.includes('fb.watch'));
      return {
        title: document.title,
        url: location.href,
        has_c_user_cookie: (document.cookie || '').includes('c_user='),
        has_login_form: !!document.querySelector('input[name="email"], input[id="email"]'),
        videoLinks: [...new Set(links)].slice(0, 20),
        textStart: (document.body.innerText || '').slice(0, 300),
      };
    }""")


def page_state(page) -> dict:
    try:
        info = page.evaluate("""() => ({
          title: document.title, url: location.href,
          textStart: (document.body.innerText || '').slice(0, 400),
        })""")
    except Exception as e:  # navigating
        return {"title": "", "url": getattr(page, "url", ""), "textStart": "", "error": str(e)[:200]}
    return info


def spotify_logged_in(state: dict) -> bool:
    return "accounts.spotify.com" not in state.get("url", "") and "Welcome back" not in state.get("textStart", "")


def main() -> int:
    ap = argparse.ArgumentParser(description="Playwright LifeStream profiles (AI video scheduler)")
    ap.add_argument("--scheduler-root", default=str(SCHEDULER_ROOT))
    ap.add_argument("--headless", action=argparse.BooleanOptionalAction, default=True,
                    help="Run headless (default). Use --no-headless for a visible window (e.g. manual login).")
    ap.add_argument("--wait-spotify", type=int, default=0, metavar="SECONDS",
                    help="Keep the Google-profile browser open up to SECONDS for Spotify for Creators login")
    ap.add_argument("--skip-youtube", action="store_true")
    args = ap.parse_args()
    headless = bool(args.headless)

    root = Path(args.scheduler_root)
    mbs_profile = root / "data" / "browser" / "mbs_profile"
    google_profile = root / "data" / "browser" / "tiktok_profile"
    results: dict = {"scheduler_root": str(root), "mbs_profile": str(mbs_profile), "google_profile": str(google_profile)}

    with sync_playwright() as p:
        # --- Facebook on the LifeStream MBS profile (locked) ---
        print(f"FB profile: {mbs_profile}", flush=True)
        with profile_lock(mbs_profile):
            ctx = launch_mbs_profile(p, mbs_profile, headless)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(FB_URL, wait_until="domcontentloaded", timeout=120000)
            page.wait_for_timeout(7000)
            fb = fb_extract(page)
            fb["loggedIn"] = fb["has_c_user_cookie"] or not fb["has_login_form"]
            results["facebook"] = fb
            print(f"FB logged_in={fb['loggedIn']} links={len(fb['videoLinks'])} title={fb['title']}", flush=True)
            for link in fb["videoLinks"][:8]:
                print("  ", link, flush=True)
            ctx.close()

        # --- YouTube + Spotify on the shared Google profile ---
        print(f"Google profile: {google_profile}", flush=True)
        ctx = launch_google_profile(p, google_profile, headless)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        if not args.skip_youtube:
            page.goto(YOUTUBE_URL, wait_until="domcontentloaded", timeout=120000)
            page.wait_for_timeout(6000)
            yt = page_state(page)
            yt["loggedIn"] = "studio.youtube.com" in yt["url"] and "accounts.google.com" not in yt["url"]
            results["youtube"] = yt
            print(f"YouTube logged_in={yt['loggedIn']} url={yt['url'][:120]}", flush=True)

        sp = ctx.new_page()
        sp.goto(SPOTIFY_URL, wait_until="domcontentloaded", timeout=120000)
        sp.wait_for_timeout(7000)
        st = page_state(sp)
        st["loggedIn"] = spotify_logged_in(st)
        results["spotify"] = st
        print(f"Spotify logged_in={st['loggedIn']} url={st['url'][:140]}", flush=True)

        if args.wait_spotify > 0 and not st["loggedIn"]:
            print(f"Keeping browser open up to {args.wait_spotify}s — log into Spotify for Creators in the open window...", flush=True)
            deadline = time.time() + args.wait_spotify
            last_url = ""
            while time.time() < deadline:
                time.sleep(3)
                state = page_state(sp)
                if state["url"] != last_url:
                    print(f"  spotify -> {state['url'][:150]} loggedIn={spotify_logged_in(state)}", flush=True)
                    last_url = state["url"]
                if spotify_logged_in(state):
                    results["spotify"] = state
                    print("Spotify login detected. Opening show page; capture Settings text if you navigate there in the next minute.", flush=True)
                    for _ in range(20):
                        time.sleep(3)
                        state = page_state(sp)
                        if "settings" in state["url"]:
                            results["spotify_settings"] = state
                            print("Captured settings page:\n", state["textStart"][:1500], flush=True)
                            break
                    break
            results["spotify"] = page_state(sp)
            results["spotify"]["loggedIn"] = spotify_logged_in(results["spotify"])

        OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUT_PATH.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Saved {OUT_PATH}", flush=True)
        ctx.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
