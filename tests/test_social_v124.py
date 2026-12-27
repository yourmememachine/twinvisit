"""WhatsApp-complete social v124: delete/pin/edit/react/star/forward
metadata, receipts, presence, archive/mute/block, encrypted
attachments, groups fanout, push triggers, call restart."""
import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HTML = (ROOT / "static/index.html").read_text()
JS = (ROOT / "static/app.js").read_text()
SW = (ROOT / "static/sw.js").read_text()

# Reuse the real-crypto helper from the v123 suite.
sys.path.insert(0, str(ROOT / "tests"))
from test_social_v123 import NODE_CRYPTO  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "BPublicKeyForTests")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private-for-tests")
    from app import db, mailer, ratelimit, routes_social
    ratelimit.reset()
    mailer.outbox.clear()
    db.init_db()
    pushes = []
    monkeypatch.setattr(routes_social, "send_push_to_user",
                        lambda uid, t, b, url="/": pushes.append(
                            (uid, t, b, url)))
    from app.main import app
    with TestClient(app) as c:
        c.pushes = pushes
        yield c


def _register(client, email):
    res = client.post("/api/auth/register", json={
        "email": email, "password": "correct horse battery",
        "display_name": email.split("@")[0], "age_confirmed": True})
    assert res.status_code == 201, res.text
    from app import mailer
    code = [m for m in mailer.outbox
            if m["to"] == email and m["purpose"] == "signup"][-1]["code"]
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": code})
    assert done.status_code == 201, done.text
    return done.json()["token"]


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _crypto(secret="hello secret world"):
    out = subprocess.run(["node", "-e", NODE_CRYPTO, secret],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _setup(client, token, username, pub):
    assert client.post("/api/social/username",
                       json={"username": username},
                       headers=_h(token)).status_code == 200
    assert client.post("/api/social/key", json={"public_key": pub},
                       headers=_h(token)).status_code == 200


def _pair(client):
    crypto = _crypto()
    tok_a = _register(client, "alice@example.com")
    tok_b = _register(client, "bob@example.com")
    _setup(client, tok_a, "alice", crypto["pubA"])
    _setup(client, tok_b, "bob", crypto["pubB"])
    return tok_a, tok_b, crypto


def _send(client, token, to, crypto, **extra):
    body = {"to_username": to, "ciphertext": crypto["ciphertext"],
            "nonce": crypto["nonce"], **extra}
    r = client.post("/api/social/messages", headers=_h(token), json=body)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_ui_and_turn_and_push_wiring():
    for i in ("social-push-btn", "social-presence-toggle",
              "social-receipts-toggle", "social-pinned-bar",
              "social-attach", "social-voice", "social-menu",
              "social-new-group", "social-show-archived",
              "social-call-speaker", "social-chat-search-input"):
        assert f'id="{i}"' in HTML, i
    assert "openrelay.metered.ca" in JS and "turn.bistri.com" in JS
    assert "relay.metered.ca" not in JS.replace("openrelay.metered.ca", "")
    assert "iceRestart" in JS and "remoteIceQueue" in JS
    assert "PushManager" in JS and "requestPermission" in JS
    assert 'addEventListener("push"' in SW
    assert 'addEventListener("notificationclick"' in SW
    assert "Home Screen" in HTML


def test_delete_pin_edit_react_star_reply_forward(client):
    tok_a, tok_b, crypto = _pair(client)
    mid = _send(client, tok_a, "bob", crypto)

    # Reply + pin + star + react by Bob.
    rid = _send(client, tok_b, "alice", crypto, reply_to_id=mid)
    r = client.get("/api/social/messages/bob", headers=_h(tok_a))
    reply = [m for m in r.json()["messages"] if m["id"] == rid][0]
    assert reply["reply_to_id"] == mid
    assert client.post(f"/api/social/messages/{mid}/pin",
                       json={"pinned": True},
                       headers=_h(tok_b)).status_code == 200
    assert client.post(f"/api/social/messages/{mid}/star",
                       json={"starred": True},
                       headers=_h(tok_b)).status_code == 200
    assert client.post(f"/api/social/messages/{mid}/react",
                       json={"emoji": "❤️"},
                       headers=_h(tok_b)).status_code == 200
    r = client.get("/api/social/messages/alice", headers=_h(tok_b))
    msg = [m for m in r.json()["messages"] if m["id"] == mid][0]
    assert msg["pinned"] and msg["starred"]
    assert msg["reactions"] == [{"emoji": "❤️", "count": 1, "mine": True}]
    assert r.json()["pinned"] == [mid]
    # Bad reaction refused; third party cannot act.
    assert client.post(f"/api/social/messages/{mid}/react",
                       json={"emoji": "💩"},
                       headers=_h(tok_b)).status_code == 400

    # Edit: sender only.
    assert client.post(f"/api/social/messages/{mid}/edit",
                       json={"ciphertext": crypto["ciphertext"],
                             "nonce": crypto["nonce"]},
                       headers=_h(tok_b)).status_code == 403
    assert client.post(f"/api/social/messages/{mid}/edit",
                       json={"ciphertext": crypto["ciphertext"],
                             "nonce": crypto["nonce"]},
                       headers=_h(tok_a)).status_code == 200
    r = client.get("/api/social/messages/bob", headers=_h(tok_a))
    assert [m for m in r.json()["messages"]
            if m["id"] == mid][0]["edited"] is True

    # Delete for me is per-user: Bob hides, Alice still sees.
    assert client.post(f"/api/social/messages/{mid}/delete",
                       json={"scope": "me"},
                       headers=_h(tok_b)).status_code == 200
    r = client.get("/api/social/messages/alice", headers=_h(tok_b))
    assert mid not in [m["id"] for m in r.json()["messages"]]
    r = client.get("/api/social/messages/bob", headers=_h(tok_a))
    assert mid in [m["id"] for m in r.json()["messages"]]

    # Delete for everyone: sender only, ciphertext wiped server-side.
    assert client.post(f"/api/social/messages/{rid}/delete",
                       json={"scope": "everyone"},
                       headers=_h(tok_a)).status_code == 403
    assert client.post(f"/api/social/messages/{mid}/delete",
                       json={"scope": "everyone"},
                       headers=_h(tok_a)).status_code == 200
    r = client.get("/api/social/messages/bob", headers=_h(tok_a))
    gone = [m for m in r.json()["messages"] if m["id"] == mid][0]
    assert gone["deleted_everyone"] and gone["ciphertext"] is None
    from app import db
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT ciphertext FROM social_messages WHERE id = ?",
            (mid,)).fetchone()
        assert row["ciphertext"] != crypto["ciphertext"]
    finally:
        conn.close()

    # Forward flag travels as metadata.
    fid = _send(client, tok_a, "bob", crypto, forwarded=True)
    r = client.get("/api/social/messages/alice", headers=_h(tok_b))
    assert [m for m in r.json()["messages"]
            if m["id"] == fid][0]["forwarded"] is True


