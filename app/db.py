"""SQLite storage for TwinVisit (standard library only).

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
    language TEXT NOT NULL DEFAULT 'en-US',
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
CREATE TABLE IF NOT EXISTS connections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requester_id INTEGER NOT NULL REFERENCES users(id),
    addressee_id INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'pending',
    -- The pair in canonical (low, high) order, whichever direction
    -- the request went. A unique index on these two columns is
    -- created in init_db, after the backfill below, so one row
    -- per pair of accounts is enforced by the database itself —
    -- a reverse-direction duplicate cannot be inserted at all.
    pair_low INTEGER,
    pair_high INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(requester_id, addressee_id)
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL DEFAULT '',
    answer TEXT NOT NULL DEFAULT '',
    language TEXT,
    event_date TEXT,
    voice_sample_clone_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS capsules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    owner_id INTEGER NOT NULL REFERENCES users(id),
    recipient_id INTEGER REFERENCES users(id),
    kind TEXT NOT NULL DEFAULT 'message',
    text TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'en-US',
    deliver_at_utc TEXT NOT NULL,
    tz_offset_minutes INTEGER NOT NULL DEFAULT 0,
    tz_name TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS capsule_deliveries (
    capsule_id INTEGER NOT NULL REFERENCES capsules(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    delivered_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (capsule_id, user_id)
);
CREATE TABLE IF NOT EXISTS conversation_passes (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS room_confirms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    guest_id INTEGER NOT NULL REFERENCES users(id),
    owner_confirmed_at TEXT,
    guest_confirmed_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(clone_id, guest_id)
);
CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL REFERENCES users(id),
    guest_id INTEGER NOT NULL REFERENCES users(id),
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    status TEXT NOT NULL DEFAULT 'open',
    mode TEXT NOT NULL DEFAULT 'clone',
    copilot_enabled INTEGER NOT NULL DEFAULT 0,
    mood TEXT,
    guest_speaking INTEGER NOT NULL DEFAULT 0,
    guest_joined_at TEXT,
    owner_seen_at TEXT,
    guest_seen_at TEXT,
    ended_at TEXT,
    ended_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS room_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    seq INTEGER NOT NULL,
    sender_id INTEGER REFERENCES users(id),
    kind TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    language TEXT,
    payload TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(room_id, seq)
);
CREATE TABLE IF NOT EXISTS room_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL UNIQUE REFERENCES rooms(id),
    owner_id INTEGER NOT NULL REFERENCES users(id),
    guest_id INTEGER NOT NULL REFERENCES users(id),
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    duration_seconds INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    reaction_count INTEGER NOT NULL DEFAULT 0,
    ended_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS checkins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL REFERENCES users(id),
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    recipient_id INTEGER NOT NULL REFERENCES users(id),
    weekday INTEGER NOT NULL,
    local_time TEXT NOT NULL,
    tz_offset_minutes INTEGER NOT NULL DEFAULT 0,
    tz_name TEXT,
    template_text TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'en-US',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS login_challenges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handle_hash TEXT UNIQUE NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    code_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    code_sent_at REAL NOT NULL,
    code_expires_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS login_challenge_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reset_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS login_failure_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_file_cleanups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS password_confirm_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    attempted_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS safeword_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    failed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS consent_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL,
    phrase_hash TEXT NOT NULL,
    client_ip TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_clones_user ON clones(user_id);
CREATE INDEX IF NOT EXISTS idx_connections_pair ON connections(requester_id, addressee_id);
CREATE INDEX IF NOT EXISTS idx_connections_pair_rev ON connections(addressee_id, requester_id);
CREATE INDEX IF NOT EXISTS idx_room_events_room_seq ON room_events(room_id, seq);
CREATE INDEX IF NOT EXISTS idx_capsules_recipient_due ON capsules(recipient_id, deliver_at_utc);
CREATE INDEX IF NOT EXISTS idx_memories_clone ON memories(clone_id);
CREATE INDEX IF NOT EXISTS idx_talks_clone ON talks(clone_id);
CREATE INDEX IF NOT EXISTS idx_checkins_recipient ON checkins(recipient_id);
CREATE INDEX IF NOT EXISTS idx_consent_events_clone ON consent_events(clone_id);
CREATE INDEX IF NOT EXISTS idx_capsules_owner ON capsules(owner_id);
CREATE INDEX IF NOT EXISTS idx_capsules_clone ON capsules(clone_id);
CREATE INDEX IF NOT EXISTS idx_rooms_owner ON rooms(owner_id);
CREATE INDEX IF NOT EXISTS idx_rooms_guest ON rooms(guest_id);
CREATE INDEX IF NOT EXISTS idx_room_summaries_owner ON room_summaries(owner_id);
CREATE INDEX IF NOT EXISTS idx_conversation_passes_user ON conversation_passes(user_id);
CREATE INDEX IF NOT EXISTS idx_conversation_passes_clone ON conversation_passes(clone_id);
CREATE INDEX IF NOT EXISTS idx_talks_user ON talks(user_id);
CREATE INDEX IF NOT EXISTS idx_memories_user ON memories(user_id);
CREATE INDEX IF NOT EXISTS idx_checkins_owner ON checkins(owner_id);
CREATE INDEX IF NOT EXISTS idx_checkins_clone ON checkins(clone_id);
CREATE INDEX IF NOT EXISTS idx_rooms_clone ON rooms(clone_id);
CREATE INDEX IF NOT EXISTS idx_login_challenges_user ON login_challenges(user_id);
CREATE INDEX IF NOT EXISTS idx_capsules_due ON capsules(deliver_at_utc);
CREATE INDEX IF NOT EXISTS idx_consent_events_user ON consent_events(user_id);
CREATE INDEX IF NOT EXISTS idx_login_challenge_events_user ON login_challenge_events(user_id, kind, created_at);
CREATE INDEX IF NOT EXISTS idx_reset_events_user ON reset_events(user_id, kind, created_at);
CREATE INDEX IF NOT EXISTS idx_login_failure_events_email ON login_failure_events(email, created_at);
CREATE INDEX IF NOT EXISTS idx_password_confirm_attempts_user ON password_confirm_attempts(user_id, attempted_at);
CREATE INDEX IF NOT EXISTS idx_safeword_failures_pair ON safeword_failures(clone_id, user_id, failed_at);
CREATE TABLE IF NOT EXISTS chat_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    clone_id INTEGER NOT NULL REFERENCES clones(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES chat_sessions(id),
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_user_clone ON chat_sessions(user_id, clone_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_clone ON chat_sessions(clone_id);
CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id, id);
-- Talk metering for the free plan's 30 total minutes: seconds of
-- clone speech per account per day (summed for the allowance).
CREATE TABLE IF NOT EXISTS talk_usage (
    user_id INTEGER NOT NULL REFERENCES users(id),
    day TEXT NOT NULL,
    seconds INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);
-- Payment webhook events already applied (idempotency ledger).
-- Maya demo memory: per signed-in user or per guest device token
-- (hashed). Deletable by the visitor; never sold, never training.
CREATE TABLE IF NOT EXISTS demo_memory (
    owner_key TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'en-US',
    facts TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    visits INTEGER NOT NULL DEFAULT 0,
    talk_seconds INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS brain_api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL DEFAULT '',
    key_hash TEXT UNIQUE NOT NULL,
    prefix TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_used_at TEXT,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS billing_events (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL DEFAULT '',
    processed_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- People-to-people messages: end-to-end encrypted on the devices
-- (ECDH P-256 + AES-GCM, app/routes_social.py). The server stores
-- ciphertext and nonce only — there is no plaintext to leak.
CREATE TABLE IF NOT EXISTS social_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_id INTEGER NOT NULL REFERENCES users(id),
    to_id INTEGER NOT NULL REFERENCES users(id),
    ciphertext TEXT NOT NULL,
    nonce TEXT NOT NULL,
    read_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_social_messages_pair
    ON social_messages(from_id, to_id, id);
CREATE INDEX IF NOT EXISTS idx_social_messages_to
    ON social_messages(to_id, id);
-- WebRTC call signaling mailbox (offer/answer by polling); the
-- media itself is peer-to-peer and never touches the server.
CREATE TABLE IF NOT EXISTS social_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_id INTEGER NOT NULL REFERENCES users(id),
    to_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL DEFAULT 'video',
    status TEXT NOT NULL DEFAULT 'ringing',
    offer TEXT,
    answer TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_social_calls_to
    ON social_calls(to_id, status, id);
CREATE TABLE IF NOT EXISTS social_call_ice (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id INTEGER NOT NULL REFERENCES social_calls(id),
    from_id INTEGER NOT NULL REFERENCES users(id),
    candidate TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_social_call_ice_call
    ON social_call_ice(call_id, id);
-- v124 WhatsApp-complete social layer. Message bodies stay
-- ciphertext-only; everything below is metadata or encrypted blobs.
CREATE TABLE IF NOT EXISTS social_message_hidden (
    message_id INTEGER NOT NULL REFERENCES social_messages(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (message_id, user_id)
);
CREATE TABLE IF NOT EXISTS social_message_pins (
    message_id INTEGER PRIMARY KEY REFERENCES social_messages(id),
    pinned_by INTEGER NOT NULL REFERENCES users(id),
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS social_message_stars (
    message_id INTEGER NOT NULL REFERENCES social_messages(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (message_id, user_id)
);
CREATE TABLE IF NOT EXISTS social_reactions (
    message_id INTEGER NOT NULL REFERENCES social_messages(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    emoji TEXT NOT NULL,
    PRIMARY KEY (message_id, user_id)
);
CREATE TABLE IF NOT EXISTS social_chat_state (
    user_id INTEGER NOT NULL REFERENCES users(id),
    peer_id INTEGER NOT NULL REFERENCES users(id),
    archived INTEGER NOT NULL DEFAULT 0,
    muted INTEGER NOT NULL DEFAULT 0,
    blocked INTEGER NOT NULL DEFAULT 0,
    typing_until REAL NOT NULL DEFAULT 0,
    last_read_id INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, peer_id)
);
CREATE TABLE IF NOT EXISTS social_attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_id INTEGER NOT NULL REFERENCES users(id),
    to_id INTEGER NOT NULL REFERENCES users(id),
    storage_name TEXT UNIQUE NOT NULL,
    size INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    endpoint TEXT UNIQUE NOT NULL,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_subs_user ON push_subscriptions(user_id);
CREATE TABLE IF NOT EXISTS social_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS social_group_members (
    group_id INTEGER NOT NULL REFERENCES social_groups(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    joined_at REAL NOT NULL,
    PRIMARY KEY (group_id, user_id)
);
-- Group text: pairwise fanout. One ciphertext copy per member,
-- each sealed with the sender<->member pairwise key; the server
-- still holds no plaintext and no group key.
CREATE TABLE IF NOT EXISTS social_group_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL REFERENCES social_groups(id),
    from_id INTEGER NOT NULL REFERENCES users(id),
    to_id INTEGER NOT NULL REFERENCES users(id),
    ciphertext TEXT NOT NULL,
    nonce TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_social_group_msgs
    ON social_group_messages(group_id, to_id, id);
"""

