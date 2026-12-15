"""Upload a trimmed podcast episode (MP4 video or MP3) to Spotify for Creators.

Spotify accepts MP4/MOV video episodes (H.264/AAC recommended, no file-size
limit under 10 GB recommended) — the app's trimmed MP4 can be uploaded
directly, no separate MP3 extraction needed. MP3s still work too.

Uses the AI video scheduler's signed-in Google profile
(``AI video scheduler\\data\\browser\\tiktok_profile``) via Playwright —
the same profile that holds the YouTube Studio session.

Default is HEADLESS (no visible window) with a real-Chrome user agent,
following the scheduler's youtube.py pattern. Use --no-headless to watch
it work in a visible window, e.g. for the first run or if Spotify ever
challenges the headless browser.

Examples:
    python spotify_upload.py --episode-id 3 --publish
    python spotify_upload.py --mp3 "data\\podcast_feed\\episodes\\Preaching.mp3" `
        --title "Sunday Preaching | Dec 20, 2026" --description "..." --publish
    python spotify_upload.py --episode-id 3 --no-headless   # stop at Review, do not publish

Without --publish the script stops at the Review step (draft saved).
With --publish it selects "Now", clicks Publish, and verifies the episode
appears as Published in the Episodes list.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from playwright.sync_api import sync_playwright

from lifestream_browser import launch_google_profile

SHOW_ID = "2kLjfd8FW6i3qin2Fcq3ot"
EPISODES_URL = f"https://creators.spotify.com/pod/show/{SHOW_ID}/episodes"
SCHEDULER_ROOT = Path(os.environ.get("LCCM_SCHEDULER_ROOT", r"D:\Users\Administrator\Documents\AI video scheduler"))
GOOGLE_PROFILE = SCHEDULER_ROOT / "data" / "browser" / "tiktok_profile"
SHOTS_DIR = Path(__file__).resolve().parent / "data" / "spotify_shots"


def clean(s): return (s or "").replace("\ufeff", "")
def body_text(page):
    try: return clean(page.evaluate("() => document.body.innerText || ''"))
    except Exception: return ""
def shot(page, name):
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        page.screenshot(path=str(SHOTS_DIR / name)); print("screenshot:", SHOTS_DIR / name, flush=True)
    except Exception as e:
        print("shot fail:", str(e)[:150], flush=True)
def dismiss_cookies(page):
    for sel in ['button:has-text("Allow All")', 'button[aria-label="Close preference center"]']:
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=4000); page.wait_for_timeout(1500); return
        except Exception: pass
def js_click_button(page, pattern):
    return page.evaluate("""(pat) => {
      const b = [...document.querySelectorAll('button')].find(x => new RegExp(pat).test(x.innerText || ''));
      if (b) { b.click(); return true; } return false;
    }""", pattern)


def resolve_inputs(args) -> tuple[Path, str, str]:
    if args.episode_id:
        from dcc_app.db import Database
        from dcc_app import config as app_config
        ep = next((e for e in Database().list_episodes() if e["id"] == args.episode_id), None)
        if not ep:
            raise SystemExit(f"Episode id {args.episode_id} not found in local library.")
        _fn = ep.get("video_filename") or ep.get("mp3_filename") or ""
        if not _fn:
            raise SystemExit(f"Episode {args.episode_id} has no media file (video/mp3) in the local library.")
        mp3 = app_config.PODCAST_EPISODES_DIR / _fn
        title = args.title or ep["title"]
        desc = args.description or ep.get("description") or ep["title"]
        return mp3, title, desc
    if not args.mp3 or not args.title:
        raise SystemExit("Provide --episode-id, or both --mp3 and --title.")
    return Path(args.mp3), args.title, (args.description or args.title)


def main() -> int:
    ap = argparse.ArgumentParser(description="Upload a podcast episode (MP4 video or MP3) to Spotify for Creators")
    ap.add_argument("--episode-id", type=int, help="Local library episode id (media file/title/description from DB)")
    ap.add_argument("--mp3", help="Path to media file — MP3 audio or MP4 video (alternative to --episode-id)")
    ap.add_argument("--title", help="Episode title (defaults to the DB episode title)")
    ap.add_argument("--description", help="Episode description (defaults to DB description)")
    ap.add_argument("--headless", action=argparse.BooleanOptionalAction, default=True,
                    help="Run headless (default). Use --no-headless for a visible window.")
    ap.add_argument("--publish", action="store_true", help="Actually publish (default: stop at Review)")
    ap.add_argument("--allow-duplicate", action="store_true")
    args = ap.parse_args()

    mp3, title, desc = resolve_inputs(args)
    if not mp3.exists():
        raise SystemExit(f"Media file not found: {mp3}")
    print(f"Media: {mp3} ({mp3.stat().st_size / 1048576:.1f} MB) headless={args.headless} publish={args.publish}", flush=True)

    published = False
    with sync_playwright() as pw:
        ctx = launch_google_profile(pw, GOOGLE_PROFILE, headless=args.headless)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(EPISODES_URL, wait_until="domcontentloaded", timeout=120000)
        page.wait_for_timeout(9000)
        dismiss_cookies(page)
        txt = body_text(page)
        if "accounts.spotify.com" in page.url or "welcome back" in txt.lower()[:200]:
            print("NOT LOGGED IN on Google profile — run once headed (--no-headless) and log in.", flush=True)
            ctx.close(); return 2
        if not args.allow_duplicate and title.lower() in txt.lower():
            print(f"ABORT: an episode titled '{title}' already appears on Episodes page (duplicate guard).", flush=True)
            ctx.close(); return 3

        btn = page.locator('button:has-text("New episode"), a:has-text("New episode")')
        btn.first.click(timeout=15000)
        page.wait_for_timeout(5000)
        dismiss_cookies(page)
        fi = page.locator('input[type="file"]')
        assert fi.count() > 0, "no file input on upload step"
        fi.first.set_input_files(str(mp3))
        print("file set; waiting for upload to complete...", flush=True)
        deadline = time.time() + 1800
        last = ""
        while time.time() < deadline:
            page.wait_for_timeout(6000)
            t = body_text(page)
            if t[:300] != last:
                print("  ...", t[:200].replace("\n", " | "), flush=True); last = t[:300]
            try:
                visible = page.locator('input[name="title"]').first.is_visible()
            except Exception:
                visible = False
            if visible and "uploading" not in t.lower():
                break
            if "upload failed" in t.lower():
                print("UPLOAD FAILED:", t[:1200], flush=True); ctx.close(); return 4
        else:
            print("TIMEOUT waiting for upload", flush=True); ctx.close(); return 4

        # Details: title + description (insert_text avoids rich-editor garbling)
        tloc = page.locator('input[name="title"]').first
        tloc.click(timeout=8000); tloc.fill(title, timeout=8000)
        dloc = page.locator('div[name="description"]').first
        dloc.click(timeout=8000)
        page.keyboard.press("Control+A")
        page.keyboard.insert_text(desc)
        page.wait_for_timeout(2000)
        dval = page.evaluate("() => { const el=document.querySelector('div[name=\"description\"]'); return el ? (el.innerText||'') : ''; }")
        if title[:20] not in dval and desc[:20] not in dval:
            print("description readback unexpected:", clean(dval)[:200], flush=True)
        shot(page, "upload_details.png")

        # Next -> Review (dismiss banner first; JS click fallback for overlays)
        dismiss_cookies(page)
        nxt = page.locator('button:has-text("Next")').first
        try:
            nxt.scroll_into_view_if_needed(timeout=10000)
            nxt.click(timeout=15000)
        except Exception:
            js_click_button(page, "^\\s*Next\\s*$|Next")
        page.wait_for_timeout(9000)
        txt = body_text(page)
        print("REVIEW:", txt[:2000].replace("\n", " | "), flush=True)
        shot(page, "upload_review.png")
        if "verify your email" in txt.lower():
            print("BLOCKED: email verification required before publishing. Draft saved at Review.", flush=True)
            ctx.close(); return 5
        if not args.publish:
            print("STOPPED_AT_REVIEW (no --publish). Draft saved.", flush=True)
            ctx.close(); return 0

        # Select "Now"
        page.evaluate("""() => {
          const labels = [...document.querySelectorAll('label')];
          const l = labels.find(x => (x.innerText||'').trim() === 'Now');
          if (l) l.click();
        }""")
        page.wait_for_timeout(1500)
        checked = page.evaluate("""() => {
          const labels = [...document.querySelectorAll('label')];
          const l = labels.find(x => (x.innerText||'').trim() === 'Now');
          if (!l) return 'no-label';
          const inp = l.querySelector('input') || document.getElementById(l.getAttribute('for') || '');
          return inp ? inp.checked : 'no-input';
        }""")
        print("Now checked:", checked, flush=True)
        shot(page, "upload_before_publish.png")
        pub = page.locator('button:has-text("Publish")').first
        try:
            pub.scroll_into_view_if_needed(timeout=10000)
            pub.click(timeout=20000)
        except Exception:
            js_click_button(page, "^\\s*Publish\\s*$")
        page.wait_for_timeout(12000)
        print("after publish:", body_text(page)[:1500].replace("\n", " | "), flush=True)
        shot(page, "upload_published.png")

        page.goto(EPISODES_URL, wait_until="domcontentloaded", timeout=120000)
        page.wait_for_timeout(9000)
        t2 = body_text(page)
        i = t2.lower().find(title.lower()[:40])
        published = i >= 0 and "published" in t2[max(0, i - 100):i + 300].lower()
        print("verified published:", published, flush=True)
        if i >= 0:
            print("context:", t2[max(0, i - 200):i + 400].replace("\n", " | "), flush=True)
        ctx.close()
    print(json.dumps({"published": published, "media": str(mp3), "title": title}), flush=True)
    return 0 if published else 6


if __name__ == "__main__":
    raise SystemExit(main())
