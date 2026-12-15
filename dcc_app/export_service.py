"""Trim & export: trimmed MP4 for Lifestream/YouTube + podcast MP3 episode.

Shared by the web app (and usable from any front-end). Progress is reported
through a (fraction 0..1, message) callback; cancellation via should_cancel.
"""
from __future__ import annotations

import datetime as _dt
import uuid
from pathlib import Path
from typing import Callable

from . import config, media, titles as titles_module
from . import transcription as transcription_module
from .db import Database


def build_youtube_pack(p: dict) -> str:
    return (
        "YOUTUBE / LIFESTREAM UPLOAD PACK\n"
        "================================\n\n"
        f"SUGGESTED TITLE\n{p['title']}\n\n"
        f"DESCRIPTION\n{p['description']}\n\n"
        f"TAGS\n{p['tags']}\n\n"
        f"Source (Facebook): {p.get('source_url', '')}\n"
        f"Trimmed segment: {media.format_time(p['in_point'])} - {media.format_time(p['out_point'])}\n\n"
        "Steps: open Lifestream (or youtube.com/upload), upload the .mp4 next to this file,\n"
        "then paste the title, description and tags above.\n"
    )


def build_export_summary(summary: dict) -> str:
    lines = ["Export complete:"]
    if summary.get("video_path"):
        lines.append(f"  Video (Lifestream/YouTube): {summary['video_path']}")
    if summary.get("pack_path"):
        lines.append(f"  YouTube title/description pack: {summary['pack_path']}")
    media_path = summary.get("media_path") or summary.get("mp3_path")
    if media_path:
        kind = "Podcast video" if summary.get("media_type") == "video" else "Podcast MP3"
        lines.append(f"  {kind} (added to RSS feed): {media_path}")
    if summary.get("transcript_txt"):
        lines.append(f"  Transcript: {summary['transcript_txt']}")
    if summary.get("titles"):
        lines.append("  Suggested titles: " + " | ".join(summary["titles"][:3]))
    return "\n".join(lines)


def do_trim(p: dict,
            progress_cb: Callable[[float, str], None] | None = None,
            should_cancel: Callable[[], bool] | None = None) -> dict:
    """Step 1, kept separate from Export: render the trimmed MP4 and,
    when p["transcribe"] is set, transcribe it and generate suggested
    titles + description from the transcript.

    No episode record is created and nothing is published. The trimmed
    file waits in the podcast episodes folder; Export (step 2) turns it
    into an episode using whatever title is current at that time, so the
    title picked/generated here is settled before publishing (step 3,
    Podcast page).
    """
    start, end = float(p["in_point"]), float(p["out_point"])
    title_safe = config.sanitize_filename(
        str(p.get("title") or f"video_{p.get('video_id') or 'trim'}"))
    config.ensure_dirs()
    dst = media.choose_unique_path(config.PODCAST_EPISODES_DIR / f"{title_safe}.mp4")
    # Re-trimming replaces the previous un-exported trim file (guarded to
    # the episodes folder) so large renders don't pile up orphaned.
    replace = str(p.get("replace_path") or "")
    if replace:
        rp = Path(replace)
        try:
            if rp.resolve().parent == config.PODCAST_EPISODES_DIR.resolve() and rp.name != dst.name:
                rp.unlink(missing_ok=True)
        except OSError:
            pass

    want_tx = bool(p.get("transcribe"))
    split = 0.5 if want_tx else 1.0

    def tcb(frac, msg):
        if progress_cb:
            progress_cb(frac * split, msg)

    if progress_cb:
        progress_cb(0.0, "Trimming selected range…")
    media.trim_video(p["source_path"], dst, start, end,
                     accurate=bool(p.get("accurate", True)), title=str(p.get("title") or ""),
                     progress_cb=tcb, should_cancel=should_cancel)
    result = {"trimmed_path": str(dst), "filename": dst.name,
              "duration_seconds": float(end - start), "file_size": dst.stat().st_size,
              "in_point": start, "out_point": end,
              "video_id": int(p.get("video_id") or 0),
              "transcript_txt": "", "transcript_srt": "", "titles": [],
              "title_source": "", "ai_title": "", "ai_description": ""}

    if want_tx:
        def xcb(frac, msg):
            if progress_cb:
                progress_cb(split + frac * (1.0 - split), msg)

        tx = transcription_module.transcribe_file(
            dst, model_size=str(p.get("whisper_model") or "small"),
            progress_cb=xcb, should_cancel=should_cancel)
        files = transcription_module.write_transcript_files(tx, dst.with_suffix(""))
        result["transcript_txt"] = files["txt"]
        result["transcript_srt"] = files["srt"]
        suggested = titles_module.suggest_titles(
            tx.get("text", ""), p.get("llm") or {},
            progress_cb=(lambda f, m: progress_cb(0.99, m)) if progress_cb else None,
            should_cancel=should_cancel)
        result["titles"] = suggested.get("titles", [])
        result["title_source"] = suggested.get("source", "")
        result["transcript_language"] = tx.get("language", "")
        if suggested.get("ai_title"):
            result["ai_title"] = suggested["ai_title"]
            result["ai_description"] = suggested.get("ai_description", "")
            result["claude_title"] = suggested["ai_title"]
            result["claude_description"] = suggested.get("ai_description", "")
    return result


