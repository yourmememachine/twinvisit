#!/usr/bin/env python3
"""Watermark clone videos stored before the current mark.

Usage: remark_videos.py YYYY-MM-DD [--apply]
Only files last written before that date (your v69 deploy day) are
touched, so a second run skips what the first one wrote. Dry run by
default. Stop the app and back up the data directory first.
"""
import datetime
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import db, facebank, watermark  # noqa: E402


def main(before: str, apply: bool) -> int:
    limit = datetime.datetime.fromisoformat(before).timestamp()
    failed = 0
    for video in sorted((db.data_dir() / "uploads").glob("user_*/clone_*/video.*")):
        if video.stat().st_mtime >= limit:
            continue
        print(("mark " if apply else "would mark ") + str(video))
        if not apply:
            continue
        out = video.parent / ".remark.tmp"
        if not watermark.burn(video, out):
            failed += 1
            out.unlink(missing_ok=True)
            print("  FAILED, left unchanged")
            continue
        target = video.with_name("video.mp4")
        os.replace(out, target)
        if target != video:
            conn = db.connect()
            try:
                conn.execute("UPDATE clones SET clone_video_path = ? WHERE clone_video_path = ?",
                             (str(target), str(video)))
                conn.commit()
            finally:
                conn.close()
            video.unlink()
        shutil.rmtree(facebank.bank_dir(video.parent), ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], "--apply" in sys.argv))
