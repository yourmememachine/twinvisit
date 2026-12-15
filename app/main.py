"""CloneMe Live server.

Storage-minimal by design:
- Mirror and Talk recordings are made in the browser and stay on the
  user's own device. The server has no video upload endpoint at all.
- The only file the server stores is a clone's voice sample, and a
  voice sample can only arrive one way: recorded in the browser,
  with the owner attesting that the recording is them reading that
  clone's consent phrase out loud. That consent step is a recorded
  attestation, not a voice verification: the endpoint checks that
  an in-browser recording was submitted with the exact phrase text
  and that the bytes sniff as audio, and only then stores the sample
  and activates the clone — but the server cannot listen to the
  recording and does not verify that the voice in it is the owner's,
  or that the words spoken match the phrase. There is no general
  file-upload path.
- Sign-up is verified by an emailed one-time code, and passwords
  can be reset the same way (see app/otp.py and app/mailer.py). A
  code is only ever stored as a hash and only ever sent by email;
  it never appears in an API response.
"""
import hashlib
import json
import logging
import re
import os
import secrets
import shutil
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import auth, db, languages, mailer, otp, phrases, ratelimit

MAX_VOICE_SAMPLE_BYTES = 5 * 1024 * 1024  # 5 MB cap per sample, enforced while streaming

# Serialises the voice-sample quota check + write (see upload path).
_sample_quota_lock = threading.Lock()

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def max_clones_per_user() -> int:
    return _env_int("CLONEMELIVE_MAX_CLONES_PER_USER", 5)


def max_sample_bytes_per_user() -> int:
    return _env_int("CLONEMELIVE_MAX_SAMPLE_BYTES_PER_USER", 25 * 1024 * 1024)


# ---------- audio sniffing ----------

def sniff_audio(data: bytes) -> tuple[str, str] | None:
    """Identify audio from its actual bytes, never from a client claim.

    Returns (suffix, media type) or None when the bytes are not a
    recognised audio container.
    """
    if len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ".wav", "audio/wav"
    if len(data) >= 4 and data[0:4] == b"OggS":
        return ".ogg", "audio/ogg"
    if len(data) >= 4 and data[0:4] == b"fLaC":
        return ".flac", "audio/flac"
    if len(data) >= 4 and data[0:4] == b"\x1a\x45\xdf\xa3":  # EBML header (WebM)
        return ".webm", "audio/webm"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return ".m4a", "audio/mp4"
    if len(data) >= 3 and data[0:3] == b"ID3":
        return ".mp3", "audio/mpeg"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        # MPEG frame sync. Layer bits 00 means an ADTS header instead.
        if (data[1] & 0x06) == 0:
            return ".aac", "audio/aac"
        return ".mp3", "audio/mpeg"
    return None


def _safe_export_name(clone_id: int) -> str:
    """Export filenames are built only from the numeric clone id, so no
    user text (quotes, CR/LF, path parts) can reach a response header."""
    return f"clone-{int(clone_id)}-talks.txt"


_log = logging.getLogger("clonemelive")

ONE_WORKER_NOTICE = (
    "ONE-WORKER DEPLOYMENT REQUIRED: CloneMe Live must run with exactly "
    "one server worker (--workers 1). Rate-limit counters live in this "
    "process, so running more than one worker silently weakens every "
    "rate limit. See README.md / DEPLOY.md."
)


def _assert_one_worker() -> None:
    """State the one-worker assumption loudly at startup, and refuse
    to start when a worker count greater than one is configured."""
    for var in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        raw = os.environ.get(var)
        if raw is None:
            continue
        try:
            workers = int(raw)
        except ValueError:
            continue
        if workers > 1:
            raise RuntimeError(f"{ONE_WORKER_NOTICE} ({var}={raw})")
    _log.warning(ONE_WORKER_NOTICE)


@asynccontextmanager
async def _lifespan(_app):
    _assert_one_worker()
    db.init_db()
    yield


# The interactive API schema pages are disabled: the public surface
# is the app itself, and an open schema map only helps probing.
app = FastAPI(title="CloneMe Live", lifespan=_lifespan, docs_url=None, redoc_url=None, openapi_url=None)

# Request body ceilings. JSON calls are tiny by design; the voice
# sample route gets room for its own 5 MB streaming cap plus the
# multipart framing around it. Anything larger is refused before
# the body is parsed or spooled anywhere.
_JSON_BODY_LIMIT = 64 * 1024
_SAMPLE_BODY_LIMIT = 6 * 1024 * 1024


