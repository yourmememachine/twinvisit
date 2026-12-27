"""TwinVisit Messaging + Calls (people-to-people).

Messages are end-to-end encrypted on the devices: each account
publishes an ECDH P-256 public key, the private key never leaves
the device, and this server only ever stores ciphertext + nonce.
It cannot read a message, and there is no plaintext column to leak.

Calls are WebRTC peer-to-peer; this module is only the signaling
mailbox (offer / answer / ICE candidates by polling). Media never
touches the server. Free STUN only — calls between strict NATs
may fail to connect until a TURN relay exists; the UI says so.
"""
import base64
import re
import sqlite3
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import auth, db

_USERNAME_OK = re.compile(r"^[a-z0-9_.]{3,20}$")
_RESERVED = {"admin", "twinvisit", "maya", "support", "system", "root",
             "help", "official", "moderator", "security"}
_RING_SECONDS = 60


class UsernameBody(BaseModel):
    username: str = Field(max_length=40)


class KeyBody(BaseModel):
    public_key: str = Field(max_length=300)


class MessageBody(BaseModel):
    to_username: str = Field(max_length=40)
    ciphertext: str = Field(min_length=4, max_length=8000)
    nonce: str = Field(min_length=8, max_length=64)


class CallBody(BaseModel):
    to_username: str = Field(max_length=40)
    kind: str = Field(default="video", max_length=10)
    offer: str = Field(min_length=10, max_length=30000)


class AnswerBody(BaseModel):
    answer: str = Field(min_length=10, max_length=30000)


class IceBody(BaseModel):
    candidate: str = Field(min_length=2, max_length=2000)


def _clean_username(raw: str) -> str:
    name = (raw or "").strip().lower().lstrip("@")
    if not _USERNAME_OK.match(name) or name in _RESERVED:
        raise HTTPException(
            status_code=400,
            detail="Username must be 3-20 letters, numbers, dots or underscores.")
    return name


def _check_b64(value: str, lo: int, hi: int, what: str) -> None:
    try:
        raw = base64.b64decode(value, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail=f"Invalid {what}.")
    if not lo <= len(raw) <= hi:
        raise HTTPException(status_code=400, detail=f"Invalid {what}.")


def _peer(conn, username: str):
    return conn.execute(
        "SELECT id, username, display_name, public_key FROM users "
        "WHERE username = ?", (username,)).fetchone()


