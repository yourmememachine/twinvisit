"""TwinVisit Brain API — our own API, one key, best brain behind it.

POST /api/brain/chat            simple chat
POST /v1/chat/completions       OpenAI-compatible chat
GET  /v1/models                 model list
POST /api/brain/keys            create an API key (signed-in user)
GET  /api/brain/keys            list keys (prefix only, never the key)
DELETE /api/brain/keys/{id}     revoke a key
GET  /api/brain/docs            internal docs (auth required)

Auth: Authorization: Bearer <key>. Keys are generated server-side
(tv_live_...), shown once at creation, and stored only as SHA-256
hashes. A signed-in session token also works. Behind the API the
brain rotates free providers then the local brain, with instant
facts first; provider names and provider keys never leave the
server. Rate limited per key/user.
"""
import hashlib
import secrets
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import auth, brain, db, ratelimit

MODEL = "twinvisit-brain-1"
_KEY_PREFIX = "tv_live_"
_MAX_ACTIVE_KEYS = 5


def _ensure_table(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS brain_api_keys ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "user_id INTEGER NOT NULL REFERENCES users(id),"
        "name TEXT NOT NULL DEFAULT '',"
        "key_hash TEXT UNIQUE NOT NULL,"
        "prefix TEXT NOT NULL,"
        "created_at TEXT NOT NULL DEFAULT (datetime('now')),"
        "last_used_at TEXT,"
        "revoked_at TEXT)")


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _caller(authorization: str) -> dict:
    """Resolve Bearer API key or session token to a user, or 401."""
    token = auth._parse_bearer(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="API key required")
    if token.startswith(_KEY_PREFIX):
        conn = db.connect()
        try:
            _ensure_table(conn)
            row = conn.execute(
                "SELECT k.id AS key_id, u.id, u.email, u.display_name "
                "FROM brain_api_keys k JOIN users u ON u.id = k.user_id "
                "WHERE k.key_hash = ? AND k.revoked_at IS NULL",
                (_hash_key(token),)).fetchone()
            if row is None:
                raise HTTPException(status_code=401, detail="Invalid API key")
            conn.execute(
                "UPDATE brain_api_keys SET last_used_at = datetime('now') "
                "WHERE id = ?", (row["key_id"],))
            conn.commit()
            return {"id": row["id"], "email": row["email"],
                    "display_name": row["display_name"],
                    "rate_key": f"key:{row['key_id']}"}
        finally:
            conn.close()
    user = auth.current_user(authorization)
    user["rate_key"] = f"user:{user['id']}"
    return user


def _rate(caller: dict) -> None:
    if not ratelimit.allow("brain_api_min", caller["rate_key"], 30, 60):
        raise HTTPException(status_code=429,
                            detail="Too many requests. Please wait a minute.")
    if not ratelimit.allow("brain_api_day", caller["rate_key"], 1000, 86400):
        raise HTTPException(status_code=429,
                            detail="Daily Brain API limit reached.")


def _answer(question: str, language: str, history=None) -> tuple[str, str]:
    """(answer, source) — instant facts first, then the rotating
    brain, then an honest fallback. Never silent, never a
    provider name."""
    question = (question or "").strip()[:2000]
    if not question:
        raise HTTPException(status_code=422, detail="message is required")
    instant = brain.topic_answer(question, language or "en-US")
    if instant:
        return instant, "instant"
    out = brain.answer("Maya", [], question, history=history, demo=True, local_timeout=2,
                       reply_language=language or "")
    if out:
        return out, "brain"
    return ("I could not finish that answer just now. "
            "Please ask me again in a moment."), "fallback"


class BrainChatBody(BaseModel):
    message: str = Field(default="", max_length=2000)
    question: str = Field(default="", max_length=2000)
    language: str = Field(default="en-US", max_length=20)


class KeyBody(BaseModel):
    name: str = Field(default="", max_length=60)


class OpenAIMessage(BaseModel):
    role: str = Field(max_length=20)
    content: str = Field(default="", max_length=4000)


class OpenAIChatBody(BaseModel):
    model: str = Field(default=MODEL, max_length=80)
    messages: list[OpenAIMessage] = Field(min_length=1, max_length=40)
    language: str = Field(default="en-US", max_length=20)


