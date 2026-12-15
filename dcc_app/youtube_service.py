"""YouTube Studio upload automation (long-form + Premiere scheduling).

Reuses the AI video scheduler's signed-in Google profile
(``AI video scheduler\\data\\browser\\tiktok_profile`` — channel
"Life in Christ Christian Ministries") via Playwright, following the
scheduler's proven Studio flow (app/youtube.py there): real-Chrome
preference, headless UA override, schedule picker with read-back.

Used by both ``youtube_upload.py`` (CLI) and the web app's Fetch page
"Post to YouTube" button (exact video, as-is, next-7PM premiere default).
"""
from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import config, media

ProgressCb = Callable[[float, str], None]
CancelCb = Callable[[], bool]

SCHEDULER_ROOT = Path(os.environ.get("LCCM_SCHEDULER_ROOT", Path(__file__).resolve().parents[2] / "AI video scheduler"))
GOOGLE_PROFILE = SCHEDULER_ROOT / "data" / "browser" / "tiktok_profile"
UPLOAD_URL = "https://www.youtube.com/upload"
CHANNEL_ID = "UCsZLHlSxjyszgkAnh8UvfZA"


class YTError(RuntimeError):
    pass


def next_7pm(now: datetime | None = None, buffer: timedelta = timedelta(hours=1)) -> datetime:
    """Next 7:00 PM local time at least `buffer` ahead (house premiere rule)."""
    now = now or datetime.now()
    candidate = now.replace(hour=19, minute=0, second=0, microsecond=0)
    if candidate >= now + buffer:
        return candidate
    return candidate + timedelta(days=1)


def next_available_7pm(taken: list[datetime], now: datetime | None = None) -> datetime:
    """First 7:00 PM slot not in `taken` — one premiere per day at 7 PM."""
    taken_set = {t.replace(second=0, microsecond=0) for t in taken}
    candidate = next_7pm(now)
    while candidate in taken_set:
        candidate += timedelta(days=1)
    return candidate


ACTIVE_SLOT_STATUSES = ("uploading", "scheduled", "published")


def active_taken_slots(db) -> list[datetime]:
    """Premiere times holding an active slot (failed/draft rows don't block)."""
    taken = []
    for row in db.list_premiere_slots():
        if str(row.get("status") or "uploading") not in ACTIVE_SLOT_STATUSES:
            continue
        try:
            taken.append(datetime.fromisoformat(str(row["premiere_at"])))
        except ValueError:
            continue
    return taken


def allocate_premiere_slot(db, video_id: int = 0, now: datetime | None = None,
                           title: str = "", local_path: str = "") -> tuple[int, datetime]:
    """Reserve the next free daily 7 PM slot in the DB. Returns (slot_id, when).

    Retries on UNIQUE conflicts (concurrent pushes)."""
    import sqlite3

    candidate = next_available_7pm(active_taken_slots(db), now)
    while True:
        iso = candidate.isoformat(timespec="minutes")
        try:
            slot_id = db.reserve_premiere_slot(iso, int(video_id or 0),
                                               title=title, local_path=local_path, status="uploading")
            return slot_id, candidate
        except sqlite3.IntegrityError:
            # Slot time exists: reuse it only if that row is inactive
            # (failed/draft — its day is free again); otherwise next day.
            conflict = next((r for r in db.list_premiere_slots() if str(r["premiere_at"]) == iso), None)
            if conflict and str(conflict.get("status") or "uploading") not in ACTIVE_SLOT_STATUSES:
                db.update_premiere_slot(int(conflict["id"]), status="uploading", youtube_video_id="",
                                        title=title, local_path=local_path, video_id=int(video_id or 0))
                return int(conflict["id"]), candidate
            candidate += timedelta(days=1)


def _clean(s) -> str:
    return (s or "").replace("​", " ")


def _body_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=5000) or ""
    except Exception:
        return ""


