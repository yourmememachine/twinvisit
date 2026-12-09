"""One-time codes for sign-up verification and password reset.

Security shape, the same for both flows:
- 6-digit codes from a CSPRNG.
- Only a hash is stored: SHA-256 of "<scope>:<row id>:<code>", so a
  database read alone never reveals a usable code.
- A code lives 10 minutes and survives at most 5 wrong tries; the
  fifth wrong try kills the row it belongs to.
- A fresh code replaces (invalidates) the previous one.
- Resends are cooled down (60 seconds) and rate limited at the
  route layer.

Timing values can be tuned with environment variables:
CLONEMELIVE_OTP_TTL_SECONDS (600), CLONEMELIVE_OTP_MAX_ATTEMPTS (5),
CLONEMELIVE_OTP_RESEND_COOLDOWN_SECONDS (60),
CLONEMELIVE_PENDING_TTL_SECONDS (86400 — pending sign-ups).
"""
import hashlib
import hmac
import os
import secrets


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def code_ttl_seconds() -> int:
    return _env_int("CLONEMELIVE_OTP_TTL_SECONDS", 600)


def max_attempts() -> int:
    return _env_int("CLONEMELIVE_OTP_MAX_ATTEMPTS", 5)


def resend_cooldown_seconds() -> int:
    return _env_int("CLONEMELIVE_OTP_RESEND_COOLDOWN_SECONDS", 60)


def pending_ttl_seconds() -> int:
    return _env_int("CLONEMELIVE_PENDING_TTL_SECONDS", 24 * 3600)


def new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_code(scope: str, row_id: int, code: str) -> str:
    return hashlib.sha256(f"{scope}:{row_id}:{code}".encode()).hexdigest()


def code_matches(scope: str, row_id: int, code: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_code(scope, row_id, code), stored_hash)


def new_handle() -> str:
    """Unguessable handle a client uses to refer to a pending row."""
    return secrets.token_urlsafe(32)


def hash_handle(handle: str) -> str:
    return hashlib.sha256(handle.encode()).hexdigest()