def test_receipts_presence_archive_mute_block(client):
    tok_a, tok_b, crypto = _pair(client)
    mid = _send(client, tok_a, "bob", crypto)
    # Not delivered/read until Bob's device fetches.
    r = client.get("/api/social/messages/bob", headers=_h(tok_a))
    msg = [m for m in r.json()["messages"] if m["id"] == mid][0]
    assert msg["delivered"] is False and msg["read"] is False
    # Bob opens the chat: delivered + read, unread clears, presence on.
    r = client.get("/api/social/messages/alice", headers=_h(tok_b))
    assert r.json()["peer"]["online"] is True
    r = client.get("/api/social/messages/bob", headers=_h(tok_a))
    msg = [m for m in r.json()["messages"] if m["id"] == mid][0]
    assert msg["delivered"] is True and msg["read"] is True
    r = client.get("/api/social/conversations", headers=_h(tok_b))
    assert r.json()["conversations"][0]["unread"] == 0

    # Read receipts off: new message stays unread-ticked for Alice,
    # but Bob's unread count still clears for Bob.
    client.post("/api/social/settings", json={"read_receipts": False},
                headers=_h(tok_b))
    mid2 = _send(client, tok_a, "bob", crypto)
    client.get("/api/social/messages/alice", headers=_h(tok_b))
    r = client.get("/api/social/messages/bob", headers=_h(tok_a))
    msg2 = [m for m in r.json()["messages"] if m["id"] == mid2][0]
    assert msg2["delivered"] is True and msg2["read"] is False
    r = client.get("/api/social/conversations", headers=_h(tok_b))
    assert r.json()["conversations"][0]["unread"] == 0

    # Typing indicator.
    client.post("/api/social/chats/alice/typing", headers=_h(tok_b))
    r = client.get("/api/social/messages/bob", headers=_h(tok_a))
    assert r.json()["peer"]["typing"] is True

    # Presence privacy: Alice hides, Bob sees no online/last-seen.
    client.post("/api/social/settings", json={"presence_visible": False},
                headers=_h(tok_a))
    r = client.get("/api/social/messages/alice", headers=_h(tok_b))
    assert r.json()["peer"]["online"] is False
    assert r.json()["peer"]["last_seen"] is None

    # Archive + mute state.
    r = client.post("/api/social/chats/bob/state",
                    json={"archived": True, "muted": True},
                    headers=_h(tok_a))
    assert r.json() == {"ok": True, "archived": True,
                        "muted": True, "blocked": False}
    r = client.get("/api/social/conversations", headers=_h(tok_a))
    assert r.json()["conversations"][0]["archived"] is True
    assert r.json()["conversations"][0]["muted"] is True

    # Block: messages and calls refused both ways until unblocked.
    client.post("/api/social/chats/alice/state", json={"blocked": True},
                headers=_h(tok_b))
    r = client.post("/api/social/messages", headers=_h(tok_a), json={
        "to_username": "bob", "ciphertext": crypto["ciphertext"],
        "nonce": crypto["nonce"]})
    assert r.status_code == 403
    r = client.post("/api/social/calls", headers=_h(tok_a), json={
        "to_username": "bob", "kind": "audio",
        "offer": json.dumps({"type": "offer", "sdp": "v=0"})})
    assert r.status_code == 403
    client.post("/api/social/chats/alice/state", json={"blocked": False},
                headers=_h(tok_b))
    _send(client, tok_a, "bob", crypto)


