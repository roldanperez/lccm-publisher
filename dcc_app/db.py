"""SQLite storage for discovered/downloaded videos and podcast episodes."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL UNIQUE,
    fb_id TEXT DEFAULT '',
    title TEXT DEFAULT '',
    duration_seconds REAL DEFAULT 0,
    upload_date TEXT DEFAULT '',
    thumbnail_url TEXT DEFAULT '',
    description TEXT DEFAULT '',
    local_path TEXT DEFAULT '',
    file_size INTEGER DEFAULT 0,
    status TEXT DEFAULT 'discovered',   -- discovered | downloaded | trimmed
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id INTEGER DEFAULT 0,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    episode_number INTEGER DEFAULT 0,
    explicit INTEGER DEFAULT 0,
    guid TEXT NOT NULL UNIQUE,
    mp3_filename TEXT NOT NULL DEFAULT '',
    mp4_filename TEXT DEFAULT '',
    video_filename TEXT DEFAULT '',
    media_type TEXT DEFAULT 'audio',
    spotify_status TEXT DEFAULT '',          -- '' | publishing | published | scheduled | draft | failed
    spotify_url TEXT DEFAULT '',
    spotify_published_at TEXT DEFAULT '',
    file_deleted_at TEXT DEFAULT '',         -- when the local media file was purged after publishing
    duration_seconds REAL DEFAULT 0,
    file_size INTEGER DEFAULT 0,
    in_point REAL DEFAULT 0,
    out_point REAL DEFAULT 0,
    pub_date TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    FOREIGN KEY (video_id) REFERENCES videos(id)
);
CREATE TABLE IF NOT EXISTS premiere_slots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id INTEGER DEFAULT 0,
    youtube_video_id TEXT DEFAULT '',
    premiere_at TEXT NOT NULL UNIQUE,
    status TEXT DEFAULT 'uploading',    -- uploading | scheduled | published | draft | failed
    title TEXT DEFAULT '',
    local_path TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS pending_deletions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    kind TEXT DEFAULT '',        -- video_file | episode_media
    ref_id INTEGER DEFAULT 0,    -- videos.id or episodes.id at scheduling time
    label TEXT DEFAULT '',
    due_at TEXT NOT NULL,        -- local ISO datetime (seconds); lexicographic compare works
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_pending_due ON pending_deletions(due_at);
"""


