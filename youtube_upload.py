"""Upload a video to YouTube Studio as a scheduled Premiere (or publish now).

Thin CLI over dcc_app.youtube_service (also used by the web app's Fetch page
"Post to YouTube" button). House rule: without --premiere/--public-now the
premiere defaults to the NEXT 7:00 PM local time (≥1h buffer).

Examples:
    python youtube_upload.py --video data\\downloads\\2290457581893373.mp4 `
        --title "LCCM Sunday Worship Service | Dec 13, 2026" --publish
    python youtube_upload.py --video in.mp4 --title "..." --premiere "2026-12-20 09:00" --publish
    python youtube_upload.py --video in.mp4 --title "..." --public-now --publish
    python youtube_upload.py ... --no-headless    # visible window
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from dcc_app.youtube_service import allocate_premiere_slot, next_7pm, upload_video  # noqa: E402,F401  (re-exported for tests)

SHOTS_DIR = Path(__file__).resolve().parent / "data" / "youtube_shots"


def main() -> int:
    ap = argparse.ArgumentParser(description="Upload to YouTube Studio (Premiere / Public)")
    ap.add_argument("--video", required=True, help="Video file path (exact file to upload)")
    ap.add_argument("--title", required=True)
    ap.add_argument("--description", default="")
    ap.add_argument("--tags", default="", help="Comma-separated tags")
    ap.add_argument("--premiere", metavar='"YYYY-MM-DD HH:MM"',
                    help="Schedule a Premiere at this local date/time (default: next 7:00 PM)")
    ap.add_argument("--public-now", action="store_true", help="Publish publicly immediately (instead of premiere)")
    ap.add_argument("--headless", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--publish", action="store_true", help="Actually schedule/publish (default: stop at Visibility)")
    args = ap.parse_args()

    slot_id = None
    db = None
    if args.premiere:
        premiere_at = datetime.strptime(args.premiere, "%Y-%m-%d %H:%M")
    elif args.public_now:
        premiere_at = None
    elif args.publish:
        # One premiere per 7 PM day: reserve the next free slot in the DB.
        from dcc_app.db import Database
        db = Database()
        slot_id, premiere_at = allocate_premiere_slot(db, video_id=0, title=args.title, local_path=str(video))
        print(f"premiere slot reserved (one per 7PM day): {premiere_at.strftime('%Y-%m-%d %H:%M')} (slot #{slot_id})", flush=True)
    else:
        premiere_at = next_7pm()
        print(f"premiere preview (next 7PM, not reserved without --publish): {premiere_at.strftime('%Y-%m-%d %H:%M')}", flush=True)
    if premiere_at and premiere_at <= datetime.now():
        raise SystemExit("premiere time must be in the future")

    def prog(frac, msg):
        print(f"{frac:.2f} {msg}", flush=True)

    try:
        result = upload_video(
            args.video, args.title, description=args.description or args.title, tags=args.tags,
            premiere_at=premiere_at, public_now=args.public_now,
            headless=args.headless, publish=args.publish,
            progress_cb=prog, shot_dir=SHOTS_DIR)
    except Exception:
        if slot_id and db:
            db.update_premiere_slot(slot_id, status="failed")
            print(f"premiere slot #{slot_id} marked failed (see app 4·YouTube queue)", flush=True)
        raise
    if slot_id and db:
        if result.get("stopped_at_visibility"):
            db.update_premiere_slot(slot_id, status="draft")
            result["slot_released"] = True
        elif result.get("video_id"):
            db.update_premiere_slot(slot_id, status="scheduled", youtube_video_id=str(result["video_id"]))
            result["premiere_slot_id"] = slot_id
    print("RESULT:", json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