def _dialog_text(page) -> str:
    try:
        return page.evaluate("""() => {
          const ds = [...document.querySelectorAll('[role="dialog"]')].filter(d => d.offsetParent !== null || d.getBoundingClientRect().width > 0);
          const d = ds[ds.length - 1];
          return d ? (d.innerText || '') : (document.body.innerText || '');
        }""") or ""
    except Exception:
        return _body_text(page)


def _shot(page, shot_dir: Path | None, name: str) -> None:
    if not shot_dir:
        return
    try:
        shot_dir.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(shot_dir / name))
    except Exception:
        pass


def studio_ready(page) -> bool:
    url = (page.url or "").lower()
    if "accounts.google.com" in url:
        return False
    if "studio.youtube.com" not in url and "/upload" not in url:
        return False
    try:
        if page.locator("#avatar-btn").count() > 0 and page.locator("#avatar-btn").first.is_visible():
            return True
    except Exception:
        pass
    try:
        return page.get_by_text("Upload videos").count() > 0 or page.get_by_role("button", name="Create").count() > 0
    except Exception:
        return False


def first_visible(page, selectors, timeout_s=60):
    deadline = time.time() + timeout_s
    last_exc = None
    while time.time() < deadline:
        for sel in selectors:
            try:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first
            except Exception as exc:
                last_exc = exc
        page.wait_for_timeout(500)
    raise YTError(f"element not found: {selectors} ({last_exc})")


def click_next(page, progress_cb=None, should_cancel=None, timeout_s=1500, stage_frac=0.5):
    """Wait until Next is ENABLED (upload/audience complete), then click."""
    deadline = time.time() + timeout_s
    last_print = 0
    while time.time() < deadline:
        if should_cancel and should_cancel():
            raise media.CancelledError("Upload cancelled.")
        try:
            btn = page.locator('button[aria-label="Next"], button:has-text("Next")').first
            if btn.is_visible() and btn.is_enabled():
                try:
                    btn.click(timeout=15000)
                except Exception:
                    page.evaluate("""() => {
                      const b = [...document.querySelectorAll('button')]
                        .find(x => (x.getAttribute('aria-label') || x.innerText || '').trim() === 'Next');
                      if (b) b.click();
                    }""")
                return
        except Exception:
            pass
        if progress_cb and time.time() - last_print > 30:
            last_print = time.time()
            m = re.search(r"Uploading\s+(\d+)%", _body_text(page))
            progress_cb(stage_frac, f"Uploading to YouTube… {m.group(0) if m else 'processing'}")
        page.wait_for_timeout(5000)
    raise YTError("Next button never became enabled (upload/audience incomplete?)")


def ensure_not_made_for_kids(page) -> bool:
    def checked_now() -> bool:
        try:
            return bool(page.evaluate("""() => {
              const els = [...document.querySelectorAll('tp-yt-paper-radio-button, [role="radio"]')];
              const el = els.find(x => /not made for kids/i.test(x.innerText || x.getAttribute('aria-label') || ''));
              if (!el) return false;
              return el.getAttribute('aria-checked') === 'true' || el.hasAttribute('checked') ||
                     el.classList.contains('checked') || !!(el.querySelector('input') && el.querySelector('input').checked);
            }"""))
        except Exception:
            return False
    if checked_now():
        return True
    for sel in ['tp-yt-paper-radio-button:has-text("No, not made for kids")',
                '[role="radio"][aria-label*="not made for kids" i]',
                'label:has-text("No, not made for kids")']:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                loc.first.scroll_into_view_if_needed(timeout=8000)
                loc.first.click(timeout=8000)
                page.wait_for_timeout(1200)
                if checked_now():
                    return True
        except Exception:
            continue
    try:
        page.evaluate("""() => {
          const els = [...document.querySelectorAll('tp-yt-paper-radio-button, [role="radio"], label')];
          const el = els.find(x => /No, it's not made for kids/i.test(x.innerText || x.getAttribute('aria-label') || ''));
          if (el) { el.scrollIntoView({block: 'center'}); el.click(); }
        }""")
        page.wait_for_timeout(1500)
    except Exception:
        pass
    return checked_now()