# Columns added after the first release; applied to older databases.
_MIGRATIONS = {
    "consent_events": {
        "phrase_check": "TEXT",
        "phrase_score": "REAL",
        "sample_sha256": "TEXT",
    },
    "users": {
        "age_confirmed": "INTEGER NOT NULL DEFAULT 0",
        # Timestamp of the owner's vault attestation that their
        # samples and memories are never used to train anything.
        "no_training_attested_at": "TEXT",
        # Subscription plan (app/billing.py): 'free' or 'plus',
        # its status/expiry, the payment provider's ids, and the
        # owner exemption (unlimited, never charged).
        "plan": "TEXT NOT NULL DEFAULT 'free'",
        "plan_status": "TEXT NOT NULL DEFAULT 'inactive'",
        "plan_expires_at": "TEXT",
        "stripe_customer_id": "TEXT",
        "stripe_subscription_id": "TEXT",
        "billing_exempt": "INTEGER NOT NULL DEFAULT 0",
        "billing_interval": "TEXT",
        "extra_talk_seconds": "INTEGER NOT NULL DEFAULT 0",
        "stripe_event_at": "INTEGER NOT NULL DEFAULT 0",
        "stripe_ended_subscription_id": "TEXT",
        # Messaging identity: unique username (unique index in
        # init_db) and the device's ECDH public key. The private
        # key never leaves the device.
        "username": "TEXT",
        "public_key": "TEXT",
        # Presence for Messages: epoch of last heartbeat plus the
        # owner's privacy switches (online/last-seen, read ticks).
        "last_seen": "REAL",
        "presence_visible": "INTEGER NOT NULL DEFAULT 1",
        "read_receipts": "INTEGER NOT NULL DEFAULT 1",
    },
    "social_messages": {
        "reply_to_id": "INTEGER",
        "edited_at": "REAL",
        "deleted_everyone_at": "REAL",
        "delivered_at": "REAL",
        "kind": "TEXT NOT NULL DEFAULT 'text'",
        "attachment_id": "INTEGER",
        "forwarded": "INTEGER NOT NULL DEFAULT 0",
    },
    "sessions": {"expires_at": "TEXT"},
    # Talk lines gained a language (BCP-47 code from
    # app/languages.py); lines saved before that are English.
    "talks": {"language": "TEXT NOT NULL DEFAULT 'en-US'"},
    "clones": {
        # Owner's per-clone switch for sharing saved Q&A/stories
        # with their accepted connections. Off by default.
        "share_memory": "INTEGER NOT NULL DEFAULT 0",
        # The clone's family safe-word, stored only as a PBKDF2
        # hash (same format as passwords) — never the word itself.
        "safe_word_hash": "TEXT",
        # The owner's guided 30-second recording (face + voice,
        # watermark burned in), stored per clone, owner-only.
        "clone_video_path": "TEXT",
        # Language chosen for guided enrollment / the clone's
        # home language (BCP-47, app/languages.py allowlist).
        "language": "TEXT NOT NULL DEFAULT 'en-US'",
    },
    # Optional IANA timezone name alongside the fixed offset, so
    # delivery and due times can follow daylight saving in the
    # named zone; rows without one keep the offset behaviour.
    "capsules": {"tz_name": "TEXT"},
    # Rolling summary of a long talk, so context survives hours
    # or days without resending the whole transcript.
    "chat_sessions": {"summary": "TEXT", "summary_upto": "INTEGER NOT NULL DEFAULT 0"},
    "checkins": {"tz_name": "TEXT"},
    # Canonical (low, high) pair columns; backfilled in init_db
    # and then covered by a unique index, so a pair of accounts
    # can only ever have one connection row between them.
    "connections": {"pair_low": "INTEGER", "pair_high": "INTEGER"},
    "demo_memory": {"talk_seconds": "INTEGER NOT NULL DEFAULT 0"},
    "social_calls": {
        "restart_offer": "TEXT",
        "restart_answer": "TEXT",
        "restart_seq": "INTEGER NOT NULL DEFAULT 0",
    },
}