def build(rate) -> APIRouter:
    router = APIRouter(prefix="/api/social")

    @router.get("/me")
    def me(user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT username, display_name, public_key FROM users WHERE id = ?",
                (user["id"],)).fetchone()
        finally:
            conn.close()
        return {"username": row["username"], "display_name": row["display_name"],
                "public_key": row["public_key"]}

    @router.post("/username")
    def set_username(body: UsernameBody, user: dict = Depends(auth.current_user)):
        rate("social_username_user", str(user["id"]), 20, 3600)
        name = _clean_username(body.username)
        conn = db.connect()
        try:
            try:
                conn.execute("UPDATE users SET username = ? WHERE id = ?",
                             (name, user["id"]))
                conn.commit()
            except sqlite3.IntegrityError:
                raise HTTPException(status_code=409,
                                    detail="That username is taken.")
        finally:
            conn.close()
        return {"ok": True, "username": name}

    @router.post("/key")
    def set_key(body: KeyBody, user: dict = Depends(auth.current_user)):
        rate("social_key_user", str(user["id"]), 30, 3600)
        # An ECDH P-256 SPKI public key is 91 bytes; allow slack,
        # refuse anything that is not a plausible public key.
        _check_b64(body.public_key, 60, 160, "public key")
        conn = db.connect()
        try:
            conn.execute("UPDATE users SET public_key = ? WHERE id = ?",
                         (body.public_key, user["id"]))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    @router.get("/search")
    def search(q: str = Query(default="", max_length=40),
               user: dict = Depends(auth.current_user)):
        rate("social_search_user", str(user["id"]), 240, 3600)
        needle = q.strip().lower().lstrip("@")
        if len(needle) < 2:
            return {"users": []}
        like = "%" + needle.replace("%", "").replace("_", "") + "%"
        conn = db.connect()
        try:
            rows = conn.execute(
                "SELECT username, display_name, public_key FROM users "
                "WHERE username LIKE ? AND id != ? AND username IS NOT NULL "
                "ORDER BY username LIMIT 10", (like, user["id"])).fetchall()
        finally:
            conn.close()
        return {"users": [{"username": r["username"],
                           "display_name": r["display_name"],
                           "public_key": r["public_key"]} for r in rows]}

    @router.get("/conversations")
    def conversations(user: dict = Depends(auth.current_user)):
        rate("social_poll_user", str(user["id"]), 7200, 3600)
        conn = db.connect()
        try:
            rows = conn.execute(
                "SELECT u.username, u.display_name, u.public_key, "
                "MAX(m.id) AS last_id, MAX(m.created_at) AS last_at, "
                "SUM(CASE WHEN m.to_id = ? AND m.read_at IS NULL THEN 1 ELSE 0 END) AS unread "
                "FROM social_messages m JOIN users u ON u.id = "
                "CASE WHEN m.from_id = ? THEN m.to_id ELSE m.from_id END "
                "WHERE m.from_id = ? OR m.to_id = ? "
                "GROUP BY u.id ORDER BY last_id DESC LIMIT 100",
                (user["id"], user["id"], user["id"], user["id"])).fetchall()
        finally:
            conn.close()
        return {"conversations": [
            {"username": r["username"], "display_name": r["display_name"],
             "public_key": r["public_key"], "last_at": r["last_at"],
             "unread": r["unread"] or 0} for r in rows if r["username"]]}

    @router.post("/messages")
    def send_message(body: MessageBody, user: dict = Depends(auth.current_user)):
        rate("social_send_user", str(user["id"]), 600, 3600)
        name = _clean_username(body.to_username)
        _check_b64(body.ciphertext, 17, 6000, "message")
        _check_b64(body.nonce, 12, 12, "message nonce")
        conn = db.connect()
        try:
            peer = _peer(conn, name)
            if peer is None or peer["id"] == user["id"]:
                raise HTTPException(status_code=404, detail="User not found.")
            if not peer["public_key"]:
                raise HTTPException(
                    status_code=409,
                    detail="That person has not set up encrypted messages yet.")
            cur = conn.execute(
                "INSERT INTO social_messages (from_id, to_id, ciphertext, nonce) "
                "VALUES (?, ?, ?, ?)",
                (user["id"], peer["id"], body.ciphertext, body.nonce))
            conn.commit()
            return {"ok": True, "id": cur.lastrowid}
        finally:
            conn.close()

    @router.get("/messages/{username}")
    def get_messages(username: str, after_id: int = Query(default=0, ge=0),
                     user: dict = Depends(auth.current_user)):
        rate("social_poll_user", str(user["id"]), 7200, 3600)
        name = _clean_username(username)
        conn = db.connect()
        try:
            peer = _peer(conn, name)
            if peer is None or peer["id"] == user["id"]:
                raise HTTPException(status_code=404, detail="User not found.")
            rows = conn.execute(
                "SELECT id, from_id, ciphertext, nonce, created_at "
                "FROM social_messages WHERE id > ? AND "
                "((from_id = ? AND to_id = ?) OR (from_id = ? AND to_id = ?)) "
                "ORDER BY id ASC LIMIT 200",
                (after_id, user["id"], peer["id"], peer["id"], user["id"])).fetchall()
            conn.execute(
                "UPDATE social_messages SET read_at = datetime('now') "
                "WHERE to_id = ? AND from_id = ? AND read_at IS NULL",
                (user["id"], peer["id"]))
            conn.commit()
        finally:
            conn.close()
        return {"peer": {"username": peer["username"],
                         "display_name": peer["display_name"],
                         "public_key": peer["public_key"]},
                "messages": [{"id": r["id"], "from_me": r["from_id"] == user["id"],
                              "ciphertext": r["ciphertext"], "nonce": r["nonce"],
                              "at": r["created_at"]} for r in rows]}

    # ---------- call signaling (polling mailbox) ----------

    def _expire_stale(conn):
        conn.execute(
            "UPDATE social_calls SET status = 'missed' WHERE status = 'ringing' "
            "AND created_at < ?", (time.time() - _RING_SECONDS,))

    def _call_row(conn, call_id: int, user: dict):
        row = conn.execute(
            "SELECT c.*, fu.username AS from_name, tu.username AS to_name "
            "FROM social_calls c JOIN users fu ON fu.id = c.from_id "
            "JOIN users tu ON tu.id = c.to_id WHERE c.id = ?",
            (call_id,)).fetchone()
        if row is None or user["id"] not in (row["from_id"], row["to_id"]):
            raise HTTPException(status_code=404, detail="Call not found.")
        return row

    def _call_dict(row, user: dict):
        return {"id": row["id"], "kind": row["kind"], "status": row["status"],
                "from_me": row["from_id"] == user["id"],
                "peer": row["to_name"] if row["from_id"] == user["id"] else row["from_name"],
                "offer": row["offer"], "answer": row["answer"]}

    @router.post("/calls")
    def start_call(body: CallBody, user: dict = Depends(auth.current_user)):
        rate("social_call_user", str(user["id"]), 120, 3600)
        name = _clean_username(body.to_username)
        kind = body.kind if body.kind in ("audio", "video") else "video"
        conn = db.connect()
        try:
            peer = _peer(conn, name)
            if peer is None or peer["id"] == user["id"]:
                raise HTTPException(status_code=404, detail="User not found.")
            _expire_stale(conn)
            # One ringing call per caller: a new call replaces it.
            conn.execute(
                "UPDATE social_calls SET status = 'cancelled' "
                "WHERE from_id = ? AND status = 'ringing'", (user["id"],))
            cur = conn.execute(
                "INSERT INTO social_calls (from_id, to_id, kind, status, offer, created_at) "
                "VALUES (?, ?, ?, 'ringing', ?, ?)",
                (user["id"], peer["id"], kind, body.offer, time.time()))
            conn.commit()
            return {"ok": True, "id": cur.lastrowid}
        finally:
            conn.close()

    @router.get("/calls/incoming")
    def incoming(user: dict = Depends(auth.current_user)):
        rate("social_poll_user", str(user["id"]), 7200, 3600)
        conn = db.connect()
        try:
            _expire_stale(conn)
            conn.commit()
            row = conn.execute(
                "SELECT c.*, fu.username AS from_name, tu.username AS to_name "
                "FROM social_calls c JOIN users fu ON fu.id = c.from_id "
                "JOIN users tu ON tu.id = c.to_id "
                "WHERE c.to_id = ? AND c.status = 'ringing' "
                "ORDER BY c.id DESC LIMIT 1", (user["id"],)).fetchone()
        finally:
            conn.close()
        return {"call": _call_dict(row, user) if row else None}

    @router.get("/calls/{call_id}")
    def call_state(call_id: int, user: dict = Depends(auth.current_user)):
        rate("social_poll_user", str(user["id"]), 7200, 3600)
        conn = db.connect()
        try:
            _expire_stale(conn)
            conn.commit()
            row = _call_row(conn, call_id, user)
        finally:
            conn.close()
        return {"call": _call_dict(row, user)}

    @router.post("/calls/{call_id}/answer")
    def answer_call(call_id: int, body: AnswerBody,
                    user: dict = Depends(auth.current_user)):
        rate("social_call_user", str(user["id"]), 120, 3600)
        conn = db.connect()
        try:
            _expire_stale(conn)
            row = _call_row(conn, call_id, user)
            if row["to_id"] != user["id"] or row["status"] != "ringing":
                raise HTTPException(status_code=409, detail="Call is no longer ringing.")
            conn.execute(
                "UPDATE social_calls SET status = 'active', answer = ? WHERE id = ?",
                (body.answer, call_id))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    @router.post("/calls/{call_id}/decline")
    def decline_call(call_id: int, user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            row = _call_row(conn, call_id, user)
            if row["to_id"] != user["id"]:
                raise HTTPException(status_code=403, detail="Only the person called can decline.")
            conn.execute(
                "UPDATE social_calls SET status = 'declined' "
                "WHERE id = ? AND status = 'ringing'", (call_id,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    @router.post("/calls/{call_id}/end")
    def end_call(call_id: int, user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            _call_row(conn, call_id, user)
            conn.execute(
                "UPDATE social_calls SET status = 'ended' WHERE id = ? "
                "AND status IN ('ringing', 'active')", (call_id,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    @router.post("/calls/{call_id}/ice")
    def add_ice(call_id: int, body: IceBody,
                user: dict = Depends(auth.current_user)):
        rate("social_ice_user", str(user["id"]), 1200, 3600)
        conn = db.connect()
        try:
            row = _call_row(conn, call_id, user)
            if row["status"] not in ("ringing", "active"):
                raise HTTPException(status_code=409, detail="Call has ended.")
            cur = conn.execute(
                "INSERT INTO social_call_ice (call_id, from_id, candidate) "
                "VALUES (?, ?, ?)", (call_id, user["id"], body.candidate))
            conn.commit()
            return {"ok": True, "id": cur.lastrowid}
        finally:
            conn.close()

    @router.get("/calls/{call_id}/ice")
    def get_ice(call_id: int, after_id: int = Query(default=0, ge=0),
                user: dict = Depends(auth.current_user)):
        rate("social_poll_user", str(user["id"]), 7200, 3600)
        conn = db.connect()
        try:
            _call_row(conn, call_id, user)
            rows = conn.execute(
                "SELECT id, candidate FROM social_call_ice "
                "WHERE call_id = ? AND from_id != ? AND id > ? "
                "ORDER BY id ASC LIMIT 100",
                (call_id, user["id"], after_id)).fetchall()
        finally:
            conn.close()
        return {"candidates": [{"id": r["id"], "candidate": r["candidate"]}
                               for r in rows]}

    return router