class Database:
    def __init__(self, path: Path | None = None):
        config.ensure_dirs()
        self.path = Path(path) if path else config.DB_PATH
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            # Migrate pre-existing DBs: add any missing premiere_slots columns.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(premiere_slots)").fetchall()}
            for col, decl in (("status", "TEXT DEFAULT 'uploading'"), ("title", "TEXT DEFAULT ''"),
                              ("local_path", "TEXT DEFAULT ''"), ("updated_at", "TEXT DEFAULT ''")):
                if col not in cols:
                    conn.execute(f"ALTER TABLE premiere_slots ADD COLUMN {col} {decl}")
            # Migrate pre-existing DBs: episode video/media columns.
            ecols = {r[1] for r in conn.execute("PRAGMA table_info(episodes)").fetchall()}
            for col, decl in (("video_filename", "TEXT DEFAULT ''"), ("media_type", "TEXT DEFAULT 'audio'"),
                              ("spotify_status", "TEXT DEFAULT ''"), ("spotify_url", "TEXT DEFAULT ''"),
                              ("spotify_published_at", "TEXT DEFAULT ''"), ("file_deleted_at", "TEXT DEFAULT ''")):
                if col not in ecols:
                    conn.execute(f"ALTER TABLE episodes ADD COLUMN {col} {decl}")
        # Self-heal: slots stuck in 'uploading' (app/job interrupted) older
        # than 30 minutes become 'failed' so their 7 PM slot frees up.
        self.mark_stale_uploading_failed()

    def fail_orphaned_uploading_slots(self) -> int:
        """On app startup no upload jobs are running (they live in-process),
        so any 'uploading' slot is orphaned — mark them failed (retryable)."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """UPDATE premiere_slots SET status = 'failed', updated_at = datetime('now')
                   WHERE status = 'uploading'""")
            return cur.rowcount

    def mark_stale_uploading_failed(self, minutes: int = 30) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """UPDATE premiere_slots SET status = 'failed', updated_at = datetime('now')
                   WHERE status = 'uploading' AND updated_at != ''
                     AND updated_at < datetime('now', ?)""",
                (f"-{int(minutes)} minutes",))

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ---------------------------------------------------------------- videos
    def upsert_video(self, v: dict) -> int:
        url = (v.get("url") or "").strip()
        if not url:
            return 0
        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT id, local_path FROM videos WHERE url = ?", (url,)).fetchone()
            if existing:
                vid = existing["id"]
                conn.execute(
                    """UPDATE videos SET fb_id=?, title=?, duration_seconds=?,
                       upload_date=?, thumbnail_url=?, description=?, updated_at=datetime('now')
                       WHERE id=?""",
                    (v.get("fb_id", ""), v.get("title", ""), float(v.get("duration_seconds") or 0),
                     v.get("upload_date", ""), v.get("thumbnail_url", ""), v.get("description", ""), vid))
                return vid
            cur = conn.execute(
                """INSERT INTO videos (url, fb_id, title, duration_seconds, upload_date,
                   thumbnail_url, description, status) VALUES (?,?,?,?,?,?,?,'discovered')""",
                (url, v.get("fb_id", ""), v.get("title", ""), float(v.get("duration_seconds") or 0),
                 v.get("upload_date", ""), v.get("thumbnail_url", ""), v.get("description", "")))
            return cur.lastrowid

    def list_videos(self, downloaded_only: bool = False) -> list[dict]:
        q = "SELECT * FROM videos"
        if downloaded_only:
            q += " WHERE local_path != ''"
        q += " ORDER BY COALESCE(NULLIF(updated_at,''), created_at) DESC, id DESC"
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(q).fetchall()]

    def get_video(self, video_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            return dict(row) if row else None

    def set_downloaded(self, video_id: int, local_path: str, file_size: int = 0) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE videos SET local_path=?, file_size=?, status='downloaded', updated_at=datetime('now') WHERE id=?",
                (str(local_path), int(file_size), video_id))

    def mark_trimmed(self, video_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE videos SET status='trimmed', updated_at=datetime('now') WHERE id=?", (video_id,))

    def delete_video(self, video_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM videos WHERE id = ?", (video_id,))

    def delete_discovered_videos(self) -> int:
        """Remove not-downloaded records (library/downloads untouched)."""
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM videos WHERE local_path = '' OR local_path IS NULL")
            return cur.rowcount

    # -------------------------------------------------------------- episodes
    def add_episode(self, ep: dict) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO episodes (video_id, title, description, episode_number, explicit,
                   guid, mp3_filename, mp4_filename, video_filename, media_type, duration_seconds, file_size, in_point,
                   out_point, pub_date) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ep.get("video_id", 0), ep["title"], ep.get("description", ""),
                 int(ep.get("episode_number") or 0), 1 if ep.get("explicit") else 0,
                 ep["guid"], ep.get("mp3_filename", ""), ep.get("mp4_filename", ""),
                 ep.get("video_filename", ""), ep.get("media_type", "audio"),
                 float(ep.get("duration_seconds") or 0), int(ep.get("file_size") or 0),
                 float(ep.get("in_point") or 0), float(ep.get("out_point") or 0), ep["pub_date"]))
            return cur.lastrowid

    def update_episode_metadata(self, episode_id: int, title: str | None = None,
                                description: str | None = None) -> None:
        sets, vals = [], []
        if title is not None:
            sets.append("title = ?"); vals.append(title)
        if description is not None:
            sets.append("description = ?"); vals.append(description)
        if not sets:
            return
        vals.append(int(episode_id))
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE episodes SET {', '.join(sets)} WHERE id = ?", vals)

    def update_episode_spotify(self, episode_id: int, status: str | None = None,
                               url: str | None = None, published_at: str | None = None) -> None:
        sets, vals = [], []
        if status is not None:
            sets.append("spotify_status = ?"); vals.append(status)
        if url is not None:
            sets.append("spotify_url = ?"); vals.append(url)
        if published_at is not None:
            sets.append("spotify_published_at = ?"); vals.append(published_at)
        if not sets:
            return
        vals.append(int(episode_id))
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE episodes SET {', '.join(sets)} WHERE id = ?", vals)

    def list_episodes(self) -> list[dict]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM episodes ORDER BY pub_date DESC, id DESC").fetchall()]

    # -------------------------------------------------------- premiere slots
    def list_premiere_slots(self) -> list[dict]:
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute(
                """SELECT s.*, COALESCE(NULLIF(s.title, ''), v.title, '') AS video_title
                   FROM premiere_slots s LEFT JOIN videos v ON v.id = s.video_id
                   ORDER BY s.premiere_at ASC""").fetchall()]
            for r in rows:
                r.setdefault("status", "uploading")
                if not r.get("status"):
                    r["status"] = "uploading"
            return rows

    def reserve_premiere_slot(self, premiere_at_iso: str, video_id: int = 0,
                              title: str = "", local_path: str = "", status: str = "uploading") -> int:
        """Insert a slot; raises sqlite3.IntegrityError if the time is taken."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO premiere_slots (video_id, premiere_at, status, title, local_path, updated_at)
                   VALUES (?, ?, ?, ?, ?, datetime('now'))""",
                (int(video_id or 0), premiere_at_iso, status, title, local_path))
            return cur.lastrowid

    def update_premiere_slot(self, slot_id: int, status: str | None = None,
                             youtube_video_id: str | None = None,
                             title: str | None = None, local_path: str | None = None,
                             video_id: int | None = None) -> None:
        sets, vals = [], []
        if status is not None:
            sets.append("status = ?"); vals.append(status)
        if youtube_video_id is not None:
            sets.append("youtube_video_id = ?"); vals.append(youtube_video_id)
        if title is not None:
            sets.append("title = ?"); vals.append(title)
        if local_path is not None:
            sets.append("local_path = ?"); vals.append(local_path)
        if video_id is not None:
            sets.append("video_id = ?"); vals.append(int(video_id))
        if not sets:
            return
        sets.append("updated_at = datetime('now')")
        vals.append(int(slot_id))
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE premiere_slots SET {', '.join(sets)} WHERE id = ?", vals)

    def set_premiere_youtube_id(self, slot_id: int, youtube_video_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE premiere_slots SET youtube_video_id=? WHERE id=?",
                         (youtube_video_id, int(slot_id)))

    def delete_premiere_slot(self, slot_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM premiere_slots WHERE id=?", (int(slot_id),))

    def delete_episode(self, episode_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM episodes WHERE id = ?", (episode_id,)).fetchone()
            if row:
                conn.execute("DELETE FROM episodes WHERE id = ?", (episode_id,))
                return dict(row)
            return None

    # ------------------------------------------------------- pending deletions
    def schedule_deletion(self, path: str, kind: str, ref_id: int, label: str, due_at: str) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT id FROM pending_deletions WHERE path = ?", (str(path),)).fetchone()
            if row:
                conn.execute("UPDATE pending_deletions SET kind=?, ref_id=?, label=?, due_at=? WHERE id=?",
                             (kind, int(ref_id), label, due_at, row["id"]))
                return int(row["id"])
            cur = conn.execute(
                "INSERT INTO pending_deletions (path, kind, ref_id, label, due_at) VALUES (?,?,?,?,?)",
                (str(path), kind, int(ref_id), label, due_at))
            return int(cur.lastrowid)

    def list_pending_deletions(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM pending_deletions ORDER BY due_at, id").fetchall()]

    def get_pending_deletion(self, pending_id: int) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM pending_deletions WHERE id = ?", (int(pending_id),)).fetchone()
            return dict(row) if row else None

    def has_pending_deletion(self, kind: str, ref_id: int) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT 1 FROM pending_deletions WHERE kind = ? AND ref_id = ?",
                               (kind, int(ref_id))).fetchone()
            return row is not None

    def reschedule_pending(self, pending_id: int, due_at: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE pending_deletions SET due_at = ? WHERE id = ?", (due_at, int(pending_id)))

    def delete_pending(self, pending_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM pending_deletions WHERE id = ?", (int(pending_id),))

    def delete_pending_for_ref(self, kind: str, ref_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM pending_deletions WHERE kind = ? AND ref_id = ?",
                         (kind, int(ref_id)))

    def due_pending_deletions(self, now_iso: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM pending_deletions WHERE due_at <= ? ORDER BY due_at, id",
                (now_iso,)).fetchall()]

    def mark_episode_file_deleted(self, episode_id: int, when_iso: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE episodes SET file_deleted_at = ? WHERE id = ?",
                         (when_iso, int(episode_id)))