class _RequestSizeLimitMiddleware:
    """Pure ASGI guard: refuse oversized request bodies early."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api/"):
            return await self.app(scope, receive, send)
        limit = (
            _SAMPLE_BODY_LIMIT
            if scope["method"] == "POST" and scope["path"].endswith("/voice-sample")
            else _JSON_BODY_LIMIT
        )
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            body = b'{"detail":"Request body too large"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 413,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        counted = 0

        async def counting_receive():
            nonlocal counted
            message = await receive()
            if message["type"] == "http.request":
                counted += len(message.get("body", b""))
                if counted > limit:
                    raise RuntimeError("request body too large")
            return message

        return await self.app(scope, counting_receive, send)


app.add_middleware(_RequestSizeLimitMiddleware)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        # Account data must never sit in a browser or shared cache.
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' https://cdn.jsdelivr.net; "
        "style-src 'self'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "connect-src 'self' https://cdn.jsdelivr.net blob:; "
        "worker-src 'self' blob:; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    )
    return response


# ---------- request bodies ----------

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _clean_text(value, strip=False):
    """Reject control characters (NUL, CR/LF, escapes) in user text.

    Stored values flow into pages, downloads and the talk-line
    export; a newline in a talk line could forge export entries and
    a NUL byte corrupts downstream handling, so C0/DEL characters
    are refused at the door instead of stored.
    """
    if isinstance(value, str):
        if _CONTROL_CHARS.search(value):
            raise ValueError("Text contains control characters")
        if strip:
            value = value.strip()
    return value


def _require_non_blank(value):
    if isinstance(value, str) and not value.strip():
        raise ValueError("Text must not be blank")
    return value


class RegisterBody(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(default="", max_length=80)
    age_confirmed: bool = False

    @field_validator("email", "display_name")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)


class LoginBody(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=128)

    @field_validator("email")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)


def _clean_code(value):
    value = _clean_text(value, strip=True)
    if not (isinstance(value, str) and len(value) == 6 and value.isdigit()):
        raise ValueError("Code must be 6 digits")
    return value


class RegisterVerifyBody(BaseModel):
    pending_id: str = Field(max_length=200)
    code: str = Field(max_length=6)

    @field_validator("pending_id")
    @classmethod
    def _clean_handle(cls, v):
        return _clean_text(v, strip=True)

    @field_validator("code")
    @classmethod
    def _clean(cls, v):
        return _clean_code(v)


class RegisterResendBody(BaseModel):
    pending_id: str = Field(max_length=200)

    @field_validator("pending_id")
    @classmethod
    def _clean_handle(cls, v):
        return _clean_text(v, strip=True)


class ResetRequestBody(BaseModel):
    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)


class ResetVerifyBody(BaseModel):
    email: str = Field(max_length=254)
    code: str = Field(max_length=6)
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)

    @field_validator("code")
    @classmethod
    def _clean_code_field(cls, v):
        return _clean_code(v)


class CloneBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    look: str = Field(default="Violet Beam", max_length=60)

    @field_validator("name", "look")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True))


class ClonePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    look: str | None = Field(default=None, max_length=60)
    pitch: float | None = Field(default=None, ge=0.5, le=2.0)
    speed: float | None = Field(default=None, ge=0.5, le=2.0)
    # Owner's switch for sharing this clone's saved Q&A and stories
    # with accepted connections. Off by default; memories are never
    # visible to anyone else while it is off.
    share_memory: bool | None = Field(default=None)

    @field_validator("name", "look")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True)) if v is not None else v


class ConsentBody(BaseModel):
    phrase: str = Field(max_length=200)

    @field_validator("phrase")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v)


class TalkBody(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    # The language the clone speaks this line in, as a BCP-47 code
    # from app/languages.py. Optional for older clients; anything
    # outside the allowlist is refused, never stored.
    language: str = Field(default=languages.DEFAULT_LANGUAGE, max_length=20)

    @field_validator("text")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True))

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v


# ---------- helpers ----------

def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _rate(scope: str, key: str, default_max: int, window_seconds: float) -> None:
    if not ratelimit.allow(scope, key, default_max, window_seconds):
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait and try again.")


def _clone_dict(row) -> dict:
    item = dict(row)
    item["has_voice_sample"] = bool(item.pop("voice_sample_path", None))
    # The safe-word itself is never exposed — only whether one is set.
    item["safe_word_set"] = bool(item.pop("safe_word_hash", None))
    item["share_memory"] = bool(item.get("share_memory", 0))
    return item


def _own_clone(clone_id: int, user: dict) -> dict:
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail="Clone not found")
    if row["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="That clone belongs to another account")
    return dict(row)


# ---------- auth ----------

# ---------- email one-time codes (sign-up + password reset) ----------
#
# Both flows share the shape in app/otp.py: 6-digit codes, only a
# hash stored, 10-minute life, 5 tries, a fresh code kills the old
# one, resends cooled down and rate limited. A code never appears in
# any response — it travels only through app/mailer.py.

_CODE_WRONG = "That code is wrong or has expired. Check the code, or ask for a new one."
_RESET_GENERIC = "If that email has an account, a code is on its way."
_RESET_FAILED = "That code is wrong or has expired."


def _cleanup_otp_rows(conn, now: float) -> None:
    conn.execute("DELETE FROM pending_registrations WHERE expires_at < ?", (now,))
    conn.execute("DELETE FROM password_resets WHERE code_expires_at < ?", (now,))


def _issue_code(conn, table: str, row_id: int, now: float) -> str:
    """Generate a code for a row, replacing any previous code."""
    code = otp.new_code()
    conn.execute(
        f"UPDATE {table} SET code_hash = ?, attempts = 0, code_sent_at = ?, "
        "code_expires_at = ? WHERE id = ?",
        (otp.hash_code(table, row_id, code), now, now + otp.code_ttl_seconds(), row_id),
    )
    return code


@app.post("/api/auth/register", status_code=201)
def register(body: RegisterBody, request: Request):
    """Sign-up step 1: validate, hold a PENDING registration, and
    email a 6-digit code. No account and no session exist until the
    code is verified — the password is held only as its PBKDF2 hash,
    exactly as it would be for a live account."""
    _rate("register", _client_key(request), 10, 3600)
    # Global backstop: per-IP keys can be multiplied by forged
    # forwarding headers in some proxy setups, so total account
    # creation per hour is capped across all sources too.
    _rate("register_global", "all", 200, 3600)
    email = body.email.strip().lower()
    _rate("register_email", email, 5, 3600)
    if "@" not in email or "." not in email:
        raise HTTPException(status_code=422, detail="Enter a valid email")
    if not body.age_confirmed:
        raise HTTPException(
            status_code=422,
            detail="You must confirm that you are 18 or older to create an account",
        )
    now = time.time()
    handle = otp.new_handle()
    conn = db.connect()
    try:
        _cleanup_otp_rows(conn, now)
        active = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if active is not None:
            # Documented v1 trade-off: an already-registered email is
            # told so at sign-up (see "Security notes" in README.md).
            raise HTTPException(status_code=409, detail="An account with that email already exists")
        # A pending sign-up for this email is silently replaced: the
        # response is identical whether or not one existed, so this
        # step never reveals a pending registration.
        conn.execute("DELETE FROM pending_registrations WHERE email = ?", (email,))
        cur = conn.execute(
            "INSERT INTO pending_registrations "
            "(handle_hash, email, display_name, password_hash, code_hash, code_sent_at, "
            "code_expires_at, expires_at) VALUES (?, ?, ?, ?, '', ?, ?, ?)",
            (
                otp.hash_handle(handle),
                email,
                body.display_name.strip(),
                auth.hash_password(body.password),
                now,
                now,
                now + otp.pending_ttl_seconds(),
            ),
        )
        code = _issue_code(conn, "pending_registrations", cur.lastrowid, now)
        conn.commit()
    finally:
        conn.close()
    try:
        mailer.send_code(email, code, "signup")
    except mailer.MailDeliveryError:
        conn = db.connect()
        try:
            conn.execute(
                "DELETE FROM pending_registrations WHERE handle_hash = ?",
                (otp.hash_handle(handle),),
            )
            conn.commit()
        finally:
            conn.close()
        raise HTTPException(
            status_code=502, detail="We could not send the sign-up email. Please try again."
        )
    return {"status": "otp_sent", "pending_id": handle, "email": email}


@app.post("/api/auth/register/verify", status_code=201)
def register_verify(body: RegisterVerifyBody, request: Request):
    """Sign-up step 2: the code turns the pending registration into
    a live account and issues the first session."""
    _rate("otp_verify_ip", _client_key(request), 30, 900)
    _rate("otp_verify_global", "all", 300, 900)
    now = time.time()
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM pending_registrations WHERE handle_hash = ?",
            (otp.hash_handle(body.pending_id),),
        ).fetchone()
        if row is None or row["expires_at"] < now:
            if row is not None:
                conn.execute("DELETE FROM pending_registrations WHERE id = ?", (row["id"],))
                conn.commit()
            raise HTTPException(status_code=400, detail=_CODE_WRONG)
        if row["code_expires_at"] < now:
            raise HTTPException(
                status_code=400,
                detail="That code has expired. Ask for a new code and try again.",
            )
        if not otp.code_matches("pending_registrations", row["id"], body.code, row["code_hash"]):
            attempts = row["attempts"] + 1
            if attempts >= otp.max_attempts():
                # Fifth wrong try: the pending registration is dead.
                conn.execute("DELETE FROM pending_registrations WHERE id = ?", (row["id"],))
            else:
                conn.execute(
                    "UPDATE pending_registrations SET attempts = ? WHERE id = ?",
                    (attempts, row["id"]),
                )
            conn.commit()
            raise HTTPException(status_code=400, detail=_CODE_WRONG)
        try:
            cur = conn.execute(
                "INSERT INTO users (email, display_name, password_hash, age_confirmed) "
                "VALUES (?, ?, ?, 1)",
                (row["email"], row["display_name"], row["password_hash"]),
            )
        except Exception:
            conn.execute("DELETE FROM pending_registrations WHERE id = ?", (row["id"],))
            conn.commit()
            raise HTTPException(status_code=409, detail="An account with that email already exists")
        user_id = cur.lastrowid
        conn.execute("DELETE FROM pending_registrations WHERE id = ?", (row["id"],))
        conn.commit()
    finally:
        conn.close()
    token = auth.create_session(user_id)
    return {
        "token": token,
        "user": {"id": user_id, "email": row["email"], "display_name": row["display_name"]},
    }


@app.post("/api/auth/register/resend")
def register_resend(body: RegisterResendBody, request: Request):
    """Send a fresh sign-up code for a pending registration. The new
    code invalidates the old one; resends are cooled down."""
    _rate("otp_resend_ip", _client_key(request), 10, 3600)
    _rate("otp_resend_global", "all", 200, 3600)
    now = time.time()
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM pending_registrations WHERE handle_hash = ?",
            (otp.hash_handle(body.pending_id),),
        ).fetchone()
        if row is None or row["expires_at"] < now:
            if row is not None:
                conn.execute("DELETE FROM pending_registrations WHERE id = ?", (row["id"],))
                conn.commit()
            raise HTTPException(
                status_code=404,
                detail="That sign-up is no longer available. Please start again.",
            )
        if now - row["code_sent_at"] < otp.resend_cooldown_seconds():
            raise HTTPException(
                status_code=429,
                detail="Please wait a moment before asking for a new code.",
            )
        code = _issue_code(conn, "pending_registrations", row["id"], now)
        conn.commit()
        email = row["email"]
    finally:
        conn.close()
    try:
        mailer.send_code(email, code, "signup")
    except mailer.MailDeliveryError:
        raise HTTPException(
            status_code=502, detail="We could not send the sign-up email. Please try again."
        )
    return {"ok": True, "status": "otp_sent"}


@app.post("/api/auth/password-reset/request")
def password_reset_request(body: ResetRequestBody, request: Request):
    """Forgot-password step 1. The answer is ALWAYS the same generic
    message, whether or not the email has an account — this path
    must never reveal registered emails (unlike sign-up's documented
    409). Rate limits are keyed by source address and by the
    submitted email string, applied before any account lookup, so a
    429 reveals nothing either."""
    email = body.email.strip().lower()
    _rate("reset_ip", _client_key(request), 10, 3600)
    _rate("reset_global", "all", 200, 3600)
    _rate("reset_email", email, 5, 3600)
    now = time.time()
    code = None
    conn = db.connect()
    try:
        _cleanup_otp_rows(conn, now)
        user = None
        if "@" in email and "." in email:
            user = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if user is not None:
            existing = conn.execute(
                "SELECT * FROM password_resets WHERE email = ?", (email,)
            ).fetchone()
            cooled = (
                existing is not None
                and now - existing["code_sent_at"] < otp.resend_cooldown_seconds()
            )
            if not cooled:
                conn.execute("DELETE FROM password_resets WHERE email = ?", (email,))
                cur = conn.execute(
                    "INSERT INTO password_resets "
                    "(user_id, email, code_hash, code_sent_at, code_expires_at) "
                    "VALUES (?, ?, '', ?, ?)",
                    (user["id"], email, now, now),
                )
                code = _issue_code(conn, "password_resets", cur.lastrowid, now)
        conn.commit()
    finally:
        conn.close()
    if code is not None:
        try:
            mailer.send_code(email, code, "reset")
        except mailer.MailDeliveryError:
            # Swallowed on purpose: an error here would tell the
            # caller the account exists. The failure is in the
            # server log (see mailer) for the operator.
            conn = db.connect()
            try:
                conn.execute("DELETE FROM password_resets WHERE email = ?", (email,))
                conn.commit()
            finally:
                conn.close()
    return {"detail": _RESET_GENERIC}


@app.post("/api/auth/password-reset/verify")
def password_reset_verify(body: ResetVerifyBody, request: Request):
    """Forgot-password step 2: code + new password. On success the
    password hash is replaced and EVERY existing session for the
    account is invalidated. Every failure gets one generic message."""
    _rate("reset_verify_ip", _client_key(request), 30, 900)
    _rate("reset_verify_global", "all", 300, 900)
    email = body.email.strip().lower()
    now = time.time()
    conn = db.connect()
    try:
        user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        row = conn.execute(
            "SELECT * FROM password_resets WHERE email = ?", (email,)
        ).fetchone()
        ok = (
            user is not None
            and row is not None
            and row["user_id"] == user["id"]
            and row["code_expires_at"] >= now
            and row["attempts"] < otp.max_attempts()
        )
        if ok and not otp.code_matches("password_resets", row["id"], body.code, row["code_hash"]):
            ok = False
            attempts = row["attempts"] + 1
            if attempts >= otp.max_attempts():
                conn.execute("DELETE FROM password_resets WHERE id = ?", (row["id"],))
            else:
                conn.execute(
                    "UPDATE password_resets SET attempts = ? WHERE id = ?",
                    (attempts, row["id"]),
                )
            conn.commit()
        if not ok:
            raise HTTPException(status_code=400, detail=_RESET_FAILED)
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (auth.hash_password(body.new_password), user["id"]),
        )
        conn.execute("DELETE FROM password_resets WHERE id = ?", (row["id"],))
        # A reset signs the account out everywhere: any session an
        # attacker (or a lost device) holds stops working now.
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request):
    email = body.email.strip().lower()
    _rate("login_ip", _client_key(request), 20, 900)
    # Global backstop — also the CPU bound. Every login attempt costs
    # one PBKDF2 verification (~0.25s of CPU at 600k rounds, paid on
    # the unknown-email path too, for timing equalisation), so an
    # uncapped login route would be a CPU-exhaustion lever. 300
    # attempts per 15 minutes across ALL sources caps that at about
    # 75 CPU-seconds per window (~8% of one core) no matter how the
    # per-IP keys are multiplied. See "Security notes" in README.md.
    _rate("login_global", "all", 300, 900)
    _rate("login_account", email, 10, 900)
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()
    if row is None:
        # Equalise timing with the wrong-password path (see auth).
        auth.verify_password(body.password, auth.DUMMY_HASH)
        raise HTTPException(status_code=401, detail="Email or password is wrong")
    if not auth.verify_password(body.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Email or password is wrong")
    token = auth.create_session(row["id"])
    return {"token": token, "user": {"id": row["id"], "email": row["email"], "display_name": row["display_name"]}}


@app.get("/api/auth/me")
def me(user: dict = Depends(auth.current_user)):
    return {"user": user}


@app.post("/api/auth/logout")
def logout(token: str = Depends(auth.bearer_token), user: dict = Depends(auth.current_user)):
    if token:
        auth.delete_session(token)
    return {"ok": True}


@app.delete("/api/auth/me")
def delete_account(user: dict = Depends(auth.current_user)):
    """Delete the whole account: every row and every stored file."""
    folder = db.data_dir() / "uploads" / f"user_{user['id']}"
    conn = db.connect()
    try:
        conn.execute(
            "DELETE FROM capsule_deliveries WHERE user_id = ? OR capsule_id IN "
            "(SELECT id FROM capsules WHERE owner_id = ?)",
            (user["id"], user["id"]),
        )
        conn.execute("DELETE FROM capsules WHERE owner_id = ? OR recipient_id = ?", (user["id"], user["id"]))
        conn.execute("DELETE FROM memories WHERE user_id = ?", (user["id"],))
        conn.execute("DELETE FROM conversation_passes WHERE user_id = ?", (user["id"],))
        conn.execute(
            "DELETE FROM connections WHERE requester_id = ? OR addressee_id = ?",
            (user["id"], user["id"]),
        )
        conn.execute("DELETE FROM talks WHERE user_id = ?", (user["id"],))
        conn.execute("DELETE FROM clones WHERE user_id = ?", (user["id"],))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        conn.execute("DELETE FROM password_resets WHERE user_id = ?", (user["id"],))
        conn.execute("DELETE FROM pending_registrations WHERE email = ?", (user["email"],))
        conn.execute("DELETE FROM users WHERE id = ?", (user["id"],))
        conn.commit()
    finally:
        conn.close()
    # secure_delete (set on every connection) zeroed the freed pages;
    # truncate the WAL so the deleted account's pages do not linger
    # in the write-ahead log either.
    db.checkpoint()
    if folder.exists():
        shutil.rmtree(folder)
    return {"ok": True}


# ---------- clones ----------

@app.post("/api/clones", status_code=201)
def create_clone(body: CloneBody, user: dict = Depends(auth.current_user)):
    limit = max_clones_per_user()
    phrase = phrases.new_phrase()
    conn = db.connect()
    try:
        # The quota check and the insert are one statement: a
        # count-then-insert pair raced under parallel requests and
        # let the per-account clone cap be exceeded.
        cur = conn.execute(
            "INSERT INTO clones (user_id, name, look, consent_phrase) "
            "SELECT ?, ?, ?, ? WHERE (SELECT COUNT(*) FROM clones WHERE user_id = ?) < ?",
            (
                user["id"],
                body.name.strip(),
                body.look.strip() or "Violet Beam",
                phrase,
                user["id"],
                limit,
            ),
        )
        if cur.rowcount == 0:
            raise HTTPException(
                status_code=409,
                detail=f"Clone limit reached ({limit} per account). Delete a clone first.",
            )
        conn.commit()
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return _clone_dict(row)


@app.get("/api/clones")
def list_clones(user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM clones WHERE user_id = ? ORDER BY created_at DESC, id DESC", (user["id"],)
        ).fetchall()
    finally:
        conn.close()
    return {"clones": [_clone_dict(r) for r in rows]}


@app.get("/api/clones/{clone_id}")
def get_clone(clone_id: int, user: dict = Depends(auth.current_user)):
    return _clone_dict(_own_clone(clone_id, user))


@app.patch("/api/clones/{clone_id}")
def patch_clone(clone_id: int, body: ClonePatch, user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    if not updates:
        raise HTTPException(status_code=422, detail="Nothing to update")
    cols = ", ".join(f"{k} = ?" for k in updates)
    conn = db.connect()
    try:
        conn.execute(f"UPDATE clones SET {cols} WHERE id = ?", (*updates.values(), clone_id))
        conn.commit()
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    return _clone_dict(row)


@app.delete("/api/clones/{clone_id}")
def delete_clone(clone_id: int, user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    folder = db.data_dir() / "uploads" / f"user_{user['id']}" / f"clone_{clone_id}"
    conn = db.connect()
    try:
        conn.execute(
            "DELETE FROM capsule_deliveries WHERE capsule_id IN "
            "(SELECT id FROM capsules WHERE clone_id = ?)",
            (clone_id,),
        )
        conn.execute("DELETE FROM capsules WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM memories WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM conversation_passes WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM talks WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM clones WHERE id = ?", (clone_id,))
        conn.commit()
    finally:
        conn.close()
    db.checkpoint()  # keep deleted clone/talk pages out of the WAL
    if folder.exists():
        shutil.rmtree(folder)
    return {"ok": True}


@app.post("/api/clones/{clone_id}/consent")
def confirm_consent(clone_id: int, body: ConsentBody, user: dict = Depends(auth.current_user)):
    clone = _own_clone(clone_id, user)
    if phrases.normalize(body.phrase) != phrases.normalize(clone["consent_phrase"]):
        raise HTTPException(status_code=400, detail="That is not the exact consent phrase for this clone")
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE clones SET status = 'active', consent_confirmed_at = datetime('now') WHERE id = ?",
            (clone_id,),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    return _clone_dict(row)


@app.post("/api/clones/{clone_id}/voice-sample")
async def upload_voice_sample(
    clone_id: int,
    request: Request,
    file: UploadFile = File(...),
    phrase: str = Form(...),
    recorded_in_browser: bool = Form(False),
    user: dict = Depends(auth.current_user),
):
    """Save the consent-phrase voice sample for a clone.

    The owner attests that the sample is them reading this clone's
    consent phrase into the browser recorder (a recorded attestation,
    not a voice verification — the server cannot listen to the audio;
    see the module docstring). The submitted phrase text must match
    exactly (after normalising case and spacing), the bytes must
    sniff as audio, and the 5 MB cap is enforced while the upload
    streams in. A matching submission activates the clone.
    The stored filename is generated here; the client's filename and
    content type are never trusted or used.
    """
    _rate("upload_user", str(user["id"]), 20, 3600)
    _rate("upload_ip", _client_key(request), 30, 3600)
    _rate("upload_global", "all", 300, 3600)  # backstop if IP keys are forged via proxy headers
    clone = _own_clone(clone_id, user)
    if not recorded_in_browser:
        raise HTTPException(
            status_code=422,
            detail="Voice samples must be recorded in the browser, not uploaded as files",
        )
    if phrases.normalize(phrase) != phrases.normalize(clone["consent_phrase"]):
        raise HTTPException(
            status_code=400,
            detail="The sample must be this clone's exact consent phrase",
        )
    data = bytearray()
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        data += chunk
        if len(data) > MAX_VOICE_SAMPLE_BYTES:
            raise HTTPException(status_code=413, detail="Voice sample is too large (5 MB max)")
    if len(data) == 0:
        raise HTTPException(status_code=422, detail="Voice sample is empty")
    sniffed = sniff_audio(bytes(data))
    if sniffed is None:
        raise HTTPException(status_code=422, detail="That recording is not recognisable audio")
    suffix, _media = sniffed
    # Per-user storage quota: replacing this clone's sample does not
    # count its current bytes against the user twice. The quota
    # check, the file write and the row update run under one lock so
    # parallel uploads cannot each pass the check against the same
    # pre-write total (the supported deployment is one process).
    with _sample_quota_lock:
        existing = 0
        if clone.get("voice_sample_path") and Path(clone["voice_sample_path"]).exists():
            existing = Path(clone["voice_sample_path"]).stat().st_size
        projected = db.user_upload_bytes(user["id"]) - existing + len(data)
        if projected > max_sample_bytes_per_user():
            raise HTTPException(status_code=413, detail="Voice sample storage limit for this account reached")
        folder = db.uploads_dir(user["id"], clone_id)
        for old in folder.iterdir():
            old.unlink()
        target = folder / f"sample{suffix}"  # server-generated name only
        target.write_bytes(bytes(data))
        conn = db.connect()
        try:
            conn.execute(
                "UPDATE clones SET voice_sample_path = ?, voice_sample_name = ?, "
                "status = 'active', consent_confirmed_at = datetime('now') WHERE id = ?",
                (str(target), target.name, clone_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
        finally:
            conn.close()
    return _clone_dict(row)


@app.get("/api/clones/{clone_id}/voice-sample")
def download_voice_sample(clone_id: int, user: dict = Depends(auth.current_user)):
    clone = _own_clone(clone_id, user)
    path = clone.get("voice_sample_path")
    if not path or not Path(path).exists():
        raise HTTPException(status_code=404, detail="No voice sample saved for this clone")
    stored = Path(path)
    media = sniff_audio(stored.read_bytes()[:64])
    return FileResponse(
        stored,
        media_type=media[1] if media else "application/octet-stream",
        filename=f"clone-{clone_id}-sample{stored.suffix}",
        headers={"X-Content-Type-Options": "nosniff"},
    )


# ---------- talk lines ----------

def _require_active(clone: dict) -> None:
    if clone["status"] != "active":
        raise HTTPException(status_code=409, detail="Activate this clone with its consent phrase first")


@app.post("/api/clones/{clone_id}/talks", status_code=201)
def create_talk(clone_id: int, body: TalkBody, user: dict = Depends(auth.current_user)):
    clone = _own_clone(clone_id, user)
    _require_active(clone)
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO talks (clone_id, user_id, text, language) VALUES (?, ?, ?, ?)",
            (clone_id, user["id"], body.text.strip(), body.language),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM talks WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return dict(row)


@app.get("/api/clones/{clone_id}/talks")
def list_talks(clone_id: int, user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM talks WHERE clone_id = ? ORDER BY id ASC", (clone_id,)
        ).fetchall()
    finally:
        conn.close()
    return {"talks": [dict(r) for r in rows]}


@app.get("/api/clones/{clone_id}/talks/export")
def export_talks(clone_id: int, user: dict = Depends(auth.current_user)):
    clone = _own_clone(clone_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT text, language, created_at FROM talks WHERE clone_id = ? ORDER BY id ASC", (clone_id,)
        ).fetchall()
    finally:
        conn.close()
    lines = [f"# CloneMe Live - talk lines for {clone['name']}"]
    lines += [f"[{r['created_at']}] ({r['language']}) {r['text']}" for r in rows]
    return PlainTextResponse(
        "\n".join(lines) + "\n",
        headers={
            "Content-Disposition": f'attachment; filename="{_safe_export_name(clone_id)}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.delete("/api/talks/{talk_id}")
def delete_talk(talk_id: int, user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM talks WHERE id = ?", (talk_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Talk line not found")
        if row["user_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="That talk line belongs to another account")
        conn.execute("DELETE FROM talks WHERE id = ?", (talk_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


# ---------- connections (the owner's circle) ----------
#
# A clone is personal: the only people who may ever interact with
# it are the people its owner accepted into their circle. A
# connection starts as a request addressed to one exact email —
# there is no search, browse or suggestion surface, so this cannot
# be used to enumerate accounts — and only an ACCEPTED connection
# counts. Later features (live talk, shared memories, capsules,
# the safe-word) all gate on the helpers below.

CONNECTION_STATUSES = ("pending", "accepted", "declined", "removed")


def _connection_between(conn, a_id: int, b_id: int):
    return conn.execute(
        "SELECT * FROM connections WHERE (requester_id = ? AND addressee_id = ?) "
        "OR (requester_id = ? AND addressee_id = ?)",
        (a_id, b_id, b_id, a_id),
    ).fetchone()


def are_connected(a_id: int, b_id: int) -> bool:
    """True only when an ACCEPTED connection exists between the two
    accounts (in either direction). The single check every
    circle-gated feature uses."""
    if a_id == b_id:
        return False
    conn = db.connect()
    try:
        row = _connection_between(conn, a_id, b_id)
    finally:
        conn.close()
    return row is not None and row["status"] == "accepted"


def _require_connection(owner_id: int, user: dict) -> None:
    if not are_connected(owner_id, user["id"]):
        raise HTTPException(status_code=403, detail="You are not in this person's circle")


def _public_user(row) -> dict:
    return {"id": row["id"], "email": row["email"], "display_name": row["display_name"]}


def _connection_view(row, user: dict) -> dict:
    other_id = row["addressee_id"] if row["requester_id"] == user["id"] else row["requester_id"]
    conn = db.connect()
    try:
        other = conn.execute("SELECT * FROM users WHERE id = ?", (other_id,)).fetchone()
    finally:
        conn.close()
    return {
        "id": row["id"],
        "status": row["status"],
        "direction": "outgoing" if row["requester_id"] == user["id"] else "incoming",
        "other": _public_user(other) if other is not None else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class ConnectionRequestBody(BaseModel):
    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)


@app.post("/api/connections", status_code=201)
def request_connection(body: ConnectionRequestBody, request: Request, user: dict = Depends(auth.current_user)):
    """Ask one person, by their exact account email, to join your
    circle. They decide; nothing is shared by a request alone."""
    _rate("conn_request_user", str(user["id"]), 20, 3600)
    _rate("conn_request_ip", _client_key(request), 30, 3600)
    email = body.email.strip().lower()
    if email == user["email"]:
        raise HTTPException(status_code=422, detail="You cannot send a connection request to yourself")
    conn = db.connect()
    try:
        target = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if target is None:
            raise HTTPException(status_code=404, detail="No account with that email was found")
        existing = _connection_between(conn, user["id"], target["id"])
        if existing is not None:
            if existing["status"] == "accepted":
                raise HTTPException(status_code=409, detail="That person is already in your circle")
            if existing["status"] == "pending":
                raise HTTPException(status_code=409, detail="A request is already open between you")
            # Declined or removed: a fresh request reopens the pair,
            # with the caller as the requester this time.
            conn.execute(
                "UPDATE connections SET requester_id = ?, addressee_id = ?, status = 'pending', "
                "updated_at = datetime('now') WHERE id = ?",
                (user["id"], target["id"], existing["id"]),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM connections WHERE id = ?", (existing["id"],)).fetchone()
            return _connection_view(row, user)
        cur = conn.execute(
            "INSERT INTO connections (requester_id, addressee_id) VALUES (?, ?)",
            (user["id"], target["id"]),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM connections WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return _connection_view(row, user)


@app.get("/api/connections")
def list_connections(user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM connections WHERE (requester_id = ? OR addressee_id = ?) "
            "AND status IN ('pending', 'accepted') ORDER BY updated_at DESC, id DESC",
            (user["id"], user["id"]),
        ).fetchall()
    finally:
        conn.close()
    views = [_connection_view(r, user) for r in rows]
    return {
        "circle": [v for v in views if v["status"] == "accepted"],
        "incoming": [v for v in views if v["status"] == "pending" and v["direction"] == "incoming"],
        "outgoing": [v for v in views if v["status"] == "pending" and v["direction"] == "outgoing"],
    }


def _own_connection(connection_id: int, user: dict):
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    if user["id"] not in (row["requester_id"], row["addressee_id"]):
        # A third party learns nothing about other people's circles.
        raise HTTPException(status_code=404, detail="Connection not found")
    return row


def _respond_connection(connection_id: int, user: dict, new_status: str):
    row = _own_connection(connection_id, user)
    if row["addressee_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Only the person who received the request can answer it")
    if row["status"] != "pending":
        raise HTTPException(status_code=409, detail="That request has already been answered")
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE connections SET status = ?, updated_at = datetime('now') WHERE id = ?",
            (new_status, connection_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
    finally:
        conn.close()
    return _connection_view(row, user)


@app.post("/api/connections/{connection_id}/accept")
def accept_connection(connection_id: int, request: Request, user: dict = Depends(auth.current_user)):
    _rate("conn_respond_user", str(user["id"]), 60, 3600)
    return _respond_connection(connection_id, user, "accepted")


@app.post("/api/connections/{connection_id}/decline")
def decline_connection(connection_id: int, request: Request, user: dict = Depends(auth.current_user)):
    _rate("conn_respond_user", str(user["id"]), 60, 3600)
    return _respond_connection(connection_id, user, "declined")


@app.delete("/api/connections/{connection_id}")
def remove_connection(connection_id: int, user: dict = Depends(auth.current_user)):
    """Either side can end a connection at any time. Removal is
    immediate: circle access stops with it."""
    row = _own_connection(connection_id, user)
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE connections SET status = 'removed', updated_at = datetime('now') WHERE id = ?",
            (connection_id,),
        )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


# ---------- shared relationship memory ----------
#
# What makes a clone talk like the person is what the person saved
# for it: their stories, their answers, the phrases they actually
# use. Memory entries belong to the owner alone. The one exception
# is deliberate and narrow: when the owner turns "share memory with
# my circle" ON for a clone (it starts OFF), accepted connections
# may READ that clone's Q&A and story entries — nothing else, and
# nobody outside the circle, ever.

MEMORY_KINDS = ("story", "qa", "phrase", "milestone", "voice_note", "photo_note")
SHARED_MEMORY_KINDS = ("qa", "story")


class MemoryBody(BaseModel):
    kind: str = Field(max_length=20)
    title: str = Field(default="", max_length=120)
    body: str = Field(default="", max_length=2000)
    question: str = Field(default="", max_length=500)
    answer: str = Field(default="", max_length=2000)
    language: str | None = Field(default=None, max_length=20)
    event_date: str | None = Field(default=None, max_length=10)
    voice_sample_clone_id: int | None = Field(default=None)

    @field_validator("title", "body", "question", "answer")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        if v is None:
            return v
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v

    @field_validator("event_date")
    @classmethod
    def _clean_date(cls, v):
        if v is None:
            return v
        v = _clean_text(v, strip=True)
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError("Date must be YYYY-MM-DD")
        return v


def _validate_memory(body: MemoryBody, clone: dict, user: dict) -> int | None:
    """Per-kind required fields. Returns the voice-sample clone id
    to store for a voice_note entry (else None)."""
    if body.kind not in MEMORY_KINDS:
        raise HTTPException(status_code=422, detail="Unknown memory kind")
    if body.kind == "qa":
        if not body.question.strip() or not body.answer.strip():
            raise HTTPException(status_code=422, detail="A Q&A memory needs both the question and the answer")
    elif body.kind == "milestone":
        if not body.title.strip():
            raise HTTPException(status_code=422, detail="A milestone needs a title")
    elif body.kind == "voice_note":
        # A voice note only ever POINTS at a voice sample that
        # already exists — there is no new upload path here.
        ref_id = body.voice_sample_clone_id or clone["id"]
        ref = _own_clone(ref_id, user)
        if not ref.get("voice_sample_path"):
            raise HTTPException(status_code=422, detail="That clone has no voice sample to point at yet")
        return ref_id
    else:  # story, phrase, photo_note (its caption)
        if not body.body.strip():
            raise HTTPException(status_code=422, detail="That memory needs some text")
    return None


def _memory_dict(row) -> dict:
    return dict(row)


@app.post("/api/clones/{clone_id}/memories", status_code=201)
def create_memory(clone_id: int, body: MemoryBody, request: Request, user: dict = Depends(auth.current_user)):
    _rate("memory_user", str(user["id"]), 120, 3600)
    clone = _own_clone(clone_id, user)
    ref_id = _validate_memory(body, clone, user)
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO memories (clone_id, user_id, kind, title, body, question, answer, "
            "language, event_date, voice_sample_clone_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clone_id, user["id"], body.kind, body.title.strip(), body.body.strip(),
                body.question.strip(), body.answer.strip(), body.language,
                body.event_date, ref_id,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return _memory_dict(row)


@app.get("/api/clones/{clone_id}/memories")
def list_memories(clone_id: int, user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM memories WHERE clone_id = ? ORDER BY id ASC", (clone_id,)
        ).fetchall()
    finally:
        conn.close()
    return {"memories": [_memory_dict(r) for r in rows]}


@app.delete("/api/memories/{memory_id}")
def delete_memory(memory_id: int, user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        if row["user_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="That memory belongs to another account")
        conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


def _shared_memories(clone_id: int, user: dict) -> list:
    """The narrow shared view: Q&A and story entries of a clone,
    only for an accepted connection of the owner, and only while
    the owner keeps that clone's share switch on."""
    conn = db.connect()
    try:
        clone = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
        if clone is None:
            raise HTTPException(status_code=404, detail="Clone not found")
        if clone["user_id"] == user["id"]:
            rows = conn.execute(
                "SELECT * FROM memories WHERE clone_id = ? AND kind IN ('qa', 'story') ORDER BY id ASC",
                (clone_id,),
            ).fetchall()
            return rows
        _require_connection(clone["user_id"], user)
        if not clone["share_memory"]:
            raise HTTPException(
                status_code=403,
                detail="This clone's owner has not shared its memory with their circle",
            )
        rows = conn.execute(
            "SELECT * FROM memories WHERE clone_id = ? AND kind IN ('qa', 'story') ORDER BY id ASC",
            (clone_id,),
        ).fetchall()
    finally:
        conn.close()
    return rows


