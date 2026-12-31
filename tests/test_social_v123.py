"""Messaging + Calls v123: real E2EE exchange, ciphertext-only
server storage, username/search, call signaling state machine."""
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
CSS = (ROOT / "static/style.css").read_text()

NODE_CRYPTO = r"""
const subtle = crypto.subtle;
const b64 = (buf) => Buffer.from(buf).toString("base64");
async function makeKeys() {
  const pair = await subtle.generateKey(
    { name: "ECDH", namedCurve: "P-256" }, true, ["deriveBits"]);
  return { pair, pub: b64(await subtle.exportKey("spki", pair.publicKey)) };
}
async function derive(mine, peerPub) {
  const peer = await subtle.importKey("spki", Buffer.from(peerPub, "base64"),
    { name: "ECDH", namedCurve: "P-256" }, false, []);
  const bits = await subtle.deriveBits(
    { name: "ECDH", public: peer }, mine.pair.privateKey, 256);
  const hkdf = await subtle.importKey("raw", bits, "HKDF", false, ["deriveKey"]);
  const pairStr = [mine.pub, peerPub].sort().join(".");
  const salt = await subtle.digest("SHA-256", new TextEncoder().encode(pairStr));
  return subtle.deriveKey({ name: "HKDF", hash: "SHA-256", salt,
    info: new TextEncoder().encode("twinvisit-msg-v1") },
    hkdf, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
}
(async () => {
  const a = await makeKeys(), b = await makeKeys();
  const keyA = await derive(a, b.pub), keyB = await derive(b, a.pub);
  const nonce = crypto.getRandomValues(new Uint8Array(12));
  const cipher = await subtle.encrypt({ name: "AES-GCM", iv: nonce }, keyA,
    new TextEncoder().encode(process.argv[1]));
  const plain = await subtle.decrypt({ name: "AES-GCM", iv: nonce }, keyB, cipher);
  console.log(JSON.stringify({ pubA: a.pub, pubB: b.pub,
    ciphertext: b64(cipher), nonce: b64(nonce),
    decrypted: new TextDecoder().decode(plain) }));
})();
"""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    from app import db, mailer, ratelimit
    ratelimit.reset()
    mailer.outbox.clear()
    db.init_db()
    from app.main import app
    with TestClient(app) as c:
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


def _setup(client, token, username, pub):
    r = client.post("/api/social/username", json={"username": username},
                    headers=_h(token))
    assert r.status_code == 200, r.text
    r = client.post("/api/social/key", json={"public_key": pub},
                    headers=_h(token))
    assert r.status_code == 200, r.text


def test_shell_128_and_ui():
    assert "SHELL_VERSION = 128" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 128" in JS
    assert "twinvisit-shell-v128" in (ROOT / "static/sw.js").read_text()
    for i in ("view-social", "home-messages", "social-search",
              "social-conversations", "social-messages", "social-input",
              "social-call-overlay", "social-call-accept",
              "social-call-mute", "social-call-camera", "social-call-end"):
        assert f'id="{i}"' in HTML, i
    assert 'data-go="social"' in HTML
    # Real crypto, no placeholder plaintext encoding.
    assert "ECDH" in JS and "AES-GCM" in JS and "HKDF" in JS
    assert "indexedDB" in JS and "stun:stun.l.google.com" in JS
    assert "social-msg" in CSS
    assert "/logo-mark.webp" in HTML and "icon-192.png" in HTML  # v126 infinity-heart logo
    # v128: Messages clutter gone, settings behind gear
    assert "Private chats and calls" not in HTML
    assert 'id="social-me"' not in HTML
    assert 'id="social-settings-btn"' in HTML
    assert "Type a message..." in HTML


