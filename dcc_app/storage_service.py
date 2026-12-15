"""Storage management: scheduled file deletions + usage summary.

Rules (owner-set):
- A downloaded Fetch video that is cleared/removed from the library has
  its local file scheduled for deletion 2 days later.
- A podcast episode published to Spotify has its local media file
  scheduled for deletion 3 days after publishing (the episode stays
  Published on Spotify; only the local copy is purged).

Deletions are rows in pending_deletions; sweep() (run at startup and
throttled from the web app) schedules newly-published episodes and
executes anything due. All unlink operations are guarded to paths
inside DATA_DIR.
"""
from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path

from . import config
from .db import Database

VIDEO_DELETE_GRACE_DAYS = 2
EPISODE_PURGE_AFTER_PUBLISH_DAYS = 3


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse_dt(value: str) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def _guarded(path: Path) -> Path | None:
    """Resolved path if it stays inside DATA_DIR, else None."""
    try:
        resolved = path.resolve()
        resolved.relative_to(config.DATA_DIR.resolve())
    except Exception:
        return None
    return resolved


def schedule_video_deletion(db: Database, video: dict) -> dict | None:
    """Schedule a cleared downloaded video's file for deletion in 2 days."""
    local_path = str(video.get("local_path") or "")
    if not local_path:
        return None
    due = datetime.now() + timedelta(days=VIDEO_DELETE_GRACE_DAYS)
    pending_id = db.schedule_deletion(
        local_path, "video_file", int(video.get("id") or 0),
        str(video.get("title") or Path(local_path).name), _iso(due))
    return {"id": pending_id, "due_at": _iso(due), "path": local_path}


def ensure_published_episode_schedules(db: Database) -> int:
    """Insert pending purges for published episodes not yet scheduled."""
    added = 0
    for ep in db.list_episodes():
        if (ep.get("spotify_status") or "") != "published":
            continue
        if ep.get("file_deleted_at"):
            continue
        published_at = _parse_dt(str(ep.get("spotify_published_at") or ""))
        if published_at is None:
            continue
        if not (ep.get("spotify_url") or ""):
            # No recorded Spotify link = publish was never verified on
            # Spotify's side; don't auto-purge the only local copy.
            continue
        filename = ep.get("video_filename") or ep.get("mp3_filename") or ""
        if not filename:
            continue
        media_path = config.PODCAST_EPISODES_DIR / filename
        if not media_path.exists():
            continue
        if db.has_pending_deletion("episode_media", int(ep["id"])):
            continue
        due = published_at + timedelta(days=EPISODE_PURGE_AFTER_PUBLISH_DAYS)
        db.schedule_deletion(str(media_path), "episode_media", int(ep["id"]),
                             str(ep.get("title") or filename), _iso(due))
        added += 1
    return added


def _delete_file(path: Path) -> bool:
    guarded = _guarded(path)
    if guarded is None:
        return False
    try:
        if guarded.is_file() or guarded.exists():
            guarded.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def _purge_blocked(db: Database, row: dict) -> bool:
    """True when deleting now could break something still in use."""
    kind = row.get("kind") or ""
    ref_id = int(row.get("ref_id") or 0)
    name = Path(row["path"]).name
    if kind == "episode_media" and ref_id:
        for ep in db.list_episodes():
            if int(ep["id"]) == ref_id or ep.get("file_deleted_at"):
                continue
            if (ep.get("video_filename") or ep.get("mp3_filename") or "") == name:
                return True  # another live episode shares this file
    if kind == "video_file" and ref_id:
        for slot in db.list_premiere_slots():
            if int(slot.get("video_id") or 0) == ref_id and slot.get("status") == "uploading":
                return True  # a Premiere upload is still reading this file
        for v in db.list_videos():
            if int(v["id"]) != ref_id and (v.get("local_path") or "") == row["path"]:
                return True  # another library row points at the same file
    return False


def sweep(db: Database, regenerate_feed_cb=None) -> dict:
    """Schedule newly published episodes, then delete everything due.

    Blocked rows (file in use / shared / upload running) stay pending and
    are retried on the next sweep. Transcript sidecars are kept — they
    are tiny and are the only transcript copy.
    """
    scheduled = ensure_published_episode_schedules(db)
    now = datetime.now()
    purged: list[dict] = []
    feed_dirty = False
    for row in db.due_pending_deletions(_iso(now)):
        if _purge_blocked(db, row):
            continue
        path = Path(row["path"])
        _delete_file(path)
        if path.exists():
            continue  # locked/in use (Windows) — retry next sweep
        if row.get("kind") == "episode_media":
            if int(row.get("ref_id") or 0):
                db.mark_episode_file_deleted(int(row["ref_id"]), _iso(now))
            feed_dirty = True
        db.delete_pending(int(row["id"]))
        purged.append({"id": row["id"], "kind": row.get("kind"),
                       "label": row.get("label"), "path": row["path"]})
    if feed_dirty and regenerate_feed_cb is not None:
        try:
            regenerate_feed_cb()
        except Exception:
            pass
    return {"scheduled": scheduled, "purged": purged}


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for p in path.rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return total


def storage_summary(db: Database) -> dict:
    config.ensure_dirs()
    areas: dict[str, int] = {}
    total = 0
    for child in config.DATA_DIR.iterdir():
        size = _dir_size(child) if child.is_dir() else _safe_size(child)
        name = child.name if child.is_dir() else "(root files)"
        areas[name] = areas.get(name, 0) + size
        total += size
    try:
        usage = shutil.disk_usage(config.DATA_DIR)
        free_bytes, disk_total = usage.free, usage.total
    except OSError:
        free_bytes, disk_total = 0, 0
    pending = []
    for row in db.list_pending_deletions():
        p = Path(row["path"])
        pending.append({
            "id": row["id"], "kind": row.get("kind"), "ref_id": row.get("ref_id"),
            "label": row.get("label"), "name": p.name, "due_at": row.get("due_at"),
            "size_bytes": _safe_size(p) if p.exists() else 0,
        })
    return {
        "total_bytes": total,
        "areas": areas,
        "free_bytes": free_bytes,
        "disk_total_bytes": disk_total,
        "pending": pending,
        "rules": {
            "video_file_days": VIDEO_DELETE_GRACE_DAYS,
            "episode_media_days": EPISODE_PURGE_AFTER_PUBLISH_DAYS,
        },
    }


def _safe_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0
