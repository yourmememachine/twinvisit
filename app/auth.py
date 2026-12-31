"""Local accounts for TwinVisit.

Passwords are stored as salted PBKDF2-SHA256 hashes at 600,000
iterations (hashes written by the first release, at 200,000
iterations with no round count stored, still verify). Sessions are
random bearer tokens; only the token hash is stored, and every
session carries an expiry — an expired token is rejected and removed.
Session lifetime defaults to 90 days, renewed while used, and can be tuned with
TWINVISIT_SESSION_TTL_DAYS.
"""
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Header, HTTPException

from . import db

_PBKDF2_ROUNDS = 600_000
_LEGACY_ROUNDS = 200_000
# Sanity cap on rounds read back from storage: a crafted or
# corrupted stored hash must not turn one sign-in attempt into
# minutes of PBKDF2 work. Well above anything we write.
_MAX_ROUNDS = 2_000_000


def _session_ttl_days() -> float:
    try:
        return float(os.environ.get("TWINVISIT_SESSION_TTL_DAYS", "90"))
    except ValueError:
        return 90.0


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ROUNDS)
    return f"{_PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


# A real-format hash of a throwaway password. Login verifies against
# this when the email is unknown, so a failed sign-in costs the same
# work whether or not the account exists and response timing cannot
# be used to enumerate registered emails.
DUMMY_HASH = hash_password("throwaway-timing-equaliser")


def verify_password_with_status(password: str,
                                stored: str) -> tuple[bool, bool]:
    """(ok, needs_rehash) for a stored password hash.

    needs_rehash is True only when the password verified AND the
    stored hash is in the legacy format or below the current
    round count — the caller can then transparently rewrite it
    with hash_password(). It is never True for a failed verify,
    so a wrong password can never be rehashed into the record."""
    parts = stored.split("$")
    try:
        if len(parts) == 3:
            rounds, salt_hex, digest_hex = int(parts[0]), parts[1], parts[2]
            legacy = False
        elif len(parts) == 2:  # first-release format: salt$digest at legacy rounds
            rounds, salt_hex, digest_hex = _LEGACY_ROUNDS, parts[0], parts[1]
            legacy = True
        else:
            return False, False
        if not 1 <= rounds <= _MAX_ROUNDS:
            return False, False
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False, False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    ok = hmac.compare_digest(digest.hex(), digest_hex)
    return ok, ok and (legacy or rounds < _PBKDF2_ROUNDS)


def verify_password(password: str, stored: str) -> bool:
    return verify_password_with_status(password, stored)[0]


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(days=_session_ttl_days())
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (_hash_token(token), user_id, expires.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
    finally:
        conn.close()
    return token


def delete_session(token: str) -> None:
    conn = db.connect()
    try:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash_token(token),))
        conn.commit()
    finally:
        conn.close()


def _parse_bearer(authorization: str) -> str:
    """The one rule for reading an Authorization header.

    Surrounding whitespace is trimmed and the scheme must be
    "Bearer" (any case) followed by exactly one token: extra
    spaces between scheme and token are tolerated, but a token
    with whitespace inside it — or anything that is not exactly
    scheme-plus-token — reads as no token at all. Every caller
    goes through here, so the token a request is authenticated
    by is always the token the session endpoints act on.
    """
    parts = authorization.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return ""
    return parts[1]


def current_user(authorization: str = Header(default="")) -> dict:
    """FastAPI dependency: resolve the bearer token to a user row."""
    token = _parse_bearer(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="Sign in required")
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT u.id, u.email, u.display_name, s.expires_at FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
            (_hash_token(token),),
        ).fetchone()
        if row is not None:
            try:
                expires = datetime.strptime(
                    row["expires_at"], "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=timezone.utc)
            except (ValueError, TypeError):
                # A malformed stored expiry is a dead session, not a
                # 500: delete the row and answer 401 like expiry.
                expires = None
            if expires is not None and expires > datetime.now(timezone.utc) \
                    and expires - datetime.now(timezone.utc) < timedelta(
                        days=_session_ttl_days() / 2):
                # Sliding renewal: active users stay signed in.
                renewed = datetime.now(timezone.utc) + timedelta(
                    days=_session_ttl_days())
                conn.execute(
                    "UPDATE sessions SET expires_at = ? WHERE token_hash = ?",
                    (renewed.strftime("%Y-%m-%d %H:%M:%S"), _hash_token(token)))
                conn.commit()
            if expires is None or expires <= datetime.now(timezone.utc):
                conn.execute(
                    "DELETE FROM sessions WHERE token_hash = ?", (_hash_token(token),)
                )
                conn.commit()
                row = None
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=401, detail="Sign in required")
    return {"id": row["id"], "email": row["email"], "display_name": row["display_name"]}


def bearer_token(authorization: str = Header(default="")) -> str:
    return _parse_bearer(authorization)
