"""TwinVisit Messaging + Calls (people-to-people).

Messages are end-to-end encrypted on the devices: each account
publishes an ECDH P-256 public key, the private key never leaves
the device, and this server only ever stores ciphertext + nonce.
Attachments are encrypted on the device with a one-time key whose
only copy travels inside the encrypted message, so the stored
blob is unreadable here too. Group text is pairwise fanout: one
ciphertext copy per member, each sealed sender<->member.

Calls are WebRTC peer-to-peer; this module is only the signaling
mailbox (offer / answer / ICE candidates / restart by polling).
Media never touches the server. STUN plus free public demo TURN
relays are configured on the client; free relays can be busy or
down, so a call can still fail on the strictest networks.

Web Push: subscriptions live here, the VAPID private key lives
only in the server environment (hidden env file, never the repo),
and push bodies are generic ("New message") — never content.
"""
import base64
import json
import os
import re
import secrets
import sqlite3
import threading
import time

from fastapi import (APIRouter, Depends, File, Form, HTTPException,
                     Query, UploadFile)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import auth, db

_USERNAME_OK = re.compile(r"^[a-z0-9_.]{3,20}$")
_RESERVED = {"admin", "twinvisit", "maya", "support", "system", "root",
             "help", "official", "moderator", "security"}
_RING_SECONDS = 60
_EDIT_SECONDS = 15 * 60
_DELETE_EVERYONE_SECONDS = 48 * 3600
_ONLINE_SECONDS = 45
_MAX_ATTACHMENT = 16 * 1024 * 1024
_REACTIONS = {"❤️", "😂", "😮", "😢", "😡", "👍", "🙏"}


class UsernameBody(BaseModel):
    username: str = Field(max_length=40)


class KeyBody(BaseModel):
    public_key: str = Field(max_length=300)


class MessageBody(BaseModel):
    to_username: str = Field(max_length=40)
    ciphertext: str = Field(min_length=4, max_length=12000)
    nonce: str = Field(min_length=8, max_length=64)
    reply_to_id: int | None = None
    kind: str = Field(default="text", max_length=20)
    attachment_id: int | None = None
    forwarded: bool = False


class EditBody(BaseModel):
    ciphertext: str = Field(min_length=4, max_length=12000)
    nonce: str = Field(min_length=8, max_length=64)


class DeleteBody(BaseModel):
    scope: str = Field(max_length=10)  # "me" | "everyone"


class PinBody(BaseModel):
    pinned: bool = True


class StarBody(BaseModel):
    starred: bool = True


class ReactBody(BaseModel):
    emoji: str = Field(max_length=8)


class ChatStateBody(BaseModel):
    archived: bool | None = None
    muted: bool | None = None
    blocked: bool | None = None


class SettingsBody(BaseModel):
    presence_visible: bool | None = None
    read_receipts: bool | None = None


class CallBody(BaseModel):
    to_username: str = Field(max_length=40)
    kind: str = Field(default="video", max_length=10)
    offer: str = Field(min_length=10, max_length=30000)


class AnswerBody(BaseModel):
    answer: str = Field(min_length=10, max_length=30000)


class IceBody(BaseModel):
    candidate: str = Field(min_length=2, max_length=2000)


class PushSubBody(BaseModel):
    endpoint: str = Field(max_length=2000)
    keys: dict


class PushUnsubBody(BaseModel):
    endpoint: str = Field(max_length=2000)


class GroupBody(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    usernames: list[str] = Field(max_length=32)


class GroupCopy(BaseModel):
    to_username: str = Field(max_length=40)
    ciphertext: str = Field(min_length=4, max_length=12000)
    nonce: str = Field(min_length=8, max_length=64)


class GroupMessageBody(BaseModel):
    copies: list[GroupCopy] = Field(max_length=64)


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
        "SELECT id, username, display_name, public_key, last_seen, "
        "presence_visible FROM users WHERE username = ?",
        (username,)).fetchone()


def _state(conn, user_id: int, peer_id: int):
    row = conn.execute(
        "SELECT * FROM social_chat_state WHERE user_id = ? AND peer_id = ?",
        (user_id, peer_id)).fetchone()
    if row is None:
        conn.execute(
            "INSERT OR IGNORE INTO social_chat_state (user_id, peer_id) "
            "VALUES (?, ?)", (user_id, peer_id))
        row = conn.execute(
            "SELECT * FROM social_chat_state WHERE user_id = ? AND peer_id = ?",
            (user_id, peer_id)).fetchone()
    return row


def _blocked_either(conn, a: int, b: int) -> bool:
    row = conn.execute(
        "SELECT MAX(blocked) AS b FROM social_chat_state WHERE "
        "(user_id = ? AND peer_id = ?) OR (user_id = ? AND peer_id = ?)",
        (a, b, b, a)).fetchone()
    return bool(row and row["b"])


