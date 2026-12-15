"""Generate episode title + description via a Claude.ai chat (Playwright).

Uses the AI video scheduler's signed-in Google profile
(``data/browser/tiktok_profile``) — sign in to Claude once in that profile
(``python claude_titles.py --login``, headed), then title generation runs
headless: it sends the transcript to the configured Claude chat and reads
back a structured TITLE / DESCRIPTION response.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Callable

ProgressCb = Callable[[float, str], None]

DEFAULT_CHAT_URL = "https://claude.ai/chat/new"
SCHEDULER_ROOT = Path(os.environ.get("LCCM_SCHEDULER_ROOT", Path(__file__).resolve().parents[2] / "AI video scheduler"))
GOOGLE_PROFILE = SCHEDULER_ROOT / "data" / "browser" / "tiktok_profile"


class ClaudeError(RuntimeError):
    pass


class ClaudeLoginRequired(ClaudeError):
    pass


def build_prompt(transcript: str) -> str:
    text = (transcript or "").strip()
    if len(text) > 24000:
        excerpt = (text[:9000] + "\n[... middle omitted ...]\n" +
                   text[len(text) // 2:len(text) // 2 + 6000] +
                   "\n[... beginning of ending ...]\n" + text[-9000:])
    else:
        excerpt = text
    return (
        "You are helping publish a preaching podcast episode for Life in Christ San Pablo (LCCM).\n"
        "Based ONLY on the transcript below, reply in exactly this format and nothing else:\n\n"
        "TITLE: <one clear episode title, at most 70 characters, no clickbait; include the main scripture reference if central>\n"
        "DESCRIPTION: <2-4 short paragraphs describing this preaching only: scripture passages, main points, an encouragement to listeners. Plain text, no markdown headings. End with 3-5 relevant hashtags.>\n\n"
        f"TRANSCRIPT:\n{excerpt}"
    )


def parse_response(text: str) -> dict | None:
    """Extract the last TITLE:/DESCRIPTION: block from chat text."""
    if not text:
        return None
    matches = list(re.finditer(
        r"TITLE:\s*(.+?)\s*\n\s*DESCRIPTION:\s*(.+?)(?=\nTITLE:|\Z)",
        text, re.DOTALL | re.IGNORECASE))
    if not matches:
        return None
    m = matches[-1]
    title = re.sub(r"\s+", " ", m.group(1)).strip(" -*\"'")
    desc = m.group(2).strip()
    # Trim trailing UI chrome that can leak into innerText captures
    desc = re.split(r"\n(?:Copy|Retry|Claude can make mistakes)", desc)[0].strip()
    if not title or len(title) > 160:
        return None
    return {"title": title, "description": desc}


def _chat_input(page):
    for sel in ['div[data-testid="composer-text-input"] div[contenteditable="true"]',
                'div[contenteditable="true"][data-placeholder]',
                'div[contenteditable="true"]']:
        try:
            loc = page.locator(sel)
            for i in range(loc.count() - 1, -1, -1):
                if loc.nth(i).is_visible():
                    return loc.nth(i)
        except Exception:
            continue
    return None


def _is_login_wall(page) -> bool:
    url = (page.url or "").lower()
    if "login" in url or "auth" in url:
        return True
    try:
        if page.locator('input[type="password"]').count() > 0:
            return True
    except Exception:
        pass
    return False


def _body_text(page) -> str:
    try:
        return page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        return ""


def wait_for_login(chat_url: str = DEFAULT_CHAT_URL, profile_path: Path | None = None,
                   timeout_s: int = 600, progress_cb: ProgressCb | None = None) -> bool:
    """Headed helper: open the chat and wait until Claude is signed in."""
    try:
        from playwright.sync_api import sync_playwright
        from lifestream_browser import launch_google_profile
    except Exception as e:
        raise ClaudeError(f"Playwright unavailable: {e}") from e
    profile = Path(profile_path or GOOGLE_PROFILE)
    with sync_playwright() as p:
        ctx = launch_google_profile(p, profile, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(chat_url, wait_until="domcontentloaded", timeout=120000)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if not _is_login_wall(page) and _chat_input(page) is not None:
                ctx.close()
                return True
            if progress_cb:
                progress_cb(0.5, "Waiting for Claude sign-in in the open window…")
            page.wait_for_timeout(4000)
        ctx.close()
    return False


def get_claude_titles(transcript: str, chat_url: str = DEFAULT_CHAT_URL,
                      profile_path: Path | None = None, headless: bool = True,
                      progress_cb: ProgressCb | None = None,
                      should_cancel: Callable[[], bool] | None = None,
                      timeout_s: int = 600) -> dict:
    """Send transcript to the Claude chat; return {title, description}."""
    if not (transcript or "").strip():
        raise ClaudeError("empty transcript")
    try:
        from playwright.sync_api import sync_playwright
        from lifestream_browser import launch_google_profile
    except Exception as e:
        raise ClaudeError(f"Playwright unavailable: {e}") from e
    profile = Path(profile_path or GOOGLE_PROFILE)

    def prog(frac, msg):
        if progress_cb:
            progress_cb(frac, msg)
        if should_cancel and should_cancel():
            from . import media
            raise media.CancelledError("Claude title generation cancelled.")

    with sync_playwright() as p:
        ctx = launch_google_profile(p, profile, headless=headless)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            prog(0.05, "Opening Claude chat…")
            page.goto(chat_url or DEFAULT_CHAT_URL, wait_until="domcontentloaded", timeout=120000)
            page.wait_for_timeout(8000)
            if _is_login_wall(page) or _chat_input(page) is None:
                raise ClaudeLoginRequired(
                    "Claude sign-in required in the LifeStream profile. Run once, headed: "
                    "python claude_titles.py --login — then retry.")
            box = _chat_input(page)
            box.click(timeout=15000)
            page.keyboard.insert_text(build_prompt(transcript))
            page.wait_for_timeout(1200)
            prog(0.15, "Sending transcript to Claude…")
            sent = False
            for sel in ['button[aria-label*="Send message" i]', 'button[aria-label*="Send" i]']:
                try:
                    loc = page.locator(sel)
                    if loc.count() > 0 and loc.first.is_visible():
                        loc.first.click(timeout=8000)
                        sent = True
                        break
                except Exception:
                    continue
            if not sent:
                page.keyboard.press("Enter")
            # Poll until response stabilizes (no Stop button + stable text)
            deadline = time.time() + timeout_s
            last_sig = None
            stable = 0
            result = None
            while time.time() < deadline:
                if should_cancel and should_cancel():
                    from . import media
                    raise media.CancelledError("Claude title generation cancelled.")
                page.wait_for_timeout(4000)
                full = _body_text(page)
                parsed = parse_response(full)
                generating = False
                try:
                    generating = page.locator('button[aria-label*="Stop" i]').count() > 0
                except Exception:
                    generating = False
                if parsed:
                    sig = (parsed["title"], len(parsed["description"]))
                    if sig == last_sig and not generating:
                        stable += 1
                    else:
                        stable = 0
                    last_sig = sig
                    result = parsed
                    prog(0.15 + 0.8 * min(1.0, stable / 2), "Claude is writing title + description…")
                    if stable >= 2:
                        break
                else:
                    prog(0.2, "Waiting for Claude response…")
            if not result:
                raise ClaudeError("No TITLE/DESCRIPTION response detected from Claude within the time limit.")
            prog(1.0, "Claude title + description ready.")
            return result
        finally:
            try:
                ctx.close()
            except Exception:
                pass