@app.get("/api/clones/{clone_id}/shared-memories")
def shared_memories(clone_id: int, user: dict = Depends(auth.current_user)):
    return {"memories": [_memory_dict(r) for r in _shared_memories(clone_id, user)]}


@app.get("/api/users/{other_id}/shared-clones")
def shared_clones_of(other_id: int, user: dict = Depends(auth.current_user)):
    """Clones a circle member has chosen to share memory from.
    Only an accepted connection sees any of this."""
    if other_id == user["id"]:
        raise HTTPException(status_code=422, detail="That is your own account")
    _require_connection(other_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM clones WHERE user_id = ? AND share_memory = 1 ORDER BY id ASC",
            (other_id,),
        ).fetchall()
    finally:
        conn.close()
    return {"clones": [_clone_dict(r) for r in rows]}


# ----- ask my clone -----
#
# Matching is deliberately simple and fully in-house: the saved
# Q&A entries whose words overlap the question most are the
# answer. No external service sees the question or the memories.

_ASK_STOPWORDS = frozenset(
    "a an the is are was were do does did you your yours i me my we our what when where "
    "who whom why how can could would should to of in on at for with about and or but if "
    "then so it its this that these those be been being have has had".split()
)
_ASK_FALLBACK = "I haven't saved an answer for that yet."