def _norm(s) -> str:
    return " ".join((s or "").replace(" ", " ").split())


def set_schedule(page, when: datetime) -> None:
    """Long-form: expand the Schedule section, set date/time, verify by read-back."""
    exp_date = when.strftime("%b ") + str(when.day) + when.strftime(", %Y")
    exp_time = when.strftime("%I:%M %p").lstrip("0")
    opened = page.evaluate("""() => {
      const els = [...document.querySelectorAll('div, button, [role="button"]')];
      const cands = els.filter(x => /Select a date to make your video public/i.test(x.innerText || '') && (x.innerText || '').length < 160);
      const el = cands[cands.length - 1];
      if (el) { el.scrollIntoView({block: 'center'}); el.click(); return true; }
      return false;
    }""")
    if opened:
        page.wait_for_timeout(2500)
    else:
        radio_clicked = page.evaluate("""() => {
          const els = [...document.querySelectorAll('tp-yt-paper-radio-button, [role="radio"], label')]
            .filter(x => (x.innerText || '').trim().startsWith('Schedule'))
            .sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
          const el = els[0];
          if (el) { el.scrollIntoView({block: 'center'}); el.click(); return true; }
          return false;
        }""")
        if radio_clicked:
            page.wait_for_timeout(2500)
        else:
            expander = first_visible(page, ['button[aria-label*="Click to expand"]', 'button:has-text("Click to expand")'], timeout_s=30)
            expander.click(timeout=10000)
            page.wait_for_timeout(2500)

    # Date button -> Select date dialog (scheduler-proven), if present
    date_clicked = page.evaluate("""() => {
      const b = [...document.querySelectorAll('button')]
        .find(x => /^[A-Z][a-z]{2} \\d{1,2}, \\d{4}$/.test((x.innerText || '').trim()) && x.offsetParent !== null);
      if (b) { b.scrollIntoView({block: 'center'}); b.click(); return true; }
      return false;
    }""")
    if date_clicked:
        page.wait_for_timeout(2500)
        date_box = first_visible(page, ['[role="dialog"]:has-text("Select date") input', '[role="dialog"] input'], timeout_s=30)
        date_box.click(timeout=8000)
        date_box.fill(when.strftime("%m/%d/%Y"))
        page.keyboard.press("Enter")
        page.wait_for_timeout(2500)

    # Time textbox (AM/PM value)
    time_box = None
    deadline = time.time() + 30
    while time.time() < deadline and time_box is None:
        try:
            cands = page.locator('[role="dialog"]:has-text("Visibility") input')
            for i in range(cands.count()):
                el = cands.nth(i)
                try:
                    if el.is_visible():
                        time_box = el; break
                except Exception:
                    continue
        except Exception:
            pass
        if time_box is None:
            page.wait_for_timeout(1000)
    if time_box is None:
        raise YTError("schedule time input not found")
    time_box.click(timeout=8000)
    time_box.fill(exp_time)
    page.keyboard.press("Tab")
    page.wait_for_timeout(1500)

    # Read-back: time value must match; date label (if a date button exists) must match
    try:
        time_val = time_box.input_value() or ""
    except Exception:
        time_val = ""
    date_label = page.evaluate("""() => {
      const b = [...document.querySelectorAll('button')]
        .find(x => /^[A-Z][a-z]{2} \\d{1,2}, \\d{4}$/.test((x.innerText || '').trim()));
      return b ? (b.innerText || '').trim() : null;
    }""") or ""
    if time_val.replace(" ", "").replace("\u202f", "") != exp_time.replace(" ", ""):
        raise YTError(f"schedule time mismatch: picker shows {time_val!r}, want {exp_time!r}")
    if date_label and _norm(date_label) != _norm(exp_date):
        raise YTError(f"schedule date mismatch: picker shows {date_label!r}, want {exp_date!r}")