def do_export(db: Database, p: dict,
              progress_cb: Callable[[float, str], None] | None = None,
              should_cancel: Callable[[], bool] | None = None) -> dict:
    """Run the export described by p (keys mirror the web API payload)."""
    start, end = float(p["in_point"]), float(p["out_point"])
    title_safe = config.sanitize_filename(p["title"])
    summary: dict = {"video_path": "", "mp3_path": "", "media_path": "", "media_type": "audio",
                     "pack_path": "", "episode": None,
                     "transcript_txt": "", "transcript_srt": "", "titles": [], "title_source": ""}
    want_video = bool(p.get("want_video", True))
    want_audio = bool(p.get("want_audio", True))
    media_type = str(p.get("media_type") or "audio").lower()
    if media_type not in ("audio", "video"):
        media_type = "audio"
    want_transcribe = bool(p.get("transcribe"))
    span_each = 1.0 / max(1, int(want_video) + int(want_audio) + int(want_transcribe))
    made_video = False
    offset = 0.0

    if want_video:
        dst = media.choose_unique_path(config.VIDEO_EXPORT_DIR / f"{title_safe}.mp4")

        def vcb(frac, msg, _o=offset):
            if progress_cb:
                progress_cb(_o + frac * span_each, msg)

        media.trim_video(p["source_path"], dst, start, end, accurate=bool(p.get("accurate", True)),
                         title=p["title"], progress_cb=vcb, should_cancel=should_cancel)
        summary["video_path"] = str(dst)
        pack = dst.with_suffix(".txt")
        pack.write_text(build_youtube_pack(p), encoding="utf-8")
        summary["pack_path"] = str(pack)
        made_video = True
        offset += span_each

    if want_audio:
        def acb(frac, msg, _o=offset):
            if progress_cb:
                progress_cb(_o + frac * span_each, msg)

        if media_type == "video":
            # Spotify accepts video podcasts (MP4/H.264/AAC) — one trimmed
            # video file serves as the episode; no separate MP3 needed.
            pre = Path(p["pretrimmed_path"]) if p.get("pretrimmed_path") else None
            if pre is not None and pre.exists():
                # Separate Trim step already rendered this exact file.
                dst_media = pre
            else:
                dst_media = media.choose_unique_path(config.PODCAST_EPISODES_DIR / f"{title_safe}.mp4")
                media.trim_video(p["source_path"], dst_media, start, end,
                                 accurate=bool(p.get("accurate", True)), title=p["title"],
                                 progress_cb=acb, should_cancel=should_cancel)
            summary["media_path"] = str(dst_media)
            summary["media_type"] = "video"
            ep = {
                "video_id": int(p.get("video_id") or 0),
                "title": p["title"],
                "description": p.get("description", ""),
                "episode_number": int(p.get("episode_number") or 0),
                "explicit": bool(p.get("explicit")),
                "guid": str(uuid.uuid4()),
                "mp3_filename": "",
                "mp4_filename": dst_media.name,
                "video_filename": dst_media.name,
                "media_type": "video",
                "duration_seconds": float(end - start),
                "file_size": dst_media.stat().st_size,
                "in_point": start, "out_point": end,
                "pub_date": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            }
        else:
            dst_mp3 = media.choose_unique_path(config.PODCAST_EPISODES_DIR / f"{title_safe}.mp3")
            media.export_audio_mp3(p["source_path"], dst_mp3, start, end,
                                   bitrate=str(p.get("bitrate", "128k")),
                                   loudnorm=bool(p.get("loudnorm", True)),
                                   title=p["title"], artist=str(p.get("artist", "")),
                                   progress_cb=acb, should_cancel=should_cancel)
            summary["mp3_path"] = str(dst_mp3)
            summary["media_path"] = str(dst_mp3)
            summary["media_type"] = "audio"
            ep = {
                "video_id": int(p.get("video_id") or 0),
                "title": p["title"],
                "description": p.get("description", ""),
                "episode_number": int(p.get("episode_number") or 0),
                "explicit": bool(p.get("explicit")),
                "guid": str(uuid.uuid4()),
                "mp3_filename": dst_mp3.name,
                "mp4_filename": Path(summary["video_path"]).name if made_video else "",
                "video_filename": "",
                "media_type": "audio",
                "duration_seconds": float(end - start),
                "file_size": dst_mp3.stat().st_size,
                "in_point": start, "out_point": end,
                "pub_date": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            }
        ep["id"] = db.add_episode(ep)
        summary["episode"] = ep
        offset += span_each

    if want_transcribe:
        # Transcribe the exported MP3, or a temporary segment render when
        # no MP3 was exported. Then suggest titles from the transcript.
        tmp_path: Path | None = None
        base_for_transcript: Path
        if want_audio and (summary.get("media_path") or summary.get("mp3_path")):
            audio_for_tx = Path(summary.get("media_path") or summary.get("mp3_path"))
            base_for_transcript = audio_for_tx.with_suffix("")
        else:
            config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp_path = config.CACHE_DIR / f"tx_{title_safe}.mp3"

            def tcb(frac, msg, _o=offset):
                if progress_cb:
                    progress_cb(_o + frac * span_each * 0.3, msg)

            media.export_audio_mp3(p["source_path"], tmp_path, start, end,
                                   bitrate="128k", loudnorm=False,
                                   progress_cb=tcb, should_cancel=should_cancel)
            audio_for_tx = tmp_path
            base_for_transcript = config.VIDEO_EXPORT_DIR / title_safe

        def xcb(frac, msg, _o=offset):
            if progress_cb:
                # transcription occupies the remainder of this step's span
                progress_cb(_o + frac * span_each, msg)

        result = transcription_module.transcribe_file(
            audio_for_tx, model_size=str(p.get("whisper_model") or "small"),
            progress_cb=xcb, should_cancel=should_cancel)
        files = transcription_module.write_transcript_files(result, base_for_transcript)
        summary["transcript_txt"] = files["txt"]
        summary["transcript_srt"] = files["srt"]
        suggested = titles_module.suggest_titles(
            result.get("text", ""), p.get("llm") or {},
            progress_cb=(lambda f, m: progress_cb(offset + span_each * 0.99, m)) if progress_cb else None,
            should_cancel=should_cancel)
        summary["titles"] = suggested.get("titles", [])
        summary["title_source"] = suggested.get("source", "")
        summary["transcript_language"] = result.get("language", "")
        if suggested.get("ai_title"):
            summary["ai_title"] = suggested["ai_title"]
            summary["ai_description"] = suggested.get("ai_description", "")
            summary["claude_title"] = suggested["ai_title"]
            summary["claude_description"] = suggested.get("ai_description", "")
            # NOTE: do not overwrite the episode title here. Title
            # selection comes first — the user picks a suggestion in
            # the UI (POST /api/episodes/<id>/metadata) before the
            # episode is published from the Podcast page.
        offset += span_each
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    # Publishing is deliberately not done here: title selection/export
    # happens on Review & Trim, then the user publishes per episode from
    # the Podcast page (POST /api/episodes/<id>/spotify-publish).

    if made_video and p.get("video_id"):
        db.mark_trimmed(int(p["video_id"]))
    if progress_cb:
        progress_cb(1.0, "Export complete.")
    return summary