def _ask_tokens(text: str) -> set:
    return {
        w
        for w in re.findall(r"[^\W\d_]+", text.lower(), flags=re.UNICODE)
        if len(w) >= 3 and w not in _ASK_STOPWORDS
    }


def _match_qa(entries, question: str):
    q_tokens = _ask_tokens(question)
    best, best_score = None, 0
    for entry in entries:
        score = len(q_tokens & _ask_tokens(entry["question"] + " " + entry["answer"]))
        if score > best_score:
            best, best_score = entry, score
    return best


class AskBody(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    pass_token: str | None = Field(default=None, max_length=200)

    @field_validator("question")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True))

    @field_validator("pass_token")
    @classmethod
    def _clean_pass(cls, v):
        return _clean_text(v, strip=True) if v is not None else v


@app.post("/api/clones/{clone_id}/ask")
def ask_clone(clone_id: int, body: AskBody, request: Request, user: dict = Depends(auth.current_user)):
    """Ask a clone a question; a matching saved Q&A entry is the
    answer, in that entry's language when one was saved. The owner
    can always ask their own clone. A circle member can ask only
    while the owner shares this clone's memory, and must hold a
    conversation pass when the clone has a family safe-word."""
    _rate("ask_user", str(user["id"]), 60, 3600)
    _rate("ask_ip", _client_key(request), 60, 3600)
    conn = db.connect()
    try:
        clone = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    if clone is None:
        raise HTTPException(status_code=404, detail="Clone not found")
    if clone["user_id"] != user["id"]:
        entries = _shared_memories(clone_id, user)  # enforces circle + share switch
        if clone["safe_word_hash"]:
            if not body.pass_token or not check_conversation_pass(body.pass_token, user["id"], clone_id):
                raise HTTPException(status_code=403, detail="Safe-word required")
    else:
        conn = db.connect()
        try:
            entries = conn.execute(
                "SELECT * FROM memories WHERE clone_id = ? AND kind = 'qa' ORDER BY id ASC",
                (clone_id,),
            ).fetchall()
        finally:
            conn.close()
    qa_entries = [e for e in entries if e["kind"] == "qa"]
    match = _match_qa(qa_entries, body.question)
    if match is None:
        return {"answer": _ASK_FALLBACK, "language": languages.DEFAULT_LANGUAGE, "matched": False, "memory_id": None}
    return {
        "answer": match["answer"],
        "language": match["language"] or languages.DEFAULT_LANGUAGE,
        "matched": True,
        "memory_id": match["id"],
    }


