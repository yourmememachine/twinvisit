"""Make a consistent backup of a TwinVisit data directory.

Usage:
    python scripts/backup.py TARGET_DIR [DATA_DIR]

Copies the SQLite database with the sqlite3 backup API — a
consistent snapshot even while the server is running, where a
plain file copy of a live WAL database can tear — and the
uploads tree into TARGET_DIR/twinvisit-backup-<timestamp>/,
then prints what was written. DATA_DIR defaults to the
TWINVISIT_DATA_DIR environment variable, or ./data.

The database filename (clonemelive.db) matches app/db.py; keep
the two in step if it ever changes.

No scheduling and no external services: run it by hand or from
the operator's own scheduler, and keep the target somewhere the
operator controls. Restoring is described in DEPLOY.md.
"""
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

DB_FILENAME = "clonemelive.db"


def make_backup(data_dir, target_dir) -> Path:
    """Back up data_dir into a new timestamped folder under
    target_dir and return the folder written."""
    data_dir = Path(data_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = Path(target_dir) / f"twinvisit-backup-{stamp}"
    dest.mkdir(parents=True, exist_ok=False)
    source_db = data_dir / DB_FILENAME
    if source_db.exists():
        src = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(dest / DB_FILENAME)
            try:
                # Same deletion hygiene as app/db.py's connect():
                # the backup file is a full copy of the account
                # database, so any deletion ever made on this
                # connection zeroes the freed pages instead of
                # leaving readable text in the copy.
                dst.execute("PRAGMA secure_delete = ON")
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    uploads = data_dir / "uploads"
    if uploads.exists():
        shutil.copytree(uploads, dest / "uploads")
    return dest


def main(argv) -> int:
    os.umask(0o077)  # backups hold the whole account database
    if len(argv) < 2:
        print(__doc__)
        return 2
    target = Path(argv[1])
    if len(argv) > 2:
        data = Path(argv[2])
    else:
        data = Path(os.environ.get("TWINVISIT_DATA_DIR", "data"))
    dest = make_backup(data, target)
    print(f"Backup written to {dest}")
    for path in sorted(dest.rglob("*")):
        if path.is_file():
            print(f"  {path.relative_to(dest)} ({path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
