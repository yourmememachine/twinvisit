"""Local accounts for CloneMe Live.

Passwords are stored as salted PBKDF2 hashes (standard library).
Sessions are random bearer tokens; only the token hash is stored.
"""
import hashlib
import hmac
import secrets

from fastapi import Depends, Header, HTTPException

from . import db

_PBKDF2_ROUNDS = 200_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ROUNDS)
    return f"{salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$", 1)
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt_hex), _PBKDF2_ROUNDS
    )
    return hmac.compare_digest(digest.hex(), digest_hex)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id) VALUES (?, ?)",
            (_hash_token(token), user_id),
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


def current_user(authorization: str = Header(default="")) -> dict:
    """FastAPI dependency: resolve the bearer token to a user row."""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="Sign in required")
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT u.id, u.email, u.display_name FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
            (_hash_token(token),),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=401, detail="Sign in required")
    return dict(row)


def bearer_token(authorization: str = Header(default="")) -> str:
    _, _, token = authorization.partition(" ")
    return token