# ---------- time capsules ----------
#
# A message the owner writes now, for a person in their circle, to
# open at a chosen future time — a birthday morning, a graduation,
# a hard day. In this round delivery is IN-APP ONLY: the capsule
# appears in the recipient's "For you" inbox when its time arrives.
# Nothing is emailed or pushed, and the copy says so plainly.

CAPSULE_KINDS = ("message", "call_reminder")


def _parse_deliver_at(value: str, tz_offset_minutes: int) -> datetime:
    """Parse the owner's chosen delivery moment into an aware UTC
    datetime. A value with its own offset is honoured; a naive
    value is read in the owner's timezone (given as minutes east of
    UTC) and converted."""
    text = value.strip()
    parsed = None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        raise HTTPException(status_code=422, detail="Delivery time is not a recognisable date and time")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone(timedelta(minutes=tz_offset_minutes)))
    return parsed.astimezone(timezone.utc)


def _fmt_utc(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


class CapsuleBody(BaseModel):
    recipient_id: int | None = Field(default=None)
    kind: str = Field(default="message", max_length=20)
    text: str = Field(min_length=1, max_length=1000)
    language: str = Field(default=languages.DEFAULT_LANGUAGE, max_length=20)
    deliver_at: str = Field(max_length=40)
    tz_offset_minutes: int = Field(default=0, ge=-840, le=840)

    @field_validator("text", "deliver_at")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True))

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v