def data_dir() -> Path:
    root = Path(os.environ.get("TWINVISIT_DATA_DIR", "data"))
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.stat().st_mode & 0o077:
        os.chmod(root, 0o700)
    return root


def db_path() -> Path:
    return data_dir() / "clonemelive.db"


def connect() -> sqlite3.Connection:
    path = db_path()
    # Owner-only, without open/close on an existing file: on Linux
    # closing any fd drops this process's SQLite locks on it.
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o600)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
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
        # Canonical connection pairs: fill the (low, high) columns
        # for rows written before they existed, merge any pair
        # that somehow has two rows (one per direction) down to
        # the strongest one — accepted beats pending beats closed,
        # then the oldest row — and only then create the unique
        # index that keeps it that way.
        conn.execute(
            "UPDATE connections SET pair_low = MIN(requester_id, addressee_id), "
            "pair_high = MAX(requester_id, addressee_id) "
            "WHERE pair_low IS NULL OR pair_high IS NULL"
        )
        rank = "CASE status WHEN 'accepted' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END"
        dupes = conn.execute(
            "SELECT pair_low, pair_high FROM connections "
            "GROUP BY pair_low, pair_high HAVING COUNT(*) > 1"
        ).fetchall()
        for pair in dupes:
            rows = conn.execute(
                f"SELECT id FROM connections WHERE pair_low = ? AND pair_high = ? "
                f"ORDER BY {rank}, id ASC",
                (pair[0], pair[1]),
            ).fetchall()
            for extra in rows[1:]:
                conn.execute("DELETE FROM connections WHERE id = ?", (extra[0],))
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_connections_pair_canonical "
            "ON connections(pair_low, pair_high)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username "
            "ON users(username) WHERE username IS NOT NULL"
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
