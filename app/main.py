"""CloneMe Live server.

Storage-minimal by design:
- Mirror and Talk recordings are made in the browser and stay on the
  user's own device. The server has no video upload endpoint at all.
- The only files the server stores are a clone's small voice sample
  (capped, audio only) plus small profile rows in SQLite.
"""
import shutil
from pathlib import Path

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth, db, phrases

MAX_VOICE_SAMPLE_BYTES = 5 * 1024 * 1024  # 5 MB cap: samples stay small
AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".ogg", ".webm", ".aac"}

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(_app):
    db.init_db()
    yield


app = FastAPI(title="CloneMe Live", lifespan=_lifespan)


# ---------- request bodies ----------

class RegisterBody(BaseModel):
    email: str
    password: str = Field(min_length=8)
    display_name: str = ""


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
def register(body: RegisterBody):
    email = body.email.strip().lower()
    if "@" not in email or "." not in email:
        raise HTTPException(status_code=422, detail="Enter a valid email")
    conn = db.connect()
    try:
        try:
            cur = conn.execute(
                "INSERT INTO users (email, display_name, password_hash) VALUES (?, ?, ?)",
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
def login(body: LoginBody):
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (body.email.strip().lower(),)).fetchone()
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


# ---------- clones ----------

@app.post("/api/clones", status_code=201)
def create_clone(body: CloneBody, user: dict = Depends(auth.current_user)):
    phrase = phrases.new_phrase()
    conn = db.connect()
    try:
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
async def upload_voice_sample(clone_id: int, file: UploadFile = File(...), user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in AUDIO_SUFFIXES:
        raise HTTPException(status_code=422, detail="Voice sample must be an audio file")
    data = await file.read()
    if len(data) == 0:
        raise HTTPException(status_code=422, detail="Voice sample is empty")
    if len(data) > MAX_VOICE_SAMPLE_BYTES:
        raise HTTPException(status_code=413, detail="Voice sample is too large (5 MB max)")
    folder = db.uploads_dir(user["id"], clone_id)
    for old in folder.iterdir():
        old.unlink()
    target = folder / f"voice{ suffix}"
    target.write_bytes(data)
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE clones SET voice_sample_path = ?, voice_sample_name = ? WHERE id = ?",
            (str(target), file.filename, clone_id),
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
    return FileResponse(path, filename=clone.get("voice_sample_name") or Path(path).name)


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
        headers={"Content-Disposition": f'attachment; filename="clone-{clone_id}-talks.txt"'},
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