class CapsulePatch(BaseModel):
    recipient_id: int | None = Field(default=None)
    kind: str | None = Field(default=None, max_length=20)
    text: str | None = Field(default=None, min_length=1, max_length=1000)
    language: str | None = Field(default=None, max_length=20)
    deliver_at: str | None = Field(default=None, max_length=40)
    tz_offset_minutes: int | None = Field(default=None, ge=-840, le=840)

    @field_validator("text", "deliver_at")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True)) if v is not None else v

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        if v is None:
            return v
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v


def _capsule_recipient_check(owner: dict, recipient_id):
    """A capsule goes to one accepted connection, or to the whole
    circle (recipient None). Nobody else can be addressed."""
    if recipient_id is None:
        return
    conn = db.connect()
    try:
        target = conn.execute("SELECT id FROM users WHERE id = ?", (recipient_id,)).fetchone()
    finally:
        conn.close()
    if target is None:
        raise HTTPException(status_code=422, detail="That recipient does not exist")
    if not are_connected(owner["id"], recipient_id):
        raise HTTPException(status_code=422, detail="Capsules can only be addressed to people in your circle")


def _capsule_dict(row, delivered: bool = False) -> dict:
    item = dict(row)
    item["delivered"] = delivered
    return item


@app.post("/api/clones/{clone_id}/capsules", status_code=201)
def create_capsule(clone_id: int, body: CapsuleBody, request: Request, user: dict = Depends(auth.current_user)):
    _rate("capsule_user", str(user["id"]), 60, 3600)
    _own_clone(clone_id, user)
    if body.kind not in CAPSULE_KINDS:
        raise HTTPException(status_code=422, detail="Unknown capsule kind")
    _capsule_recipient_check(user, body.recipient_id)
    when = _parse_deliver_at(body.deliver_at, body.tz_offset_minutes)
    if when <= datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail="Delivery time must be in the future")
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO capsules (clone_id, owner_id, recipient_id, kind, text, language, "
            "deliver_at_utc, tz_offset_minutes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clone_id, user["id"], body.recipient_id, body.kind, body.text.strip(),
                body.language, _fmt_utc(when), body.tz_offset_minutes,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM capsules WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return _capsule_dict(row)


@app.get("/api/clones/{clone_id}/capsules")
def list_capsules(clone_id: int, user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT c.*, EXISTS(SELECT 1 FROM capsule_deliveries d WHERE d.capsule_id = c.id) "
            "AS delivered FROM capsules c WHERE c.clone_id = ? ORDER BY c.deliver_at_utc ASC",
            (clone_id,),
        ).fetchall()
    finally:
        conn.close()
    return {"capsules": [_capsule_dict(r, delivered=bool(r["delivered"])) for r in rows]}


def _own_capsule(capsule_id: int, user: dict) -> dict:
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM capsules WHERE id = ?", (capsule_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail="Capsule not found")
    if row["owner_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="That capsule belongs to another account")
    return dict(row)


@app.patch("/api/capsules/{capsule_id}")
def patch_capsule(capsule_id: int, body: CapsulePatch, user: dict = Depends(auth.current_user)):
    capsule = _own_capsule(capsule_id, user)
    conn = db.connect()
    try:
        delivered = conn.execute(
            "SELECT 1 FROM capsule_deliveries WHERE capsule_id = ?", (capsule_id,)
        ).fetchone()
    finally:
        conn.close()
    if delivered is not None:
        raise HTTPException(status_code=409, detail="That capsule has already been delivered and can no longer be changed")
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    if "recipient_id" in body.model_fields_set:
        _capsule_recipient_check(user, body.recipient_id)
        updates["recipient_id"] = body.recipient_id
    if not updates:
        raise HTTPException(status_code=422, detail="Nothing to update")
    if "kind" in updates and updates["kind"] not in CAPSULE_KINDS:
        raise HTTPException(status_code=422, detail="Unknown capsule kind")
    if "deliver_at" in updates or "tz_offset_minutes" in updates:
        offset = updates.get("tz_offset_minutes", capsule["tz_offset_minutes"])
        raw = updates.get("deliver_at")
        if raw is not None:
            when = _parse_deliver_at(raw, offset)
            if when <= datetime.now(timezone.utc):
                raise HTTPException(status_code=422, detail="Delivery time must be in the future")
            updates["deliver_at_utc"] = _fmt_utc(when)
        updates.pop("deliver_at", None)
    if "text" in updates:
        updates["text"] = updates["text"].strip()
    conn = db.connect()
    try:
        cols = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"UPDATE capsules SET {cols} WHERE id = ?", (*updates.values(), capsule_id))
        conn.commit()
        row = conn.execute("SELECT * FROM capsules WHERE id = ?", (capsule_id,)).fetchone()
    finally:
        conn.close()
    return _capsule_dict(row)


@app.delete("/api/capsules/{capsule_id}")
def delete_capsule(capsule_id: int, user: dict = Depends(auth.current_user)):
    _own_capsule(capsule_id, user)
    conn = db.connect()
    try:
        conn.execute("DELETE FROM capsule_deliveries WHERE capsule_id = ?", (capsule_id,))
        conn.execute("DELETE FROM capsules WHERE id = ?", (capsule_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@app.get("/api/capsules/inbox")
def capsule_inbox(user: dict = Depends(auth.current_user)):
    """The recipient's view: capsules whose time has arrived,
    addressed to them directly or to a circle they belong to.
    Fetching marks them delivered — for this recipient only.
    A capsule is never visible here before its time."""
    now = _fmt_utc(datetime.now(timezone.utc))
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT c.*, u.email AS owner_email, u.display_name AS owner_name, "
            "cl.name AS clone_name FROM capsules c "
            "JOIN users u ON u.id = c.owner_id JOIN clones cl ON cl.id = c.clone_id "
            "WHERE c.deliver_at_utc <= ? AND ("
            "  c.recipient_id = ? OR (c.recipient_id IS NULL AND EXISTS("
            "    SELECT 1 FROM connections cn WHERE cn.status = 'accepted' AND "
            "    ((cn.requester_id = c.owner_id AND cn.addressee_id = ?) OR "
            "     (cn.requester_id = ? AND cn.addressee_id = c.owner_id))))"
            ") ORDER BY c.deliver_at_utc ASC",
            (now, user["id"], user["id"], user["id"]),
        ).fetchall()
        out = []
        for row in rows:
            conn.execute(
                "INSERT OR IGNORE INTO capsule_deliveries (capsule_id, user_id) VALUES (?, ?)",
                (row["id"], user["id"]),
            )
            item = _capsule_dict(row, delivered=True)
            item["from"] = {"id": row["owner_id"], "email": row["owner_email"], "display_name": row["owner_name"]}
            item["clone_name"] = row["clone_name"]
            out.append(item)
        conn.commit()
    finally:
        conn.close()
    return {"capsules": out}


# ---------- family vault & safe-word ----------
#
# The vault is the owner's side of the trust promise, kept in
# plain words: what you save here is private to your account, and
# it is never used to train anything. The attestation below is the
# owner's own recorded acknowledgement of that lock, timestamped.
# The export is the whole of the owner's data as JSON — clones,
# memories, capsules and talk lines — and only the owner can take
# it. Nothing here claims encryption the app does not do: samples
# and rows are stored as the rest of the app stores them, behind
# the account, and the copy says exactly that.

@app.get("/api/vault")
def vault_status(user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT no_training_attested_at FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
    finally:
        conn.close()
    return {
        "no_training_attested_at": row["no_training_attested_at"] if row else None,
        "privacy_lock": (
            "Your voice samples and memories are stored only in your account and are "
            "never used to train any model or system."
        ),
    }


@app.post("/api/vault/attest")
def vault_attest(user: dict = Depends(auth.current_user)):
    """Record the owner's attestation of the privacy lock. The
    first timestamp stands; repeating the call changes nothing."""
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE users SET no_training_attested_at = datetime('now') "
            "WHERE id = ? AND no_training_attested_at IS NULL",
            (user["id"],),
        )
        conn.commit()
        row = conn.execute(
            "SELECT no_training_attested_at FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
    finally:
        conn.close()
    return {"no_training_attested_at": row["no_training_attested_at"]}


@app.get("/api/vault/export")
def vault_export(user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        profile = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        clones = conn.execute("SELECT * FROM clones WHERE user_id = ?", (user["id"],)).fetchall()
        memories = conn.execute("SELECT * FROM memories WHERE user_id = ?", (user["id"],)).fetchall()
        capsules = conn.execute("SELECT * FROM capsules WHERE owner_id = ?", (user["id"],)).fetchall()
        talks = conn.execute("SELECT * FROM talks WHERE user_id = ?", (user["id"],)).fetchall()
    finally:
        conn.close()
    payload = {
        "exported_for": {"id": profile["id"], "email": profile["email"], "display_name": profile["display_name"]},
        "no_training_attested_at": profile["no_training_attested_at"],
        "clones": [_clone_dict(c) for c in clones],
        "memories": [dict(m) for m in memories],
        "capsules": [dict(c) for c in capsules],
        "talks": [dict(t) for t in talks],
    }
    return Response(
        json.dumps(payload, indent=2, ensure_ascii=False),
        media_type="application/json",
        headers={
            "Content-Disposition": 'attachment; filename="clonemelive-vault.json"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# ----- family safe-word -----
#
# One safe-word per clone, chosen by the owner, shared with family
# outside the app. It is stored only as a PBKDF2 hash — the same
# treatment as a password — and it is a shared family secret check,
# nothing more: an accepted connection who wants to talk with the
# clone first proves they know the family's word, and a correct
# word earns a short-lived conversation pass.

_PASS_TTL_MINUTES = 15
_SAFE_WORD_FAILED = "That safe-word is not right."


def _hash_pass_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def check_conversation_pass(token: str, user_id: int, clone_id: int) -> bool:
    """True when the token is a live conversation pass for this
    user and clone. Later rounds (live talk) gate on this."""
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM conversation_passes WHERE token_hash = ?",
            (_hash_pass_token(token),),
        ).fetchone()
        if row is None or row["user_id"] != user_id or row["clone_id"] != clone_id:
            return False
        expires = datetime.strptime(row["expires_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        if expires <= datetime.now(timezone.utc):
            conn.execute("DELETE FROM conversation_passes WHERE token_hash = ?", (_hash_pass_token(token),))
            conn.commit()
            return False
    finally:
        conn.close()
    return True


class SafeWordSetBody(BaseModel):
    safe_word: str = Field(min_length=4, max_length=80)
    current_password: str = Field(max_length=128)

    @field_validator("safe_word")
    @classmethod
    def _clean_word(cls, v):
        return _require_non_blank(_clean_text(v, strip=True))

    @field_validator("current_password")
    @classmethod
    def _clean_pw(cls, v):
        return _clean_text(v)


class SafeWordRemoveBody(BaseModel):
    current_password: str = Field(max_length=128)

    @field_validator("current_password")
    @classmethod
    def _clean_pw(cls, v):
        return _clean_text(v)


class SafeWordVerifyBody(BaseModel):
    safe_word: str = Field(max_length=80)

    @field_validator("safe_word")
    @classmethod
    def _clean_word(cls, v):
        return _clean_text(v, strip=True)


def _require_current_password(user: dict, password: str) -> None:
    conn = db.connect()
    try:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user["id"],)).fetchone()
    finally:
        conn.close()
    if row is None or not auth.verify_password(password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="Current password is wrong")


@app.put("/api/clones/{clone_id}/safe-word")
def set_safe_word(clone_id: int, body: SafeWordSetBody, request: Request, user: dict = Depends(auth.current_user)):
    _rate("safeword_set_user", str(user["id"]), 10, 3600)
    _own_clone(clone_id, user)
    _require_current_password(user, body.current_password)
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE clones SET safe_word_hash = ? WHERE id = ?",
            (auth.hash_password(body.safe_word.strip()), clone_id),
        )
        # Changing the word retires every pass it already earned.
        conn.execute("DELETE FROM conversation_passes WHERE clone_id = ?", (clone_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    return _clone_dict(row)


@app.post("/api/clones/{clone_id}/safe-word/remove")
def remove_safe_word(clone_id: int, body: SafeWordRemoveBody, user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    _require_current_password(user, body.current_password)
    conn = db.connect()
    try:
        conn.execute("UPDATE clones SET safe_word_hash = NULL WHERE id = ?", (clone_id,))
        conn.execute("DELETE FROM conversation_passes WHERE clone_id = ?", (clone_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    return _clone_dict(row)


@app.post("/api/clones/{clone_id}/safe-word/verify")
def verify_safe_word(clone_id: int, body: SafeWordVerifyBody, request: Request, user: dict = Depends(auth.current_user)):
    """A circle member proves they know the family's word for this
    clone. Success returns a conversation pass that expires in
    15 minutes. Every failure — wrong word, no word set is not a
    failure (see below) — gets the same generic message, and tries
    are rate limited per member."""
    _rate("safeword_verify_user", f"{user['id']}:{clone_id}", 5, 900)
    _rate("safeword_verify_ip", _client_key(request), 20, 900)
    conn = db.connect()
    try:
        clone = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    if clone is None:
        raise HTTPException(status_code=404, detail="Clone not found")
    if clone["user_id"] != user["id"]:
        _require_connection(clone["user_id"], user)
    if clone["safe_word_hash"]:
        if not auth.verify_password(body.safe_word.strip(), clone["safe_word_hash"]):
            raise HTTPException(status_code=403, detail=_SAFE_WORD_FAILED)
        required = True
    else:
        required = False
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(minutes=_PASS_TTL_MINUTES)
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO conversation_passes (token_hash, user_id, clone_id, expires_at) VALUES (?, ?, ?, ?)",
            (_hash_pass_token(token), user["id"], clone_id, expires.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
    finally:
        conn.close()
    return {"pass_token": token, "required": required, "expires_in_minutes": _PASS_TTL_MINUTES}


# ---------- frontend ----------

@app.get("/health")
def health():
    return {"ok": True, "app": "CloneMe Live"}


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
