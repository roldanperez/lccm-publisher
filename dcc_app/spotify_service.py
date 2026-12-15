"""Upload a podcast episode (MP4 video or MP3) to Spotify for Creators.

Extracted from spotify_upload.py so both the CLI and the web app share one
proven flow: Episodes -> New episode -> upload file -> Details
(title + description via insert_text) -> Review -> Now -> Publish ->
verify in Episodes list. Handles YouTube-style cookie banners, the
still-checking warning dialog, and duplicate-title guard.
"""
from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Callable

from . import media

ProgressCb = Callable[[float, str], None]
CancelCb = Callable[[], bool]

SHOW_ID = "2kLjfd8FW6i3qin2Fcq3ot"
EPISODES_URL = f"https://creators.spotify.com/pod/show/{SHOW_ID}/episodes"
SCHEDULER_ROOT = Path(os.environ.get("LCCM_SCHEDULER_ROOT", Path(__file__).resolve().parents[2] / "AI video scheduler"))
GOOGLE_PROFILE = SCHEDULER_ROOT / "data" / "browser" / "tiktok_profile"


class SpotifyError(RuntimeError):
    def __init__(self, message: str, kind: str = "failed"):
        super().__init__(message)
        self.kind = kind  # not_logged_in | duplicate | upload_failed | blocked_email | failed


def _clean(s): return (s or "").replace("\ufeff", "")


def _body_text(page):
    try: return _clean(page.evaluate("() => document.body.innerText || ''"))
    except Exception: return ""


def _dialog_text(page):
    try:
        return _clean(page.evaluate("""() => {
          const ds = [...document.querySelectorAll('[role="dialog"]')].filter(d => d.offsetParent !== null || d.getBoundingClientRect().width > 0);
          const d = ds[ds.length - 1];
          return d ? (d.innerText || '') : (document.body.innerText || '');
        }"""))
    except Exception:
        return _body_text(page)


def _shot(page, shot_dir, name):
    if not shot_dir:
        return
    try:
        shot_dir.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(shot_dir) / name))
    except Exception:
        pass


def _dismiss_cookies(page):
    for sel in ['button:has-text("Allow All")', 'button[aria-label="Close preference center"]']:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=4000); page.wait_for_timeout(1500); return
        except Exception:
            pass


