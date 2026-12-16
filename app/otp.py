"""One-time codes for sign-up verification and password reset.

Security shape, the same for both flows:
- 6-digit codes from a CSPRNG.
- Only a keyed hash is stored: HMAC-SHA256 of "<scope>:<row id>:<code>"
  under a server-side secret, so a database read alone — even with
  the full file — cannot be brute-forced back into a usable code
  (a bare hash of a 6-digit code could be: there are only a million).
  The secret comes from TWINVISIT_OTP_SECRET when set; otherwise a
  random one is generated once and kept in the data directory (see
  DEPLOY.md). Codes stored by an older build under a different key
  simply stop matching — a code lives 10 minutes, so the upgrade
  costs at most one resend.
- A code lives 10 minutes and survives at most 5 wrong tries; the
  fifth wrong try kills the row it belongs to. Wrong tries are
  counted with a single atomic increment at the route layer, so
  parallel guesses cannot slip past the cap.
- A fresh code replaces (invalidates) the previous one.
- Resends are cooled down (60 seconds) and rate limited at the
  route layer.

Timing values can be tuned with environment variables:
TWINVISIT_OTP_TTL_SECONDS (600), TWINVISIT_OTP_MAX_ATTEMPTS (5),
TWINVISIT_OTP_RESEND_COOLDOWN_SECONDS (60),
TWINVISIT_PENDING_TTL_SECONDS (86400 — pending sign-ups).
"""
import hashlib
import hmac
import os
import secrets

_SECRET_CACHE: bytes | None = None


def _secret() -> bytes:
    """The server-side key for code hashes.

    TWINVISIT_OTP_SECRET wins when set (the production shape: the
    secret then lives outside the database entirely). Otherwise a
    random secret is generated once and stored in the data
    directory next to the database, readable only by the server's
    own account — still separate from any single table read, and
    stable across restarts so live codes survive them.
    """
    global _SECRET_CACHE
    if _SECRET_CACHE is not None:
        return _SECRET_CACHE
    env = os.environ.get("TWINVISIT_OTP_SECRET", "").strip()
    if env:
        _SECRET_CACHE = env.encode()
        return _SECRET_CACHE
    from . import db  # deferred: db never imports this module

    path = db.data_dir() / "otp-secret.key"
    try:
        _SECRET_CACHE = path.read_bytes().strip()
    except OSError:
        _SECRET_CACHE = secrets.token_bytes(32)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(_SECRET_CACHE)
        except FileExistsError:
            _SECRET_CACHE = path.read_bytes().strip()
    return _SECRET_CACHE


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def code_ttl_seconds() -> int:
    return _env_int("TWINVISIT_OTP_TTL_SECONDS", 600)


def max_attempts() -> int:
    return _env_int("TWINVISIT_OTP_MAX_ATTEMPTS", 5)


def resend_cooldown_seconds() -> int:
    return _env_int("TWINVISIT_OTP_RESEND_COOLDOWN_SECONDS", 60)


def pending_ttl_seconds() -> int:
    return _env_int("TWINVISIT_PENDING_TTL_SECONDS", 24 * 3600)


def new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_code(scope: str, row_id: int, code: str) -> str:
    return hmac.new(
        _secret(), f"{scope}:{row_id}:{code}".encode(), hashlib.sha256
    ).hexdigest()


def code_matches(scope: str, row_id: int, code: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_code(scope, row_id, code), stored_hash)


def new_handle() -> str:
    """Unguessable handle a client uses to refer to a pending row."""
    return secrets.token_urlsafe(32)


def hash_handle(handle: str) -> str:
    return hashlib.sha256(handle.encode()).hexdigest()


def phrase_hash(clone_id: int, phrase: str) -> str:
    """Keyed hash of a clone's consent phrase, for the consent
    ledger (see consent_events in app/db.py). The phrase space is
    small — a few hundred thousand combinations — so a bare hash
    could be reversed by enumeration; the keyed HMAC cannot,
    without the server secret."""
    return hmac.new(
        _secret(), f"consent:{clone_id}:{phrase}".encode(), hashlib.sha256
    ).hexdigest()
