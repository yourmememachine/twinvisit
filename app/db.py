"""SQLite storage for CloneMe Live (standard library only).

One database file holds users, sessions, clones and talk lines.
Voice sample files live on disk under the data directory, one folder
per user, and are removed when their clone (or the whole account) is
deleted.

The database runs in WAL mode with a busy timeout so the single
server worker can serve overlapping requests without lock errors.
Run the server with one worker (see README) — WAL plus one writer
process is the supported shape for this build.

Deleted rows must not linger as readable text in the database file:
every connection enables secure_delete (deleted content is zeroed
instead of left in free pages), and deletions are followed by a WAL
checkpoint that truncates the log (see checkpoint()).
"""
import os
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    age_confirmed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL DEFAULT (datetime('now', '+7 days'))
);
CREATE TABLE IF NOT EXISTS clones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    look TEXT NOT NULL DEFAULT 'Violet Beam',
    status TEXT NOT NULL DEFAULT 'draft',
    consent_phrase TEXT NOT NULL,
    consent_confirmed_at TEXT,
    pitch REAL NOT NULL DEFAULT 1.0,
    speed REAL NOT NULL DEFAULT 1.0,
    voice_sample_path TEXT,
    voice_sample_name TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS talks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    text TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'en-US',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS pending_registrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handle_hash TEXT UNIQUE NOT NULL,
    email TEXT UNIQUE NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    code_sent_at REAL NOT NULL,
    code_expires_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS password_resets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    email TEXT UNIQUE NOT NULL,
    code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    code_sent_at REAL NOT NULL,
    code_expires_at REAL NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Columns added after the first release; applied to older databases.
_MIGRATIONS = {
    "users": {"age_confirmed": "INTEGER NOT NULL DEFAULT 0"},
    "sessions": {"expires_at": "TEXT"},
    # Talk lines gained a language (BCP-47 code from
    # app/languages.py); lines saved before that are English.
    "talks": {"language": "TEXT NOT NULL DEFAULT 'en-US'"},
}


def data_dir() -> Path:
    root = Path(os.environ.get("CLONEMELIVE_DATA_DIR", "data"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def db_path() -> Path:
    return data_dir() / "clonemelive.db"


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA secure_delete = ON")
    return conn


def checkpoint() -> None:
    """Truncate the WAL so pages freed by a deletion do not linger
    in the write-ahead log after the deleting connection closes."""
    conn = connect()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        for table, columns in _MIGRATIONS.items():
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        # Backfill an expiry for any pre-migration session rows.
        conn.execute(
            "UPDATE sessions SET expires_at = datetime('now', '+7 days') WHERE expires_at IS NULL"
        )
        conn.commit()
    finally:
        conn.close()


def uploads_dir(user_id: int, clone_id: int) -> Path:
    folder = data_dir() / "uploads" / f"user_{user_id}" / f"clone_{clone_id}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def user_upload_bytes(user_id: int) -> int:
    """Total bytes of voice samples stored for one user, from disk."""
    root = data_dir() / "uploads" / f"user_{user_id}"
    if not root.exists():
        return 0
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