def _presence(conn, viewer_id: int, peer) -> dict:
    """Online/last-seen, honouring the peer's privacy switch and
    blocks (a blocked viewer sees nothing)."""
    hidden = not peer["presence_visible"]
    if not hidden:
        row = conn.execute(
            "SELECT blocked FROM social_chat_state "
            "WHERE user_id = ? AND peer_id = ?",
            (peer["id"], viewer_id)).fetchone()
        hidden = bool(row and row["blocked"])
    if hidden or not peer["last_seen"]:
        return {"online": False, "last_seen": None}
    return {"online": (time.time() - peer["last_seen"]) < _ONLINE_SECONDS,
            "last_seen": peer["last_seen"]}


def _typing(conn, viewer_id: int, peer_id: int) -> bool:
    row = conn.execute(
        "SELECT typing_until FROM social_chat_state "
        "WHERE user_id = ? AND peer_id = ?", (peer_id, viewer_id)).fetchone()
    return bool(row and row["typing_until"] > time.time())


# ---------- Web Push ----------

def _vapid():
    return (os.environ.get("VAPID_PRIVATE_KEY", ""),
            os.environ.get("VAPID_PUBLIC_KEY", ""))


def send_push_to_user(user_id: int, title: str, body: str,
                      url: str = "/") -> None:
    """Generic-body push to every device of one user. Runs in a
    thread; expired subscriptions are removed. Tests monkeypatch
    this function to capture triggers."""
    private, _public = _vapid()
    if not private:
        return

    def work():
        try:
            from pywebpush import WebPushException, webpush
        except Exception:
            return
        conn = db.connect()
        try:
            rows = conn.execute(
                "SELECT endpoint, p256dh, auth FROM push_subscriptions "
                "WHERE user_id = ?", (user_id,)).fetchall()
            payload = json.dumps({"title": title, "body": body, "url": url})
            for r in rows:
                try:
                    webpush(
                        subscription_info={
                            "endpoint": r["endpoint"],
                            "keys": {"p256dh": r["p256dh"],
                                     "auth": r["auth"]}},
                        data=payload,
                        vapid_private_key=private,
                        vapid_claims={
                            "sub": os.environ.get(
                                "VAPID_SUBJECT",
                                "mailto:admin@twinvisit.com")},
                        ttl=3600)
                except WebPushException as exc:
                    status = getattr(getattr(exc, "response", None),
                                     "status_code", None)
                    if status in (404, 410):
                        conn.execute(
                            "DELETE FROM push_subscriptions "
                            "WHERE endpoint = ?", (r["endpoint"],))
                except Exception:
                    pass
            conn.commit()
        finally:
            conn.close()

    threading.Thread(target=work, daemon=True).start()


def _push_message(peer_id: int, sender_name: str, conn) -> None:
    row = conn.execute(
        "SELECT muted FROM social_chat_state WHERE user_id = ? AND peer_id "
        "IN (SELECT id FROM users WHERE username = ?)",
        (peer_id, sender_name)).fetchone()
    if row and row["muted"]:
        return
    send_push_to_user(peer_id, "TwinVisit",
                      f"New message from @{sender_name}",
                      f"/?chat={sender_name}")