def test_encrypted_attachment_roundtrip_and_authz(client):
    tok_a, tok_b, crypto = _pair(client)
    tok_c = _register(client, "carol@example.com")
    _setup(client, tok_c, "carol", crypto["pubA"])
    sealed = b"\x01" * 12 + b"sealed-bytes-not-plaintext"
    r = client.post("/api/social/attachments", headers=_h(tok_a),
                    data={"to_username": "bob"},
                    files={"file": ("sealed.bin", sealed,
                                    "application/octet-stream")})
    assert r.status_code == 200, r.text
    att_id = r.json()["id"]
    mid = _send(client, tok_a, "bob", crypto, kind="attachment",
                attachment_id=att_id)
    r = client.get("/api/social/messages/alice", headers=_h(tok_b))
    msg = [m for m in r.json()["messages"] if m["id"] == mid][0]
    assert msg["kind"] == "attachment" and msg["attachment_id"] == att_id
    # Bob downloads the sealed blob; Carol (third party) cannot.
    r = client.get(f"/api/social/attachments/{att_id}", headers=_h(tok_b))
    assert r.status_code == 200 and r.content == sealed
    assert client.get(f"/api/social/attachments/{att_id}",
                      headers=_h(tok_c)).status_code == 404
    # Delete for everyone removes the blob too.
    client.post(f"/api/social/messages/{mid}/delete",
                json={"scope": "everyone"}, headers=_h(tok_a))
    assert client.get(f"/api/social/attachments/{att_id}",
                      headers=_h(tok_b)).status_code == 404