def test_e2ee_exchange_and_no_plaintext_on_server(client):
    secret = "meet at the lake at dawn 12345"
    out = subprocess.run(["node", "-e", NODE_CRYPTO, secret],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    crypto = json.loads(out.stdout)
    assert crypto["decrypted"] == secret
    assert secret not in crypto["ciphertext"]

    tok_a = _register(client, "alice@example.com")
    tok_b = _register(client, "bob@example.com")
    _setup(client, tok_a, "alice", crypto["pubA"])
    _setup(client, tok_b, "bob", crypto["pubB"])

    # Username uniqueness + search.
    r = client.post("/api/social/username", json={"username": "alice"},
                    headers=_h(tok_b))
    assert r.status_code == 409
    r = client.get("/api/social/search?q=ali", headers=_h(tok_b))
    assert [u["username"] for u in r.json()["users"]] == ["alice"]
    assert r.json()["users"][0]["public_key"] == crypto["pubA"]

    # Send the sealed message; Bob reads ciphertext only.
    r = client.post("/api/social/messages", headers=_h(tok_a), json={
        "to_username": "bob", "ciphertext": crypto["ciphertext"],
        "nonce": crypto["nonce"]})
    assert r.status_code == 200, r.text
    r = client.get("/api/social/messages/alice", headers=_h(tok_b))
    msgs = r.json()["messages"]
    assert len(msgs) == 1 and msgs[0]["from_me"] is False
    assert msgs[0]["ciphertext"] == crypto["ciphertext"]
    assert secret not in r.text

    # The database itself holds no plaintext anywhere in the row.
    from app import db
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM social_messages").fetchone()
        assert secret not in " ".join(str(v) for v in dict(row).values())
        cols = [c[1] for c in conn.execute("PRAGMA table_info(social_messages)")]
        assert "text" not in cols and "body" not in cols
    finally:
        conn.close()

    # Conversations + unread cleared after read.
    r = client.get("/api/social/conversations", headers=_h(tok_b))
    assert r.json()["conversations"][0]["username"] == "alice"
    assert r.json()["conversations"][0]["unread"] == 0

    # Authz: no token, unknown user, bad nonce.
    assert client.get("/api/social/conversations").status_code == 401
    r = client.post("/api/social/messages", headers=_h(tok_a), json={
        "to_username": "nobody", "ciphertext": crypto["ciphertext"],
        "nonce": crypto["nonce"]})
    assert r.status_code == 404
    r = client.post("/api/social/messages", headers=_h(tok_a), json={
        "to_username": "bob", "ciphertext": crypto["ciphertext"],
        "nonce": "aGVsbG8="})
    assert r.status_code == 400


def test_call_signaling_state_machine(client):
    tok_a = _register(client, "carol@example.com")
    tok_b = _register(client, "dave@example.com")
    tok_c = _register(client, "erin@example.com")
    pub = "A" * 120  # plausible-length key for signaling-only test
    import base64
    pub = base64.b64encode(bytes(range(91))).decode()
    _setup(client, tok_a, "carol", pub)
    _setup(client, tok_b, "dave", pub)
    _setup(client, tok_c, "erin", pub)

    r = client.post("/api/social/calls", headers=_h(tok_a), json={
        "to_username": "dave", "kind": "video",
        "offer": json.dumps({"type": "offer", "sdp": "v=0 fake"})})
    assert r.status_code == 200, r.text
    call_id = r.json()["id"]

    # Dave sees it incoming; Erin (third party) sees nothing, gets 404.
    r = client.get("/api/social/calls/incoming", headers=_h(tok_b))
    assert r.json()["call"]["id"] == call_id
    assert r.json()["call"]["peer"] == "carol"
    r = client.get("/api/social/calls/incoming", headers=_h(tok_c))
    assert r.json()["call"] is None
    assert client.get(f"/api/social/calls/{call_id}",
                      headers=_h(tok_c)).status_code == 404

    # ICE both ways, only the peer's candidates come back.
    client.post(f"/api/social/calls/{call_id}/ice", headers=_h(tok_a),
                json={"candidate": '{"candidate":"a1"}'})
    client.post(f"/api/social/calls/{call_id}/ice", headers=_h(tok_b),
                json={"candidate": '{"candidate":"b1"}'})
    r = client.get(f"/api/social/calls/{call_id}/ice", headers=_h(tok_b))
    assert [c["candidate"] for c in r.json()["candidates"]] == ['{"candidate":"a1"}']

    # Caller cannot answer own call; callee answers -> active.
    r = client.post(f"/api/social/calls/{call_id}/answer", headers=_h(tok_a),
                    json={"answer": json.dumps({"type": "answer", "sdp": "x"})})
    assert r.status_code == 409
    r = client.post(f"/api/social/calls/{call_id}/answer", headers=_h(tok_b),
                    json={"answer": json.dumps({"type": "answer", "sdp": "v=0"})})
    assert r.status_code == 200
    r = client.get(f"/api/social/calls/{call_id}", headers=_h(tok_a))
    assert r.json()["call"]["status"] == "active"
    assert "answer" in r.json()["call"]["answer"]

    # End, then a second call that gets declined.
    client.post(f"/api/social/calls/{call_id}/end", headers=_h(tok_a))
    r = client.get(f"/api/social/calls/{call_id}", headers=_h(tok_b))
    assert r.json()["call"]["status"] == "ended"

    r = client.post("/api/social/calls", headers=_h(tok_a), json={
        "to_username": "dave", "kind": "audio",
        "offer": json.dumps({"type": "offer", "sdp": "v=0"})})
    call2 = r.json()["id"]
    client.post(f"/api/social/calls/{call2}/decline", headers=_h(tok_b))
    r = client.get(f"/api/social/calls/{call2}", headers=_h(tok_a))
    assert r.json()["call"]["status"] == "declined"
