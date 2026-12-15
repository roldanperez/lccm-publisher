"""Paths, settings and external-tool discovery for LCCM Publisher."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

APP_NAME = "Life in Christ Media Publisher"
APP_SHORT = "LCCM Publisher"

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent.parent

DATA_DIR = BASE_DIR / "data"
DOWNLOADS_DIR = DATA_DIR / "downloads"
THUMBNAILS_DIR = DATA_DIR / "thumbnails"
CACHE_DIR = DATA_DIR / "cache"
EXPORTS_DIR = DATA_DIR / "exports"
VIDEO_EXPORT_DIR = EXPORTS_DIR / "videos"
# Folder that is served over HTTP as the podcast feed (podcast.xml + episodes/)
PODCAST_DIR = DATA_DIR / "podcast_feed"
PODCAST_EPISODES_DIR = PODCAST_DIR / "episodes"
DB_PATH = DATA_DIR / "app.db"
SETTINGS_PATH = DATA_DIR / "settings.json"
FEED_FILENAME = "podcast.xml"


def _resource_root() -> Path:
    """Where bundled resources live (PyInstaller _MEIPASS when frozen)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return BASE_DIR


# Bundled third-party binaries (ffmpeg/ffprobe). Present in the one-file exe
# so the app runs on any Windows PC without extra installs; in source runs
# this folder is optional (system PATH is used instead).
TOOLS_DIR = _resource_root() / "tools"

DEFAULT_PAGE_URL = "https://www.facebook.com/LifeInChristSanPablo"

DEFAULT_SETTINGS: dict = {
    "page_url": DEFAULT_PAGE_URL,
    # Cookies: "none" | "chrome" | "edge" | "firefox" | "scheduler" | "file"
    # Default "scheduler" = the AI video scheduler's signed-in LifeStream
    # Playwright profile, so scanning works with zero setup on this PC.
    "cookie_source": "scheduler",
    "cookie_profile": "",  # e.g. "Profile 4" (Life in Christ church profile); blank = default profile
    "scan_days": 7,  # scans only videos from the last N days by default
    "auto_fetch_enabled": True,   # automatic background scan for new videos
    "auto_fetch_hours": 12,       # ...every 12 hours while the app runs (scan/discover only; downloads stay manual)
    "last_auto_fetch_at": "",     # ISO local datetime of the last automatic scan start
    "cookies_file": "",
    # AI video scheduler's LifeStream Playwright profile (signed-in FB cookies)
    "scheduler_mbs_profile": str(BASE_DIR.parent / "AI video scheduler" / "data" / "browser" / "mbs_profile"),
    # Podcast show settings (used in the RSS feed sent to Spotify)
    "podcast_title": "Life in Christ San Pablo",
    "podcast_author": "Life in Christ San Pablo",
    "podcast_description": "Preachings and messages from Life in Christ San Pablo.",
    "podcast_website": DEFAULT_PAGE_URL,
    "podcast_language": "en-PH",
    "podcast_category": "Religion & Spirituality",
    "podcast_subcategory": "Christianity",
    "podcast_image_url": "",
    "podcast_explicit": False,
    # Server / tunnel
    "server_port": 8765,       # podcast RSS feed server
    "web_port": 8766,          # web app UI server (localhost only)
    "auto_start_server": True,
    "public_base_url": "",  # filled in while a Cloudflare quick tunnel is running
    # Export defaults
    "accurate_trim": True,
    "loudnorm": True,
    "mp3_bitrate": "128k",
    "lifestream_url": "",
    # Transcription (Whisper) + auto titles
    "whisper_model": "small",       # tiny|base|small|medium|large-v3 (downloaded once to data/models)
    "transcribe_on_export": True,
    "llm_enabled": False,           # optional OpenAI-compatible LLM for title suggestions
    "llm_api_key": "",
    "llm_model": "gemini-2.5-flash",
    "llm_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
    "duckduckgo_enabled": True,     # free anonymous Duck.ai titles (default provider, no login/API)
    "claude_enabled": True,         # Claude chat titles (needs one-time sign-in in LifeStream profile)
    "claude_chat_url": "https://claude.ai/chat/new",
}


def ensure_dirs() -> None:
    for d in (DATA_DIR, DOWNLOADS_DIR, THUMBNAILS_DIR, CACHE_DIR,
              VIDEO_EXPORT_DIR, PODCAST_DIR, PODCAST_EPISODES_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load_settings() -> dict:
    ensure_dirs()
    settings = dict(DEFAULT_SETTINGS)
    if SETTINGS_PATH.exists():
        try:
            stored = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                settings.update(stored)
        except (OSError, ValueError):
            pass
    return settings


def save_settings(settings: dict) -> None:
    ensure_dirs()
    tmp = SETTINGS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(SETTINGS_PATH)


def find_tool(name: str) -> str | None:
    """Return path to ffmpeg/ffprobe/yt-dlp/cloudflared.

    Bundled tools (next to the exe's resources) win first, then PATH, then
    common install locations."""
    bundled = TOOLS_DIR / f"{name}.exe"
    if bundled.exists():
        return str(bundled)
    found = shutil.which(name)
    if found:
        return found
    candidates = []
    if name == "yt-dlp":
        candidates = [Path(sys.executable).parent / "yt-dlp.exe",
                      Path.home() / ".local" / "bin" / "yt-dlp.exe"]
    elif name == "cloudflared":
        candidates = [Path("C:/Program Files (x86)/cloudflared/cloudflared.exe"),
                      Path("C:/Program Files/cloudflared/cloudflared.exe")]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def tool_status() -> dict[str, bool]:
    return {
        "ffmpeg": bool(find_tool("ffmpeg")),
        "ffprobe": bool(find_tool("ffprobe")),
        "yt_dlp": bool(find_tool("yt-dlp") or _yt_dlp_module_available()),
        "cloudflared": bool(find_tool("cloudflared")),
    }


def _yt_dlp_module_available() -> bool:
    try:
        import yt_dlp  # noqa: F401
        return True
    except Exception:
        return False


def no_window_kwargs() -> dict:
    """Subprocess kwargs that hide console windows on Windows.

    The packaged exe is a windowed (no-console) process, so launching
    console tools (yt-dlp/ffmpeg/cloudflared) without CREATE_NO_WINDOW
    pops a visible terminal window for each. Use as
    ``subprocess.run(..., **config.no_window_kwargs())`` — output is
    still captured via pipes exactly as before."""
    if os.name == "nt":
        return {"creationflags": 0x08000000}  # CREATE_NO_WINDOW
    return {}


def sanitize_filename(name: str, fallback: str = "untitled", max_len: int = 90) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_. ") else "_" for ch in (name or ""))
    cleaned = " ".join(cleaned.split()).strip(" ._")
    return (cleaned[:max_len].strip() or fallback)