def test_groups_fanout_and_push(client):
    tok_a, tok_b, crypto = _pair(client)
    tok_c = _register(client, "carol@example.com")
    _setup(client, tok_c, "carol", crypto["pubB"])
    r = client.post("/api/social/groups", headers=_h(tok_a), json={
        "name": "Family", "usernames": ["bob", "carol"]})
    assert r.status_code == 200, r.text
    gid = r.json()["id"]
    assert {m["username"] for m in r.json()["members"]} == \
        {"alice", "bob", "carol"}
    copies = [{"to_username": u, "ciphertext": crypto["ciphertext"],
               "nonce": crypto["nonce"]}
              for u in ("alice", "bob", "carol")]
    # Missing a member is refused (no silent exclusion).
    r = client.post(f"/api/social/groups/{gid}/messages",
                    headers=_h(tok_a), json={"copies": copies[:2]})
    assert r.status_code == 400
    r = client.post(f"/api/social/groups/{gid}/messages",
                    headers=_h(tok_a), json={"copies": copies})
    assert r.status_code == 200, r.text
    for tok in (tok_a, tok_b, tok_c):
        r = client.get(f"/api/social/groups/{gid}/messages",
                       headers=_h(tok))
        assert len(r.json()["messages"]) == 1
        assert r.json()["messages"][0]["from"] == "alice"
    # Push: subscribe, public key, message + call triggers generic.
    r = client.get("/api/social/push/public-key", headers=_h(tok_b))
    assert r.json()["public_key"] == "BPublicKeyForTests"
    r = client.post("/api/social/push/subscribe", headers=_h(tok_b), json={
        "endpoint": "https://push.example/sub1",
        "keys": {"p256dh": "BP256", "auth": "authsecret"}})
    assert r.status_code == 200
    client.pushes.clear()
    _send(client, tok_a, "bob", crypto)
    assert len(client.pushes) == 1
    _uid, title, body, _url = client.pushes[0]
    assert "hello secret" not in body and "@alice" in body
    r = client.post("/api/social/calls", headers=_h(tok_a), json={
        "to_username": "bob", "kind": "video",
        "offer": json.dumps({"type": "offer", "sdp": "v=0"})})
    assert r.status_code == 200
    assert any("Incoming video call" in p[2] for p in client.pushes)
    # Muted chat: no message push.
    client.post("/api/social/chats/alice/state", json={"muted": True},
                headers=_h(tok_b))
    client.pushes.clear()
    _send(client, tok_a, "bob", crypto)
    assert client.pushes == []
    # Unsubscribe.
    r = client.post("/api/social/push/unsubscribe", headers=_h(tok_b),
                    json={"endpoint": "https://push.example/sub1"})
    assert r.status_code == 200


def test_call_restart_handshake(client):
    tok_a, tok_b, crypto = _pair(client)
    r = client.post("/api/social/calls", headers=_h(tok_a), json={
        "to_username": "bob", "kind": "video",
        "offer": json.dumps({"type": "offer", "sdp": "v=0"})})
    call_id = r.json()["id"]
    client.post(f"/api/social/calls/{call_id}/answer", headers=_h(tok_b),
                json={"answer": json.dumps({"type": "answer", "sdp": "v=0"})})
    # Callee cannot drive restart; caller can, seq increments.
    r = client.post(f"/api/social/calls/{call_id}/restart",
                    headers=_h(tok_b), json={
                        "to_username": "alice",
                        "offer": json.dumps({"type": "offer", "sdp": "v=1"})})
    assert r.status_code == 409
    r = client.post(f"/api/social/calls/{call_id}/restart",
                    headers=_h(tok_a), json={
                        "to_username": "bob",
                        "offer": json.dumps({"type": "offer", "sdp": "v=1"})})
    assert r.status_code == 200 and r.json()["restart_seq"] == 1
    r = client.get(f"/api/social/calls/{call_id}", headers=_h(tok_b))
    assert "v=1" in r.json()["call"]["restart_offer"]
    r = client.post(f"/api/social/calls/{call_id}/restart-answer",
                    headers=_h(tok_b),
                    json={"answer": json.dumps({"type": "answer",
                                                 "sdp": "v=1"})})
    assert r.status_code == 200
    r = client.get(f"/api/social/calls/{call_id}", headers=_h(tok_a))
    assert "v=1" in r.json()["call"]["restart_answer"]