def enable_premiere(page) -> bool:
    """Enable the scheduled-premiere checkbox (DIV[role=checkbox] 'Set as Premiere')."""
    clicked = page.evaluate("""() => {
      const els = [...document.querySelectorAll('[role="checkbox"], [role="switch"]')];
      const el = els.find(x => /set as premiere/i.test(x.innerText || x.getAttribute('aria-label') || '')
                               && !/instant/i.test(x.innerText || ''));
      if (!el) return false;
      el.scrollIntoView({block: 'center'});
      el.click();
      return true;
    }""")
    page.wait_for_timeout(2000)
    if not clicked:
        return False
    return bool(page.evaluate("""() => {
      const els = [...document.querySelectorAll('[role="checkbox"], [role="switch"]')];
      const el = els.find(x => /set as premiere/i.test(x.innerText || x.getAttribute('aria-label') || '')
                               && !/instant/i.test(x.innerText || ''));
      return el ? (el.getAttribute('aria-checked') === 'true' || el.checked === true || el.hasAttribute('checked')) : false;
    }"""))


def extract_video_id(page):
    m = re.search(r"(?:/video/|watch\?v=|shorts/|youtu\.be/)([\w-]{6,})", page.url or "")
    if m:
        return m.group(1)
    try:
        hrefs = page.evaluate("() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href)")
        for h in hrefs:
            m = re.search(r"(?:watch\?v=|shorts/|youtu\.be/)([\w-]{6,})", h or "")
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def upload_video(video_path: str | Path, title: str, description: str = "", tags: str = "",
                 premiere_at: datetime | None = None, public_now: bool = False,
                 headless: bool = True, publish: bool = True,
                 progress_cb: ProgressCb | None = None,
                 should_cancel: CancelCb | None = None,
                 shot_dir: Path | None = None) -> dict:
    """Upload `video_path` to YouTube Studio; schedule a Premiere or publish now."""
    video = Path(video_path)
    if not video.exists():
        raise YTError(f"video not found: {video}")
    scheduled = premiere_at is not None
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise YTError("Playwright is not available in this environment. "
                      "Run from source with Playwright + browsers installed (see README).") from e
    try:
        from lifestream_browser import launch_google_profile
    except Exception as e:
        raise YTError(f"Could not import browser launcher: {e}") from e

    def prog(frac, msg):
        if progress_cb:
            progress_cb(frac, msg)
        if should_cancel and should_cancel():
            raise media.CancelledError("YouTube upload cancelled.")

    with sync_playwright() as p:
        ctx = launch_google_profile(p, GOOGLE_PROFILE, headless=headless)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            prog(0.03, "Opening YouTube Studio…")
            page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=120000)
            page.wait_for_timeout(6000)
            if not studio_ready(page):
                _shot(page, shot_dir, "yt_not_logged_in.png")
                raise YTError("YouTube Studio is not signed in on the LifeStream profile. "
                              "Run lifestream_browser.py --no-headless once and sign in.")
            fi = page.locator('input[type="file"]')
            try:
                fi.first.wait_for(state="attached", timeout=8000)
            except Exception:
                page.get_by_role("button", name="Create").first.click(timeout=10000)
                page.wait_for_timeout(2000)
                page.get_by_role("menuitem", name="Upload videos").first.click(timeout=10000)
                page.wait_for_timeout(3000)
            file_input = page.locator('input[type="file"][accept*="video"], input[type="file"]').first
            file_input.wait_for(state="attached", timeout=60000)
            file_input.set_input_files(str(video))
            prog(0.10, "Upload started — filling details…")
            draft_id = None
            for _ in range(12):
                draft_id = extract_video_id(page)
                if draft_id:
                    break
                page.wait_for_timeout(2500)

            title_box = first_visible(page, ['[aria-label^="Add a title"]', 'textarea#title-textarea'], timeout_s=120)
            title_box.click(timeout=10000); title_box.fill(title[:100])
            desc_box = first_visible(page, ['[aria-label^="Tell viewers"]', 'textarea#description-textarea'], timeout_s=60)
            desc_box.click(timeout=10000); desc_box.fill(description or title)
            prog(0.22, "Title and description filled")

            if not ensure_not_made_for_kids(page):
                raise YTError("Could not verify 'not made for kids' audience choice.")
            prog(0.28, "Audience set (not made for kids)")

            if tags:
                try:
                    more = page.locator('button:has-text("Show more")')
                    if more.count() > 0 and more.first.is_visible():
                        more.first.click(timeout=8000); page.wait_for_timeout(2500)
                    tag_box = page.locator('input#tags, #tags input').first
                    if tag_box.count() > 0 and tag_box.is_visible():
                        tag_box.click(timeout=8000); tag_box.fill(tags)
                        page.keyboard.press("Tab"); page.keyboard.press("Escape")
                except Exception:
                    try: page.keyboard.press("Escape")
                    except Exception: pass
            _shot(page, shot_dir, "yt_details.png")

            prog(0.35, "Uploading video (long files take a few minutes)…")
            click_next(page, progress_cb, should_cancel, stage_frac=0.45)   # -> Video elements
            page.wait_for_timeout(2500)
            click_next(page, progress_cb, should_cancel, stage_frac=0.55)   # -> Checks
            prog(0.62, "Waiting for YouTube checks…")
            click_next(page, progress_cb, should_cancel, stage_frac=0.68)   # -> Visibility
            page.wait_for_timeout(4000)
            prog(0.75, "At Visibility step")
            _shot(page, shot_dir, "yt_visibility.png")

            premiere_enabled = False
            if scheduled:
                set_schedule(page, premiere_at)
                prog(0.82, f"Schedule set: {premiere_at.strftime('%Y-%m-%d %H:%M')}")
                page.wait_for_timeout(2500)
                premiere_enabled = enable_premiere(page)
                if not premiere_enabled:
                    _shot(page, shot_dir, "yt_premiere_toggle_missing.png")
                    raise YTError("Premiere toggle not found/enabled — stopped before scheduling (draft saved). "
                                  "Re-run headed (--no-headless) to set it manually if needed.")
                prog(0.87, "Premiere enabled")
                # Optional premiere setup panel (countdown theme/length)
                setup_btn = page.locator('button:has-text("Set up premiere")')
                if setup_btn.count() > 0 and setup_btn.first.is_visible():
                    try:
                        setup_btn.first.click(timeout=10000)
                        page.wait_for_timeout(3000)
                        for sel in ['[role="dialog"] button:has-text("Save")', '[role="dialog"] button:has-text("Done")', '[role="dialog"] button:has-text("Confirm")']:
                            loc = page.locator(sel)
                            if loc.count() > 0 and loc.first.is_visible() and loc.first.is_enabled():
                                loc.first.click(timeout=10000)
                                break
                        page.wait_for_timeout(2500)
                    except Exception:
                        pass
            elif public_now:
                for sel in ['tp-yt-paper-radio-button:has-text("Public")', 'label:has-text("Public")']:
                    try:
                        loc = page.locator(sel)
                        if loc.count() > 0:
                            loc.first.click(timeout=8000); break
                    except Exception:
                        continue
                page.wait_for_timeout(1000)

            # Wait for checks to finish (dialog-scoped), up to ~15 min
            deadline = time.time() + 900
            while time.time() < deadline:
                if should_cancel and should_cancel():
                    raise media.CancelledError("YouTube upload cancelled.")
                dt = _dialog_text(page).lower()
                if "checking" not in dt and "checks are taking longer" not in dt:
                    break
                prog(0.90, "Checks still running…")
                page.wait_for_timeout(10000)

            if not publish:
                _shot(page, shot_dir, "yt_stopped_at_visibility.png")
                return {"stopped_at_visibility": True, "video_id": draft_id,
                        "url": f"https://youtu.be/{draft_id}" if draft_id else None,
                        "premiere": premiere_enabled,
                        "scheduled_for": premiere_at.isoformat(timespec="minutes") if scheduled else None}

            prog(0.94, "Publishing/Scheduling…")
            _shot(page, shot_dir, "yt_before_final.png")
            final_label = "Schedule" if scheduled else "Publish"
            # Footer action button inside the wizard dialog (last matching visible)
            target = None
            cands = page.locator(f'[role="dialog"] button:has-text("{final_label}")')
            if cands.count() == 0:
                cands = page.locator(f'button:has-text("{final_label}")')
            for i in range(cands.count() - 1, -1, -1):
                if cands.nth(i).is_visible():
                    target = cands.nth(i); break
            if target is None:
                raise YTError(f"final '{final_label}' button not found")
            target.scroll_into_view_if_needed(timeout=10000)
            try:
                target.click(timeout=20000)
            except Exception:
                target.evaluate("e => e.click()")

            video_id = draft_id
            success = False
            deadline = time.time() + 240
            while time.time() < deadline:
                if should_cancel and should_cancel():
                    raise media.CancelledError("YouTube upload cancelled.")
                # Checks-pending warning dialog appears after Schedule click
                # when copyright/AI checks are still running — dismissing it
                # ("Got it") commits the schedule.
                dtxt = _dialog_text(page)
                if "still checking your content" in dtxt.lower():
                    got = page.locator('[role="dialog"] button:has-text("Got it")')
                    if got.count() > 0:
                        try:
                            got.first.click(timeout=8000)
                        except Exception:
                            got.first.evaluate("e => e.click()")
                        prog(0.96, "Acknowledged YouTube checks warning…")
                        page.wait_for_timeout(3000)
                        continue
                video_id = extract_video_id(page) or video_id
                txt = dtxt + _body_text(page)
                if video_id and ("scheduled" in txt.lower() or "will premiere" in txt.lower()
                                 or "video published" in txt.lower() or "your video is live" in txt.lower()):
                    success = True
                    break
                page.wait_for_timeout(3000)
            _shot(page, shot_dir, "yt_after_final.png")
            # Verification in Content list (also the fallback confirmation)
            verified = False
            try:
                page.goto(f"https://studio.youtube.com/channel/{CHANNEL_ID}/videos/upload?filter=VIDEO",
                          wait_until="domcontentloaded", timeout=120000)
                page.wait_for_timeout(10000)
                t = _body_text(page)
                i = t.lower().find(title.lower()[:40])
                if i >= 0:
                    ctx_txt = t[max(0, i - 250):i + 500].lower()
                    verified = ("scheduled" in ctx_txt or "premiere" in ctx_txt or "published" in ctx_txt)
                if not video_id:
                    video_id = extract_video_id(page)
            except Exception:
                pass
            _shot(page, shot_dir, "yt_content_verify.png")
            if not success and not verified:
                raise YTError("YouTube upload may not have completed: no scheduling confirmation detected. "
                              "Check YouTube Studio manually before retrying (avoid duplicates).")
            if not video_id:
                raise YTError("YouTube upload scheduled but no video link detected. "
                              "Check YouTube Studio manually before retrying (avoid duplicates).")
            prog(1.0, "YouTube upload complete.")
            return {"posted": True, "premiere": premiere_enabled,
                    "scheduled_for": premiere_at.isoformat(timespec="minutes") if scheduled else None,
                    "video_id": video_id, "url": f"https://www.youtube.com/watch?v={video_id}",
                    "title": title, "verified_in_content": verified}
        except media.CancelledError:
            raise
        except Exception:
            _shot(page, shot_dir, "yt_failed.png")
            raise
        finally:
            try:
                ctx.close()
            except Exception:
                pass
