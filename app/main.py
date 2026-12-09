"""CloneMe Live server.

Storage-minimal by design:
- Mirror and Talk recordings are made in the browser and stay on the
  user's own device. The server has no video upload endpoint at all.
- The only file the server stores is a clone's voice sample, and a
  voice sample can only arrive one way: recorded in the browser while
  the owner reads that clone's consent phrase out loud. The upload
  endpoint checks the spoken-phrase confirmation, sniffs the actual
  audio bytes, and only then stores the sample and activates the
  clone. There is no general file-upload path.
"""
import os
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth, db, phrases, ratelimit

MAX_VOICE_SAMPLE_BYTES = 5 * 1024 * 1024  # 5 MB cap per sample, enforced while streaming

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


@asynccontextmanager
async def _lifespan(_app):
    db.init_db()
    yield


app = FastAPI(title="CloneMe Live", lifespan=_lifespan)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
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

class RegisterBody(BaseModel):
    email: str
    password: str = Field(min_length=8)
    display_name: str = ""
    age_confirmed: bool = False


class LoginBody(BaseModel):
    email: str
    password: str


class CloneBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    look: str = "Violet Beam"


class ClonePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    look: str | None = None
    pitch: float | None = Field(default=None, ge=0.5, le=2.0)
    speed: float | None = Field(default=None, ge=0.5, le=2.0)


class ConsentBody(BaseModel):
    phrase: str


class TalkBody(BaseModel):
    text: str = Field(min_length=1, max_length=500)


# ---------- helpers ----------

def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _rate(scope: str, key: str, default_max: int, window_seconds: float) -> None:
    if not ratelimit.allow(scope, key, default_max, window_seconds):
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait and try again.")


def _clone_dict(row) -> dict:
    item = dict(row)
    item["has_voice_sample"] = bool(item.pop("voice_sample_path", None))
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

@app.post("/api/auth/register", status_code=201)
def register(body: RegisterBody, request: Request):
    _rate("register", _client_key(request), 10, 3600)
    email = body.email.strip().lower()
    if "@" not in email or "." not in email:
        raise HTTPException(status_code=422, detail="Enter a valid email")
    if not body.age_confirmed:
        raise HTTPException(
            status_code=422,
            detail="You must confirm that you are 18 or older to create an account",
        )
    conn = db.connect()
    try:
        try:
            cur = conn.execute(
                "INSERT INTO users (email, display_name, password_hash, age_confirmed) VALUES (?, ?, ?, 1)",
                (email, body.display_name.strip(), auth.hash_password(body.password)),
            )
            conn.commit()
        except Exception:
            raise HTTPException(status_code=409, detail="An account with that email already exists")
        user_id = cur.lastrowid
    finally:
        conn.close()
    token = auth.create_session(user_id)
    return {"token": token, "user": {"id": user_id, "email": email, "display_name": body.display_name.strip()}}


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request):
    email = body.email.strip().lower()
    _rate("login_ip", _client_key(request), 20, 900)
    _rate("login_account", email, 10, 900)
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()
    if row is None or not auth.verify_password(body.password, row["password_hash"]):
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
        conn.execute("DELETE FROM talks WHERE user_id = ?", (user["id"],))
        conn.execute("DELETE FROM clones WHERE user_id = ?", (user["id"],))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        conn.execute("DELETE FROM users WHERE id = ?", (user["id"],))
        conn.commit()
    finally:
        conn.close()
    if folder.exists():
        shutil.rmtree(folder)
    return {"ok": True}


# ---------- clones ----------

@app.post("/api/clones", status_code=201)
def create_clone(body: CloneBody, user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM clones WHERE user_id = ?", (user["id"],)
        ).fetchone()["n"]
        if count >= max_clones_per_user():
            raise HTTPException(
                status_code=409,
                detail=f"Clone limit reached ({max_clones_per_user()} per account). Delete a clone first.",
            )
        phrase = phrases.new_phrase()
        cur = conn.execute(
            "INSERT INTO clones (user_id, name, look, consent_phrase) VALUES (?, ?, ?, ?)",
            (user["id"], body.name.strip(), body.look.strip() or "Violet Beam", phrase),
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
        conn.execute("DELETE FROM talks WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM clones WHERE id = ?", (clone_id,))
        conn.commit()
    finally:
        conn.close()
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

    The sample is the owner reading this clone's consent phrase into
    the browser recorder. The phrase must match exactly (after
    normalising case and spacing), the bytes must sniff as audio, and
    the 5 MB cap is enforced while the upload streams in. A matching
    sample is also the consent confirmation: it activates the clone.
    The stored filename is generated here; the client's filename and
    content type are never trusted or used.
    """
    _rate("upload_user", str(user["id"]), 20, 3600)
    _rate("upload_ip", _client_key(request), 30, 3600)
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
    # count its current bytes against the user twice.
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
            "INSERT INTO talks (clone_id, user_id, text) VALUES (?, ?, ?)",
            (clone_id, user["id"], body.text.strip()),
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
            "SELECT text, created_at FROM talks WHERE clone_id = ? ORDER BY id ASC", (clone_id,)
        ).fetchall()
    finally:
        conn.close()
    lines = [f"# CloneMe Live - talk lines for {clone['name']}"]
    lines += [f"[{r['created_at']}] {r['text']}" for r in rows]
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


# ---------- frontend ----------

@app.get("/health")
def health():
    return {"ok": True, "app": "CloneMe Live"}


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