_DOCS = """<!doctype html><meta charset=utf-8>
<title>TwinVisit Brain API</title>
<body style="font-family:system-ui;max-width:760px;margin:40px auto;padding:0 16px;line-height:1.55">
<h1>TwinVisit Brain API</h1>
<p>Our own API. One key, the best available brain behind it,
instant facts first, automatic rotation when a provider limit is
reached, local fallback last. Provider keys never leave the server.</p>
<h2>Auth</h2>
<p><code>Authorization: Bearer tv_live_...</code> — create a key with
<code>POST /api/brain/keys</code> while signed in. The key is shown
once; only its hash is stored. Rate limit: 30/minute, 1000/day per key.</p>
<h2>Simple chat</h2>
<pre>curl -X POST https://twinvisit.com/api/brain/chat \\
  -H "Authorization: Bearer tv_live_..." \\
  -H "Content-Type: application/json" \\
  -d '{"message":"What is the capital of India?","language":"en-US"}'</pre>
<pre>{"answer":"The capital of India is New Delhi.","source":"instant","model":"twinvisit-brain-1"}</pre>
<h2>OpenAI-compatible</h2>
<pre>curl -X POST https://twinvisit.com/v1/chat/completions \\
  -H "Authorization: Bearer tv_live_..." \\
  -H "Content-Type: application/json" \\
  -d '{"model":"twinvisit-brain-1","messages":[{"role":"user","content":"Hello"}]}'</pre>
<p>Works with any OpenAI client: base URL
<code>https://twinvisit.com/v1</code>, model
<code>twinvisit-brain-1</code>.</p>
<h2>Keys</h2>
<pre>POST   /api/brain/keys        {"name":"my app"}  (signed in)
GET    /api/brain/keys        list (prefix only)
DELETE /api/brain/keys/{id}   revoke</pre>
</body>"""


def build() -> APIRouter:
    router = APIRouter()

    @router.post("/api/brain/chat")
    def brain_chat(body: BrainChatBody,
                   authorization: str = Header(default="")):
        caller = _caller(authorization)
        _rate(caller)
        answer, source = _answer(body.message or body.question, body.language)
        return {"answer": answer, "source": source, "model": MODEL}

    @router.post("/v1/chat/completions")
    def openai_chat(body: OpenAIChatBody,
                    authorization: str = Header(default="")):
        caller = _caller(authorization)
        _rate(caller)
        history = [(("you" if m.role == "user" else "maya"), m.content)
                   for m in body.messages[:-1] if m.content]
        question = next((m.content for m in reversed(body.messages)
                         if m.role == "user"), "")
        answer, source = _answer(question, body.language, history=history)
        return {
            "id": "chatcmpl-" + secrets.token_hex(12),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": MODEL,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": answer},
                "finish_reason": "stop",
            }],
            "twinvisit_source": source,
        }

    @router.get("/v1/models")
    def models(authorization: str = Header(default="")):
        _caller(authorization)
        return {"object": "list",
                "data": [{"id": MODEL, "object": "model",
                          "owned_by": "twinvisit"}]}

    @router.post("/api/brain/keys")
    def create_key(body: KeyBody, request: Request,
                   user: dict = Depends(auth.current_user)):
        if not ratelimit.allow("brain_key_create", str(user["id"]), 10, 86400):
            raise HTTPException(status_code=429,
                                detail="Too many keys created today.")
        conn = db.connect()
        try:
            _ensure_table(conn)
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM brain_api_keys "
                "WHERE user_id = ? AND revoked_at IS NULL",
                (user["id"],)).fetchone()["n"]
            if active >= _MAX_ACTIVE_KEYS:
                raise HTTPException(
                    status_code=409,
                    detail=f"Maximum {_MAX_ACTIVE_KEYS} active keys. "
                           "Revoke one first.")
            key = _KEY_PREFIX + secrets.token_urlsafe(32)
            cur = conn.execute(
                "INSERT INTO brain_api_keys (user_id, name, key_hash, prefix) "
                "VALUES (?, ?, ?, ?)",
                (user["id"], body.name.strip(), _hash_key(key), key[:16]))
            conn.commit()
            return {"id": cur.lastrowid, "name": body.name.strip(),
                    "key": key, "prefix": key[:16],
                    "note": "Copy it now. It will not be shown again."}
        finally:
            conn.close()

    @router.get("/api/brain/keys")
    def list_keys(user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            _ensure_table(conn)
            rows = conn.execute(
                "SELECT id, name, prefix, created_at, last_used_at, "
                "revoked_at FROM brain_api_keys WHERE user_id = ? "
                "ORDER BY id DESC", (user["id"],)).fetchall()
            return {"keys": [dict(r) for r in rows]}
        finally:
            conn.close()

    @router.delete("/api/brain/keys/{key_id}")
    def revoke_key(key_id: int, user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            _ensure_table(conn)
            cur = conn.execute(
                "UPDATE brain_api_keys SET revoked_at = datetime('now') "
                "WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                (key_id, user["id"]))
            conn.commit()
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Key not found")
            return {"revoked": key_id}
        finally:
            conn.close()

    @router.get("/api/brain/docs", response_class=HTMLResponse)
    def docs(authorization: str = Header(default="")):
        _caller(authorization)
        return HTMLResponse(_DOCS)

    return router