def _upload_episode_locked(media_path: str | Path, title: str, description: str = "",
                   headless: bool = True, publish: bool = True,
                   allow_duplicate: bool = False,
                   progress_cb: ProgressCb | None = None,
                   should_cancel: CancelCb | None = None,
                   shot_dir: Path | None = None) -> dict:
    """Upload media_file as a new Spotify episode. Returns published/verified info."""
    media_file = Path(media_path)
    if not media_file.exists():
        raise SpotifyError(f"Media file not found: {media_file}", kind="failed")
    try:
        from playwright.sync_api import sync_playwright
        from lifestream_browser import launch_google_profile
    except Exception as e:
        raise SpotifyError(f"Playwright unavailable: {e}", kind="failed") from e

    def prog(frac, msg):
        if progress_cb:
            progress_cb(frac, msg)
        if should_cancel and should_cancel():
            raise media.CancelledError("Spotify upload cancelled.")

    with sync_playwright() as pw:
        ctx = launch_google_profile(pw, GOOGLE_PROFILE, headless=headless)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            prog(0.03, "Opening Spotify for Creators…")
            page.goto(EPISODES_URL, wait_until="domcontentloaded", timeout=120000)
            page.wait_for_timeout(9000)
            _dismiss_cookies(page)
            txt = _body_text(page)
            if "accounts.spotify.com" in page.url or "welcome back" in txt.lower()[:200]:
                raise SpotifyError("Not logged in to Spotify on the LifeStream profile. "
                                   "Run once headed (spotify_upload.py --no-headless) and log in.", kind="not_logged_in")
            if not allow_duplicate and title.lower() in txt.lower():
                raise SpotifyError(f"An episode titled '{title}' already appears on the Episodes page "
                                   "(duplicate guard). Pass allow_duplicate to override.", kind="duplicate")
            prog(0.08, "Starting new episode upload…")
            btn = page.locator('button:has-text("New episode"), a:has-text("New episode")')
            btn.first.click(timeout=15000)
            page.wait_for_timeout(5000)
            _dismiss_cookies(page)
            fi = page.locator('input[type="file"]')
            if fi.count() == 0:
                raise SpotifyError("No file input on upload step", kind="upload_failed")
            fi.first.set_input_files(str(media_file))
            prog(0.15, "File uploading to Spotify…")
            deadline = time.time() + 1800
            last = ""
            while time.time() < deadline:
                if should_cancel and should_cancel():
                    raise media.CancelledError("Spotify upload cancelled.")
                page.wait_for_timeout(6000)
                t = _body_text(page)
                if t[:300] != last:
                    prog(0.15 + 0.3 * min(1.0, (time.time() % 60) / 60), t[:120].replace("\n", " | "))
                    last = t[:300]
                try:
                    visible = page.locator('input[name="title"]').first.is_visible()
                except Exception:
                    visible = False
                if visible and "uploading" not in t.lower():
                    break
                if "upload failed" in t.lower():
                    raise SpotifyError(f"Spotify upload failed: {t[:400]}", kind="upload_failed")
            else:
                raise SpotifyError("Timed out waiting for Spotify upload to complete", kind="upload_failed")

            prog(0.5, "Filling title + description…")
            tloc = page.locator('input[name="title"]').first
            tloc.click(timeout=8000); tloc.fill(title, timeout=8000)
            dloc = page.locator('div[name="description"]').first
            dloc.click(timeout=8000)
            page.keyboard.press("Control+A")
            page.keyboard.insert_text(description or title)
            page.wait_for_timeout(2000)
            _shot(page, shot_dir, "spotify_details.png")

            prog(0.62, "Proceeding to Review…")
            _dismiss_cookies(page)
            nxt = page.locator('button:has-text("Next")').first
            try:
                nxt.scroll_into_view_if_needed(timeout=10000)
                nxt.click(timeout=15000)
            except Exception:
                page.evaluate("""() => {
                  const b = [...document.querySelectorAll('button')].find(x => /^\\s*Next\\s*$/.test(x.innerText || '') || /Next/.test(x.innerText || ''));
                  if (b) b.click();
                }""")
            page.wait_for_timeout(9000)
            txt = _body_text(page)
            _shot(page, shot_dir, "spotify_review.png")
            if "verify your email" in txt.lower():
                raise SpotifyError("Spotify email verification required before publishing. "
                                   "Draft saved at Review — verify via the link Spotify emailed, then retry.", kind="blocked_email")
            if not publish:
                return {"published": False, "stopped_at_review": True, "title": title,
                        "media": str(media_file)}

            prog(0.78, "Setting Publish = Now…")
            page.evaluate("""() => {
              const labels = [...document.querySelectorAll('label')];
              const l = labels.find(x => (x.innerText||'').trim() === 'Now');
              if (l) l.click();
            }""")
            page.wait_for_timeout(1500)
            # Wait for preview generation (Publish can silently no-op before it finishes)
            _dl = time.time() + 900
            while time.time() < _dl:
                if should_cancel and should_cancel():
                    raise media.CancelledError("Spotify upload cancelled.")
                if "generating preview" not in _dialog_text(page).lower():
                    break
                prog(0.85, "Generating preview…")
                page.wait_for_timeout(8000)
            _shot(page, shot_dir, "spotify_before_publish.png")
            pub = page.locator('button:has-text("Publish")').first
            try:
                pub.scroll_into_view_if_needed(timeout=10000)
                pub.click(timeout=20000)
            except Exception:
                page.evaluate("""() => {
                  const b = [...document.querySelectorAll('button')].find(x => /^\\s*Publish\\s*$/.test(x.innerText || ''));
                  if (b) b.click();
                }""")
            prog(0.9, "Publishing…")
            page.wait_for_timeout(12000)
            _shot(page, shot_dir, "spotify_published.png")

            page.goto(EPISODES_URL, wait_until="domcontentloaded", timeout=120000)
            page.wait_for_timeout(9000)
            t2 = _body_text(page)
            i = t2.lower().find(title.lower()[:40])
            verified = i >= 0 and "published" in t2[max(0, i - 100):i + 300].lower()
            prog(1.0, "Spotify upload complete." if verified else "Published — verification inconclusive, check Episodes list.")
            spotify_url = ""
            try:
                hrefs = page.evaluate("""(prefix) => [...document.querySelectorAll('a[href*="/episode/"]')]
                  .filter(a => (a.innerText || '').trim().toLowerCase().startsWith(prefix))
                  .map(a => a.href)""", title.lower()[:40])
                for h in hrefs or []:
                    m2 = re.search(r"/episode/([\w]+)/", h or "")
                    if m2:
                        spotify_url = f"https://creators.spotify.com/pod/show/{SHOW_ID}/episode/{m2.group(1)}"
                        break
            except Exception:
                pass
            return {"published": True, "verified": verified, "title": title,
                    "media": str(media_file), "spotify_url": spotify_url}
        except media.CancelledError:
            raise
        except SpotifyError:
            _shot(page, shot_dir, "spotify_failed.png")
            raise
        except Exception as e:
            _shot(page, shot_dir, "spotify_failed.png")
            raise SpotifyError(str(e)[:500], kind="failed") from e
        finally:
            try:
                ctx.close()
            except Exception:
                pass


_UPLOAD_LOCK = threading.Lock()


def upload_episode(media_path: str | Path, title: str, description: str = "",
                   headless: bool = True, publish: bool = True,
                   allow_duplicate: bool = False,
                   progress_cb: ProgressCb | None = None,
                   should_cancel: CancelCb | None = None,
                   shot_dir: Path | None = None) -> dict:
    """Upload one episode at a time (serializes on the shared profile)."""
    with _UPLOAD_LOCK:
        return _upload_episode_locked(
            media_path, title, description=description, headless=headless,
            publish=publish, allow_duplicate=allow_duplicate,
            progress_cb=progress_cb, should_cancel=should_cancel, shot_dir=shot_dir)
