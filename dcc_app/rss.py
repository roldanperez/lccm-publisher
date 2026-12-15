"""Podcast RSS feed generation (iTunes/Apple tags, Spotify-compatible).

Spotify for Podcasters has no upload API: it imports shows from an RSS feed.
This module builds podcast.xml served by the built-in HTTP server (optionally
through a free Cloudflare Tunnel), so each new MP3 export becomes a new
Spotify episode automatically once the feed URL is submitted.
"""
from __future__ import annotations

import datetime as _dt
import email.utils
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape, quoteattr

from . import config


def _rfc822(iso_value: str) -> str:
    try:
        dt = _dt.datetime.fromisoformat((iso_value or "").replace("Z", "+00:00"))
    except ValueError:
        dt = _dt.datetime.now(_dt.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return email.utils.format_datetime(dt.astimezone(_dt.timezone.utc))


def _itunes_duration(seconds: float) -> str:
    s = max(0, int(round(float(seconds or 0))))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def build_rss(episodes: list[dict], settings: dict, base_url: str) -> str:
    base_url = (base_url or "").rstrip("/")
    feed_url = f"{base_url}/{config.FEED_FILENAME}"
    logo = (settings.get("podcast_image_url") or "").strip()
    category = settings.get("podcast_category") or "Religion & Spirituality"
    subcategory = settings.get("podcast_subcategory") or ""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
        'xmlns:atom="http://www.w3.org/2005/Atom" xmlns:content="http://purl.org/rss/1.0/modules/content/">',
        "<channel>",
        f"<title>{escape(settings.get('podcast_title') or 'Podcast')}</title>",
        f"<link>{escape(settings.get('podcast_website') or base_url)}</link>",
        f'<atom:link href={quoteattr(feed_url)} rel="self" type="application/rss+xml" />',
        f"<description>{escape(settings.get('podcast_description') or '')}</description>",
        f"<language>{escape(settings.get('podcast_language') or 'en')}</language>",
        f"<itunes:author>{escape(settings.get('podcast_author') or '')}</itunes:author>",
        f"<itunes:explicit>{'yes' if settings.get('podcast_explicit') else 'no'}</itunes:explicit>",
    ]
    if logo:
        lines.append(f"<itunes:image href={quoteattr(logo)} />")
        lines.append(f"<image><url>{escape(logo)}</url><title>{escape(settings.get('podcast_title') or '')}</title>"
                     f"<link>{escape(settings.get('podcast_website') or base_url)}</link></image>")
    if subcategory:
        lines.append(f'<itunes:category text={quoteattr(category)}>'
                     f'<itunes:category text={quoteattr(subcategory)} /></itunes:category>')
    else:
        lines.append(f"<itunes:category text={quoteattr(category)} />")
    # Newest first.
    ordered = sorted(episodes, key=lambda e: e.get("pub_date", ""), reverse=True)
    for ep in ordered:
        filename = ep.get("video_filename") or ep.get("mp3_filename") or ""
        if not filename:
            continue
        enclosure_url = f"{base_url}/episodes/{quote(filename)}"
        desc = ep.get("description") or ep.get("title") or ""
        lines.append("  <item>")
        lines.append(f"    <title>{escape(ep.get('title') or '')}</title>")
        lines.append(f"    <description>{escape(desc)}</description>")
        lines.append(f"    <content:encoded><![CDATA[{desc}]]></content:encoded>")
        lines.append(f"    <guid isPermaLink=\"false\">{escape(ep.get('guid') or '')}</guid>")
        lines.append(f"    <pubDate>{_rfc822(ep.get('pub_date') or '')}</pubDate>")
        lines.append(f"    <itunes:duration>{_itunes_duration(float(ep.get('duration_seconds') or 0))}</itunes:duration>")
        if int(ep.get("episode_number") or 0) > 0:
            lines.append(f"    <itunes:episode>{int(ep['episode_number'])}</itunes:episode>")
        lines.append(f"    <itunes:explicit>{'yes' if ep.get('explicit') else 'no'}</itunes:explicit>")
        mime = "video/mp4" if filename.lower().endswith(".mp4") else "audio/mpeg"
        lines.append(f'    <enclosure url={quoteattr(enclosure_url)} length="{int(ep.get("file_size") or 0)}" type="{mime}" />')
        lines.append("  </item>")
    lines.append("</channel>")
    lines.append("</rss>")
    return "\n".join(lines) + "\n"


def write_feed(episodes: list[dict], settings: dict, base_url: str,
               feed_path: Path | None = None) -> Path:
    config.ensure_dirs()
    path = Path(feed_path) if feed_path else (config.PODCAST_DIR / config.FEED_FILENAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build_rss(episodes, settings, base_url), encoding="utf-8")
    return path


def effective_base_url(settings: dict) -> str:
    public = (settings.get("public_base_url") or "").strip().rstrip("/")
    if public:
        return public
    return f"http://localhost:{int(settings.get('server_port') or 8765)}"