def build(rate) -> APIRouter:
    router = APIRouter(prefix="/api/social")

    @router.get("/me")
    def me(user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT username, display_name, public_key, "
                "presence_visible, read_receipts FROM users WHERE id = ?",
                (user["id"],)).fetchone()
            conn.execute("UPDATE users SET last_seen = ? WHERE id = ?",
                         (time.time(), user["id"]))
            conn.commit()
        finally:
            conn.close()
        return {"username": row["username"],
                "display_name": row["display_name"],
                "public_key": row["public_key"],
                "presence_visible": bool(row["presence_visible"]),
                "read_receipts": bool(row["read_receipts"])}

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
        _check_b64(body.public_key, 60, 160, "public key")
        conn = db.connect()
        try:
            conn.execute("UPDATE users SET public_key = ? WHERE id = ?",
                         (body.public_key, user["id"]))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    @router.post("/heartbeat")
    def heartbeat(user: dict = Depends(auth.current_user)):
        rate("social_poll_user", str(user["id"]), 7200, 3600)
        conn = db.connect()
        try:
            conn.execute("UPDATE users SET last_seen = ? WHERE id = ?",
                         (time.time(), user["id"]))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    @router.post("/settings")
    def settings(body: SettingsBody, user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            if body.presence_visible is not None:
                conn.execute(
                    "UPDATE users SET presence_visible = ? WHERE id = ?",
                    (1 if body.presence_visible else 0, user["id"]))
            if body.read_receipts is not None:
                conn.execute(
                    "UPDATE users SET read_receipts = ? WHERE id = ?",
                    (1 if body.read_receipts else 0, user["id"]))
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
                "SELECT id, username, display_name, public_key, last_seen, "
                "presence_visible FROM users WHERE username LIKE ? "
                "AND id != ? AND username IS NOT NULL "
                "ORDER BY username LIMIT 10", (like, user["id"])).fetchall()
            users = []
            for r in rows:
                pres = _presence(conn, user["id"], r)
                users.append({"username": r["username"],
                              "display_name": r["display_name"],
                              "public_key": r["public_key"],
                              "online": pres["online"]})
        finally:
            conn.close()
        return {"users": users}

    @router.get("/conversations")
    def conversations(user: dict = Depends(auth.current_user)):
        rate("social_poll_user", str(user["id"]), 7200, 3600)
        conn = db.connect()
        try:
            conn.execute("UPDATE users SET last_seen = ? WHERE id = ?",
                         (time.time(), user["id"]))
            # This device just received them: delivered ticks.
            conn.execute(
                "UPDATE social_messages SET delivered_at = ? "
                "WHERE to_id = ? AND delivered_at IS NULL",
                (time.time(), user["id"]))
            rows = conn.execute(
                "SELECT u.id, u.username, u.display_name, u.public_key, "
                "u.last_seen, u.presence_visible, MAX(m.id) AS last_id, "
                "MAX(m.created_at) AS last_at FROM social_messages m "
                "JOIN users u ON u.id = CASE WHEN m.from_id = ? "
                "THEN m.to_id ELSE m.from_id END "
                "WHERE m.from_id = ? OR m.to_id = ? "
                "GROUP BY u.id ORDER BY last_id DESC LIMIT 100",
                (user["id"], user["id"], user["id"])).fetchall()
            out = []
            for r in rows:
                if not r["username"]:
                    continue
                st = _state(conn, user["id"], r["id"])
                unread = conn.execute(
                    "SELECT COUNT(*) AS n FROM social_messages m "
                    "WHERE m.from_id = ? AND m.to_id = ? AND m.id > ? "
                    "AND m.deleted_everyone_at IS NULL AND NOT EXISTS "
                    "(SELECT 1 FROM social_message_hidden h "
                    "WHERE h.message_id = m.id AND h.user_id = ?)",
                    (r["id"], user["id"], st["last_read_id"],
                     user["id"])).fetchone()["n"]
                pres = _presence(conn, user["id"], r)
                out.append({
                    "username": r["username"],
                    "display_name": r["display_name"],
                    "public_key": r["public_key"],
                    "last_at": r["last_at"], "unread": unread,
                    "online": pres["online"],
                    "last_seen": pres["last_seen"],
                    "typing": _typing(conn, user["id"], r["id"]),
                    "archived": bool(st["archived"]),
                    "muted": bool(st["muted"]),
                    "blocked": bool(st["blocked"])})
            conn.commit()
        finally:
            conn.close()
        return {"conversations": out}

    @router.post("/chats/{username}/state")
    def chat_state(username: str, body: ChatStateBody,
                   user: dict = Depends(auth.current_user)):
        name = _clean_username(username)
        conn = db.connect()
        try:
            peer = _peer(conn, name)
            if peer is None or peer["id"] == user["id"]:
                raise HTTPException(status_code=404, detail="User not found.")
            _state(conn, user["id"], peer["id"])
            for field in ("archived", "muted", "blocked"):
                value = getattr(body, field)
                if value is not None:
                    conn.execute(
                        f"UPDATE social_chat_state SET {field} = ? "
                        "WHERE user_id = ? AND peer_id = ?",
                        (1 if value else 0, user["id"], peer["id"]))
            conn.commit()
            st = _state(conn, user["id"], peer["id"])
        finally:
            conn.close()
        return {"ok": True, "archived": bool(st["archived"]),
                "muted": bool(st["muted"]), "blocked": bool(st["blocked"])}

    @router.post("/chats/{username}/typing")
    def typing(username: str, user: dict = Depends(auth.current_user)):
        rate("social_typing_user", str(user["id"]), 3600, 3600)
        name = _clean_username(username)
        conn = db.connect()
        try:
            peer = _peer(conn, name)
            if peer is None or peer["id"] == user["id"]:
                raise HTTPException(status_code=404, detail="User not found.")
            _state(conn, user["id"], peer["id"])
            conn.execute(
                "UPDATE social_chat_state SET typing_until = ? "
                "WHERE user_id = ? AND peer_id = ?",
                (time.time() + 6, user["id"], peer["id"]))
            conn.execute("UPDATE users SET last_seen = ? WHERE id = ?",
                         (time.time(), user["id"]))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    # ---------- messages ----------

    def _message_dict(conn, r, user_id):
        reactions = conn.execute(
            "SELECT emoji, user_id FROM social_reactions "
            "WHERE message_id = ?", (r["id"],)).fetchall()
        agg = {}
        for x in reactions:
            entry = agg.setdefault(x["emoji"], {"emoji": x["emoji"],
                                                "count": 0, "mine": False})
            entry["count"] += 1
            entry["mine"] = entry["mine"] or x["user_id"] == user_id
        pinned = conn.execute(
            "SELECT 1 FROM social_message_pins WHERE message_id = ?",
            (r["id"],)).fetchone() is not None
        starred = conn.execute(
            "SELECT 1 FROM social_message_stars "
            "WHERE message_id = ? AND user_id = ?",
            (r["id"], user_id)).fetchone() is not None
        deleted = r["deleted_everyone_at"] is not None
        return {
            "id": r["id"], "from_me": r["from_id"] == user_id,
            "ciphertext": None if deleted else r["ciphertext"],
            "nonce": None if deleted else r["nonce"],
            "at": r["created_at"], "kind": r["kind"],
            "attachment_id": None if deleted else r["attachment_id"],
            "reply_to_id": r["reply_to_id"],
            "edited": r["edited_at"] is not None,
            "deleted_everyone": deleted,
            "forwarded": bool(r["forwarded"]),
            "delivered": r["delivered_at"] is not None,
            "read": r["read_at"] is not None,
            "pinned": pinned, "starred": starred,
            "reactions": list(agg.values())}

    def _own_message(conn, message_id: int, user_id: int):
        row = conn.execute(
            "SELECT * FROM social_messages WHERE id = ?",
            (message_id,)).fetchone()
        if row is None or user_id not in (row["from_id"], row["to_id"]):
            raise HTTPException(status_code=404, detail="Message not found.")
        return row

    @router.post("/messages")
    def send_message(body: MessageBody, user: dict = Depends(auth.current_user)):
        rate("social_send_user", str(user["id"]), 600, 3600)
        name = _clean_username(body.to_username)
        _check_b64(body.ciphertext, 17, 9000, "message")
        _check_b64(body.nonce, 12, 12, "message nonce")
        kind = body.kind if body.kind in ("text", "attachment") else "text"
        conn = db.connect()
        try:
            peer = _peer(conn, name)
            if peer is None or peer["id"] == user["id"]:
                raise HTTPException(status_code=404, detail="User not found.")
            if _blocked_either(conn, user["id"], peer["id"]):
                raise HTTPException(
                    status_code=403,
                    detail="Messages can't be sent in this chat.")
            if not peer["public_key"]:
                raise HTTPException(
                    status_code=409,
                    detail="That person has not set up encrypted messages yet.")
            if body.reply_to_id is not None:
                rep = conn.execute(
                    "SELECT id FROM social_messages WHERE id = ? AND "
                    "((from_id = ? AND to_id = ?) OR "
                    "(from_id = ? AND to_id = ?))",
                    (body.reply_to_id, user["id"], peer["id"],
                     peer["id"], user["id"])).fetchone()
                if rep is None:
                    raise HTTPException(status_code=400,
                                        detail="Reply target not found.")
            if body.attachment_id is not None:
                att = conn.execute(
                    "SELECT id FROM social_attachments WHERE id = ? "
                    "AND from_id = ? AND to_id = ?",
                    (body.attachment_id, user["id"], peer["id"])).fetchone()
                if att is None:
                    raise HTTPException(status_code=400,
                                        detail="Attachment not found.")
                kind = "attachment"
            cur = conn.execute(
                "INSERT INTO social_messages (from_id, to_id, ciphertext, "
                "nonce, reply_to_id, kind, attachment_id, forwarded) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (user["id"], peer["id"], body.ciphertext, body.nonce,
                 body.reply_to_id, kind, body.attachment_id,
                 1 if body.forwarded else 0))
            me_row = conn.execute(
                "SELECT username FROM users WHERE id = ?",
                (user["id"],)).fetchone()
            conn.commit()
            _push_message(peer["id"], me_row["username"] or "someone", conn)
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
            base = (
                "SELECT m.* FROM social_messages m WHERE "
                "((m.from_id = ? AND m.to_id = ?) OR "
                "(m.from_id = ? AND m.to_id = ?)) AND NOT EXISTS "
                "(SELECT 1 FROM social_message_hidden h "
                "WHERE h.message_id = m.id AND h.user_id = ?) ")
            params = (user["id"], peer["id"], peer["id"], user["id"],
                      user["id"])
            if after_id:
                rows = conn.execute(
                    base + "AND m.id > ? ORDER BY m.id ASC LIMIT 200",
                    params + (after_id,)).fetchall()
            else:
                rows = list(reversed(conn.execute(
                    base + "ORDER BY m.id DESC LIMIT 200",
                    params).fetchall()))
            now = time.time()
            conn.execute("UPDATE users SET last_seen = ? WHERE id = ?",
                         (now, user["id"]))
            conn.execute(
                "UPDATE social_messages SET delivered_at = ? "
                "WHERE to_id = ? AND from_id = ? AND delivered_at IS NULL",
                (now, user["id"], peer["id"]))
            st = _state(conn, user["id"], peer["id"])
            if rows:
                last = max(r["id"] for r in rows)
                if last > st["last_read_id"]:
                    conn.execute(
                        "UPDATE social_chat_state SET last_read_id = ? "
                        "WHERE user_id = ? AND peer_id = ?",
                        (last, user["id"], peer["id"]))
            me_row = conn.execute(
                "SELECT read_receipts FROM users WHERE id = ?",
                (user["id"],)).fetchone()
            if me_row["read_receipts"]:
                conn.execute(
                    "UPDATE social_messages SET read_at = datetime('now') "
                    "WHERE to_id = ? AND from_id = ? AND read_at IS NULL",
                    (user["id"], peer["id"]))
            pinned = [r["message_id"] for r in conn.execute(
                "SELECT p.message_id FROM social_message_pins p "
                "JOIN social_messages m ON m.id = p.message_id WHERE "
                "((m.from_id = ? AND m.to_id = ?) OR "
                "(m.from_id = ? AND m.to_id = ?)) "
                "AND m.deleted_everyone_at IS NULL",
                (user["id"], peer["id"], peer["id"], user["id"])).fetchall()]
            pres = _presence(conn, user["id"], peer)
            st = _state(conn, user["id"], peer["id"])
            messages = [_message_dict(conn, r, user["id"]) for r in rows]
            conn.commit()
        finally:
            conn.close()
        return {"peer": {"username": peer["username"],
                         "display_name": peer["display_name"],
                         "public_key": peer["public_key"],
                         "online": pres["online"],
                         "last_seen": pres["last_seen"],
                         "typing": _typing_peer(peer["id"], user["id"]),
                         "archived": bool(st["archived"]),
                         "muted": bool(st["muted"]),
                         "blocked": bool(st["blocked"])},
                "pinned": pinned,
                "messages": messages}

    def _typing_peer(peer_id: int, viewer_id: int) -> bool:
        conn = db.connect()
        try:
            return _typing(conn, viewer_id, peer_id)
        finally:
            conn.close()

    @router.post("/messages/{message_id}/delete")
    def delete_message(message_id: int, body: DeleteBody,
                       user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            row = _own_message(conn, message_id, user["id"])
            if body.scope == "me":
                # Per-user hide: the other side keeps their copy.
                conn.execute(
                    "INSERT OR IGNORE INTO social_message_hidden "
                    "(message_id, user_id) VALUES (?, ?)",
                    (message_id, user["id"]))
            elif body.scope == "everyone":
                if row["from_id"] != user["id"]:
                    raise HTTPException(
                        status_code=403,
                        detail="Only the sender can delete for everyone.")
                created = _created_epoch(row["created_at"])
                if time.time() - created > _DELETE_EVERYONE_SECONDS:
                    raise HTTPException(
                        status_code=409,
                        detail="Too late to delete for everyone.")
                # Overwrite the ciphertext so the content is gone
                # from the server, not merely hidden.
                junk = base64.b64encode(secrets.token_bytes(32)).decode()
                conn.execute(
                    "UPDATE social_messages SET deleted_everyone_at = ?, "
                    "ciphertext = ?, attachment_id = NULL WHERE id = ?",
                    (time.time(), junk, message_id))
                conn.execute(
                    "DELETE FROM social_message_pins WHERE message_id = ?",
                    (message_id,))
                if row["attachment_id"]:
                    _delete_attachment(conn, row["attachment_id"])
            else:
                raise HTTPException(status_code=400, detail="Unknown scope.")
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    @router.post("/messages/{message_id}/edit")
    def edit_message(message_id: int, body: EditBody,
                     user: dict = Depends(auth.current_user)):
        _check_b64(body.ciphertext, 17, 9000, "message")
        _check_b64(body.nonce, 12, 12, "message nonce")
        conn = db.connect()
        try:
            row = _own_message(conn, message_id, user["id"])
            if row["from_id"] != user["id"]:
                raise HTTPException(status_code=403,
                                    detail="Only the sender can edit.")
            if row["deleted_everyone_at"] is not None or row["kind"] != "text":
                raise HTTPException(status_code=409,
                                    detail="This message can't be edited.")
            if time.time() - _created_epoch(row["created_at"]) > _EDIT_SECONDS:
                raise HTTPException(
                    status_code=409,
                    detail="Messages can be edited for 15 minutes.")
            conn.execute(
                "UPDATE social_messages SET ciphertext = ?, nonce = ?, "
                "edited_at = ? WHERE id = ?",
                (body.ciphertext, body.nonce, time.time(), message_id))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    @router.post("/messages/{message_id}/pin")
    def pin_message(message_id: int, body: PinBody,
                    user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            _own_message(conn, message_id, user["id"])
            if body.pinned:
                conn.execute(
                    "INSERT OR REPLACE INTO social_message_pins "
                    "(message_id, pinned_by, created_at) VALUES (?, ?, ?)",
                    (message_id, user["id"], time.time()))
            else:
                conn.execute(
                    "DELETE FROM social_message_pins WHERE message_id = ?",
                    (message_id,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "pinned": body.pinned}

    @router.post("/messages/{message_id}/star")
    def star_message(message_id: int, body: StarBody,
                     user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            _own_message(conn, message_id, user["id"])
            if body.starred:
                conn.execute(
                    "INSERT OR IGNORE INTO social_message_stars "
                    "(message_id, user_id) VALUES (?, ?)",
                    (message_id, user["id"]))
            else:
                conn.execute(
                    "DELETE FROM social_message_stars "
                    "WHERE message_id = ? AND user_id = ?",
                    (message_id, user["id"]))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "starred": body.starred}

    @router.post("/messages/{message_id}/react")
    def react_message(message_id: int, body: ReactBody,
                      user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            _own_message(conn, message_id, user["id"])
            if body.emoji == "":
                conn.execute(
                    "DELETE FROM social_reactions "
                    "WHERE message_id = ? AND user_id = ?",
                    (message_id, user["id"]))
            elif body.emoji in _REACTIONS:
                conn.execute(
                    "INSERT OR REPLACE INTO social_reactions "
                    "(message_id, user_id, emoji) VALUES (?, ?, ?)",
                    (message_id, user["id"], body.emoji))
            else:
                raise HTTPException(status_code=400,
                                    detail="Unknown reaction.")
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    # ---------- attachments (encrypted blobs) ----------

    def _attachment_dir():
        folder = db.data_dir() / "social_attachments"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        return folder

    def _delete_attachment(conn, attachment_id: int) -> None:
        row = conn.execute(
            "SELECT storage_name FROM social_attachments WHERE id = ?",
            (attachment_id,)).fetchone()
        if row:
            try:
                (_attachment_dir() / row["storage_name"]).unlink()
            except OSError:
                pass
            conn.execute("DELETE FROM social_attachments WHERE id = ?",
                         (attachment_id,))

    @router.post("/attachments")
    async def upload_attachment(
            to_username: str = Form(max_length=40),
            file: UploadFile = File(...),
            user: dict = Depends(auth.current_user)):
        rate("social_attach_user", str(user["id"]), 120, 3600)
        name = _clean_username(to_username)
        data = await file.read(_MAX_ATTACHMENT + 1)
        if len(data) > _MAX_ATTACHMENT:
            raise HTTPException(
                status_code=413,
                detail="That file is too big — 16 MB max in messages.")
        if len(data) < 29:  # nonce + tag + at least a byte
            raise HTTPException(status_code=400, detail="Empty file.")
        conn = db.connect()
        try:
            peer = _peer(conn, name)
            if peer is None or peer["id"] == user["id"]:
                raise HTTPException(status_code=404, detail="User not found.")
            if _blocked_either(conn, user["id"], peer["id"]):
                raise HTTPException(
                    status_code=403,
                    detail="Messages can't be sent in this chat.")
            storage_name = secrets.token_hex(16) + ".bin"
            path = _attachment_dir() / storage_name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            cur = conn.execute(
                "INSERT INTO social_attachments (from_id, to_id, "
                "storage_name, size, created_at) VALUES (?, ?, ?, ?, ?)",
                (user["id"], peer["id"], storage_name, len(data),
                 time.time()))
            conn.commit()
            return {"ok": True, "id": cur.lastrowid, "size": len(data)}
        finally:
            conn.close()

    @router.get("/attachments/{attachment_id}")
    def download_attachment(attachment_id: int,
                            user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            row = conn.execute(
                "SELECT * FROM social_attachments WHERE id = ?",
                (attachment_id,)).fetchone()
            if row is None or user["id"] not in (row["from_id"],
                                                 row["to_id"]):
                raise HTTPException(status_code=404,
                                    detail="Attachment not found.")
            path = _attachment_dir() / row["storage_name"]
            if not path.exists():
                raise HTTPException(status_code=404,
                                    detail="Attachment not found.")
        finally:
            conn.close()
        return FileResponse(path, media_type="application/octet-stream")

    # ---------- groups (pairwise fanout) ----------

    def _group_members(conn, group_id: int):
        return conn.execute(
            "SELECT u.id, u.username, u.display_name, u.public_key "
            "FROM social_group_members gm JOIN users u ON u.id = gm.user_id "
            "WHERE gm.group_id = ? ORDER BY u.username",
            (group_id,)).fetchall()

    def _require_member(conn, group_id: int, user_id: int):
        row = conn.execute(
            "SELECT g.* FROM social_groups g JOIN social_group_members gm "
            "ON gm.group_id = g.id WHERE g.id = ? AND gm.user_id = ?",
            (group_id, user_id)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Group not found.")
        return row

    @router.post("/groups")
    def create_group(body: GroupBody, user: dict = Depends(auth.current_user)):
        rate("social_group_user", str(user["id"]), 60, 3600)
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Name the group.")
        conn = db.connect()
        try:
            member_ids = {user["id"]}
            for raw in body.usernames:
                peer = _peer(conn, _clean_username(raw))
                if peer is None:
                    raise HTTPException(
                        status_code=404,
                        detail=f"User @{raw} not found.")
                if not peer["public_key"]:
                    raise HTTPException(
                        status_code=409,
                        detail=f"@{peer['username']} has not set up "
                               "encrypted messages yet.")
                member_ids.add(peer["id"])
            if len(member_ids) < 2:
                raise HTTPException(
                    status_code=400,
                    detail="Add at least one person to the group.")
            cur = conn.execute(
                "INSERT INTO social_groups (name, created_by, created_at) "
                "VALUES (?, ?, ?)", (name, user["id"], time.time()))
            gid = cur.lastrowid
            for mid in member_ids:
                conn.execute(
                    "INSERT INTO social_group_members "
                    "(group_id, user_id, joined_at) VALUES (?, ?, ?)",
                    (gid, mid, time.time()))
            conn.commit()
            members = _group_members(conn, gid)
        finally:
            conn.close()
        return {"ok": True, "id": gid, "name": name,
                "members": [{"username": m["username"],
                             "display_name": m["display_name"],
                             "public_key": m["public_key"]}
                            for m in members]}

    @router.get("/groups")
    def list_groups(user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            rows = conn.execute(
                "SELECT g.id, g.name, g.created_by, "
                "(SELECT MAX(created_at) FROM social_group_messages "
                "WHERE group_id = g.id AND to_id = ?) AS last_at "
                "FROM social_groups g JOIN social_group_members gm "
                "ON gm.group_id = g.id WHERE gm.user_id = ? "
                "ORDER BY g.id DESC LIMIT 50",
                (user["id"], user["id"])).fetchall()
            out = []
            for r in rows:
                members = _group_members(conn, r["id"])
                out.append({
                    "id": r["id"], "name": r["name"],
                    "last_at": r["last_at"],
                    "members": [{"username": m["username"],
                                 "display_name": m["display_name"],
                                 "public_key": m["public_key"]}
                                for m in members]})
        finally:
            conn.close()
        return {"groups": out}

    @router.get("/groups/{group_id}/messages")
    def group_messages(group_id: int,
                       user: dict = Depends(auth.current_user)):
        rate("social_poll_user", str(user["id"]), 7200, 3600)
        conn = db.connect()
        try:
            group = _require_member(conn, group_id, user["id"])
            rows = list(reversed(conn.execute(
                "SELECT gm.*, u.username AS from_name "
                "FROM social_group_messages gm "
                "JOIN users u ON u.id = gm.from_id "
                "WHERE gm.group_id = ? AND gm.to_id = ? "
                "ORDER BY gm.id DESC LIMIT 200",
                (group_id, user["id"])).fetchall()))
            members = _group_members(conn, group_id)
        finally:
            conn.close()
        return {"group": {"id": group["id"], "name": group["name"],
                          "members": [
                              {"username": m["username"],
                               "display_name": m["display_name"],
                               "public_key": m["public_key"]}
                              for m in members]},
                "messages": [{"id": r["id"],
                              "from_me": r["from_id"] == user["id"],
                              "from": r["from_name"],
                              "ciphertext": r["ciphertext"],
                              "nonce": r["nonce"], "at": r["created_at"]}
                             for r in rows]}

    @router.post("/groups/{group_id}/messages")
    def send_group_message(group_id: int, body: GroupMessageBody,
                           user: dict = Depends(auth.current_user)):
        rate("social_send_user", str(user["id"]), 600, 3600)
        conn = db.connect()
        try:
            _require_member(conn, group_id, user["id"])
            members = {m["username"]: m
                       for m in _group_members(conn, group_id)}
            # Every member gets a copy — no silent exclusion.
            if {c.to_username.lower().lstrip("@")
                    for c in body.copies} != set(members):
                raise HTTPException(
                    status_code=400,
                    detail="Group message must reach every member.")
            now = time.time()
            for copy in body.copies:
                _check_b64(copy.ciphertext, 17, 9000, "message")
                _check_b64(copy.nonce, 12, 12, "message nonce")
                conn.execute(
                    "INSERT INTO social_group_messages (group_id, from_id, "
                    "to_id, ciphertext, nonce, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (group_id, user["id"],
                     members[copy.to_username.lower().lstrip("@")]["id"],
                     copy.ciphertext, copy.nonce, now))
            me_row = conn.execute(
                "SELECT username FROM users WHERE id = ?",
                (user["id"],)).fetchone()
            conn.commit()
            for m in members.values():
                if m["id"] != user["id"]:
                    send_push_to_user(
                        m["id"], "TwinVisit",
                        f"New group message from @{me_row['username']}",
                        "/?chat=group")
        finally:
            conn.close()
        return {"ok": True}

    # ---------- Web Push subscriptions ----------

    @router.get("/push/public-key")
    def push_public_key(user: dict = Depends(auth.current_user)):
        _private, public = _vapid()
        return {"public_key": public or None}

    @router.post("/push/subscribe")
    def push_subscribe(body: PushSubBody,
                       user: dict = Depends(auth.current_user)):
        rate("social_push_user", str(user["id"]), 60, 3600)
        if not body.endpoint.startswith("https://"):
            raise HTTPException(status_code=400, detail="Bad endpoint.")
        p256dh = str(body.keys.get("p256dh", ""))
        auth_key = str(body.keys.get("auth", ""))
        if not p256dh or not auth_key or len(p256dh) > 300 \
                or len(auth_key) > 100:
            raise HTTPException(status_code=400, detail="Bad keys.")
        conn = db.connect()
        try:
            conn.execute(
                "INSERT INTO push_subscriptions (user_id, endpoint, "
                "p256dh, auth, created_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(endpoint) DO UPDATE SET user_id = excluded.user_id, "
                "p256dh = excluded.p256dh, auth = excluded.auth",
                (user["id"], body.endpoint, p256dh, auth_key, time.time()))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    @router.post("/push/unsubscribe")
    def push_unsubscribe(body: PushUnsubBody,
                         user: dict = Depends(auth.current_user)):
        conn = db.connect()
        try:
            conn.execute(
                "DELETE FROM push_subscriptions "
                "WHERE endpoint = ? AND user_id = ?",
                (body.endpoint, user["id"]))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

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
                "peer": row["to_name"] if row["from_id"] == user["id"]
                else row["from_name"],
                "offer": row["offer"], "answer": row["answer"],
                "restart_offer": row["restart_offer"],
                "restart_answer": row["restart_answer"],
                "restart_seq": row["restart_seq"]}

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
            if _blocked_either(conn, user["id"], peer["id"]):
                raise HTTPException(
                    status_code=403,
                    detail="Calls can't be made in this chat.")
            _expire_stale(conn)
            conn.execute(
                "UPDATE social_calls SET status = 'cancelled' "
                "WHERE from_id = ? AND status = 'ringing'", (user["id"],))
            cur = conn.execute(
                "INSERT INTO social_calls (from_id, to_id, kind, status, "
                "offer, created_at) VALUES (?, ?, ?, 'ringing', ?, ?)",
                (user["id"], peer["id"], kind, body.offer, time.time()))
            me_row = conn.execute(
                "SELECT username FROM users WHERE id = ?",
                (user["id"],)).fetchone()
            conn.commit()
            send_push_to_user(
                peer["id"], "TwinVisit",
                f"Incoming {kind} call from @{me_row['username']}",
                "/?call=1")
            return {"ok": True, "id": cur.lastrowid}
        finally:
            conn.close()

    @router.get("/calls/incoming")
    def incoming(user: dict = Depends(auth.current_user)):
        rate("social_poll_user", str(user["id"]), 7200, 3600)
        conn = db.connect()
        try:
            conn.execute("UPDATE users SET last_seen = ? WHERE id = ?",
                         (time.time(), user["id"]))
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
                raise HTTPException(status_code=409,
                                    detail="Call is no longer ringing.")
            conn.execute(
                "UPDATE social_calls SET status = 'active', answer = ? "
                "WHERE id = ?", (body.answer, call_id))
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
                raise HTTPException(
                    status_code=403,
                    detail="Only the person called can decline.")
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

    @router.post("/calls/{call_id}/restart")
    def restart_call(call_id: int, body: CallBody,
                     user: dict = Depends(auth.current_user)):
        """ICE restart: caller sends a fresh offer on the same call."""
        rate("social_call_user", str(user["id"]), 120, 3600)
        conn = db.connect()
        try:
            row = _call_row(conn, call_id, user)
            if row["from_id"] != user["id"] or row["status"] != "active":
                raise HTTPException(status_code=409,
                                    detail="Call is not active.")
            conn.execute(
                "UPDATE social_calls SET restart_offer = ?, "
                "restart_answer = NULL, restart_seq = restart_seq + 1 "
                "WHERE id = ?", (body.offer, call_id))
            conn.commit()
            seq = conn.execute(
                "SELECT restart_seq FROM social_calls WHERE id = ?",
                (call_id,)).fetchone()["restart_seq"]
        finally:
            conn.close()
        return {"ok": True, "restart_seq": seq}

    @router.post("/calls/{call_id}/restart-answer")
    def restart_answer(call_id: int, body: AnswerBody,
                       user: dict = Depends(auth.current_user)):
        rate("social_call_user", str(user["id"]), 120, 3600)
        conn = db.connect()
        try:
            row = _call_row(conn, call_id, user)
            if row["to_id"] != user["id"] or row["status"] != "active" \
                    or not row["restart_offer"]:
                raise HTTPException(status_code=409,
                                    detail="No restart is waiting.")
            conn.execute(
                "UPDATE social_calls SET restart_answer = ? WHERE id = ?",
                (body.answer, call_id))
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


def _created_epoch(created_at: str) -> float:
    """social_messages.created_at is SQLite datetime('now') (UTC)."""
    import calendar
    import datetime
    try:
        dt = datetime.datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S")
        return calendar.timegm(dt.timetuple())
    except Exception:
        return time.time()
