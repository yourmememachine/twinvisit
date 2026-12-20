"""Round-1 foundation tests for TwinVisit: connections (the
owner's circle), shared relationship memory + ask-my-clone, time
capsules, and the family vault + safe-word. Run with the rest of
the suite: .venv/bin/python -m pytest -q"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PW = "Str0ng!Pass-42"
PW2 = "otherpassword456"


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


def _code_for(email, purpose="signup"):
    from app import mailer
    return [m for m in mailer.outbox if m["to"] == email and m["purpose"] == purpose][-1]["code"]


def _register(client, email, password=PW):
    res = client.post("/api/auth/register", json={
        "email": email, "password": password, "display_name": email.split("@")[0],
        "age_confirmed": True})
    assert res.status_code == 201, res.text
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": _code_for(email)})
    assert done.status_code == 201, done.text
    body = done.json()
    return body["token"], body["user"]["id"]


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _clone(client, token, name="My Clone"):
    res = client.post("/api/clones", json={"name": name}, headers=_h(token))
    assert res.status_code == 201, res.text
    return res.json()


def _connect(client, a_tok, b_email, b_tok):
    """a requests, b accepts. Returns the connection id."""
    res = client.post("/api/connections", json={"email": b_email}, headers=_h(a_tok))
    assert res.status_code == 201, res.text
    cid = res.json()["id"]
    done = client.post(f"/api/connections/{cid}/accept", headers=_h(b_tok))
    assert done.status_code == 200, done.text
    return cid


def _db(sql, params=()):
    from app import db
    conn = db.connect()
    try:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _real_wav(seconds=0.5, rate=8000):
    """A real, minimal PCM WAV (silence) — uploads now enforce a
    minimum size and, for WAV, a minimum duration, so the old
    header-only stub bytes no longer pass as a voice sample."""
    import struct
    data = b"\x00\x00" * int(seconds * rate)
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
            + b"fmt " + struct.pack("<I", 16) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)


WAV = _real_wav()


def _activate(client, token, clone):
    res = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        files={"file": ("sample.wav", WAV, "audio/wav")},
        data={"phrase": clone["consent_phrase"], "recorded_in_browser": "true"},
        headers=_h(token),
    )
    assert res.status_code == 200, res.text
    return res.json()


# ----- connections -----

def test_connection_full_lifecycle(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    res = client.post("/api/connections", json={"email": "b@example.com"}, headers=_h(a_tok))
    assert res.status_code == 201
    view = res.json()
    assert view["status"] == "pending" and view["direction"] == "outgoing"
    assert view["other"]["email"] == "b@example.com"
    # b sees it as incoming; a's circle is still empty.
    b_list = client.get("/api/connections", headers=_h(b_tok)).json()
    assert [c["id"] for c in b_list["incoming"]] == [view["id"]]
    assert client.get("/api/connections", headers=_h(a_tok)).json()["circle"] == []
    # Accept -> both circles hold the other.
    done = client.post(f"/api/connections/{view['id']}/accept", headers=_h(b_tok))
    assert done.status_code == 200 and done.json()["status"] == "accepted"
    a_list = client.get("/api/connections", headers=_h(a_tok)).json()
    assert [c["other"]["id"] for c in a_list["circle"]] == [b_id]
    # Either side can remove; access ends at once.
    out = client.delete(f"/api/connections/{view['id']}", headers=_h(a_tok))
    assert out.status_code == 200
    assert client.get("/api/connections", headers=_h(b_tok)).json()["circle"] == []
    from app.main import are_connected
    assert are_connected(a_id, b_id) is False


def test_connection_decline_then_rerequest(client):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, _ = _register(client, "b@example.com")
    cid = client.post("/api/connections", json={"email": "b@example.com"},
                      headers=_h(a_tok)).json()["id"]
    out = client.post(f"/api/connections/{cid}/decline", headers=_h(b_tok))
    assert out.status_code == 200 and out.json()["status"] == "declined"
    # A declined pair cannot be re-asked at once, from either
    # side: the closure carries a cooling-off period, so a "no"
    # cannot be worn down by re-sending the request.
    res = client.post("/api/connections", json={"email": "a@example.com"}, headers=_h(b_tok))
    assert res.status_code == 409
    res = client.post("/api/connections", json={"email": "b@example.com"}, headers=_h(a_tok))
    assert res.status_code == 409
    # Once the cooling-off period has passed (simulated by aging
    # the closure timestamp), asking again works — even from the
    # other side.
    _db("UPDATE connections SET updated_at = datetime('now', '-31 days') WHERE id = ?", (cid,))
    res = client.post("/api/connections", json={"email": "a@example.com"}, headers=_h(b_tok))
    assert res.status_code == 201 and res.json()["status"] == "pending"
    assert res.json()["direction"] == "outgoing"
    done = client.post(f"/api/connections/{cid}/accept", headers=_h(a_tok))
    assert done.status_code == 200 and done.json()["status"] == "accepted"


def test_connection_self_duplicate_and_unknown(client):
    a_tok, _ = _register(client, "a@example.com")
    _register(client, "b@example.com")
    assert client.post("/api/connections", json={"email": "a@example.com"},
                       headers=_h(a_tok)).status_code == 422
    assert client.post("/api/connections", json={"email": "ghost@example.com"},
                       headers=_h(a_tok)).status_code == 404
    client.post("/api/connections", json={"email": "b@example.com"}, headers=_h(a_tok))
    dup = client.post("/api/connections", json={"email": "b@example.com"}, headers=_h(a_tok))
    assert dup.status_code == 409
    # The reverse direction is the same pair, not a second request.
    b_tok = None
    res = client.post("/api/auth/login", json={"email": "b@example.com", "password": PW})
    b_tok = res.json()["token"]
    rev = client.post("/api/connections", json={"email": "a@example.com"}, headers=_h(b_tok))
    assert rev.status_code == 409


def test_connection_third_party_sees_nothing(client):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, _ = _register(client, "b@example.com")
    c_tok, _ = _register(client, "c@example.com")
    cid = client.post("/api/connections", json={"email": "b@example.com"},
                      headers=_h(a_tok)).json()["id"]
    # A third party cannot answer or remove someone else's request.
    assert client.post(f"/api/connections/{cid}/accept", headers=_h(c_tok)).status_code == 404
    assert client.delete(f"/api/connections/{cid}", headers=_h(c_tok)).status_code == 404
    # The requester cannot accept their own request.
    assert client.post(f"/api/connections/{cid}/accept", headers=_h(a_tok)).status_code == 403
    # And c's own lists are empty.
    mine = client.get("/api/connections", headers=_h(c_tok)).json()
    assert mine == {"circle": [], "incoming": [], "outgoing": []}


def test_connection_request_rate_limit(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_CONN_REQUEST_USER_MAX", "3")
    a_tok, _ = _register(client, "a@example.com")
    for i in range(3):
        _register(client, f"u{i}@example.com")
        res = client.post("/api/connections", json={"email": f"u{i}@example.com"}, headers=_h(a_tok))
        assert res.status_code == 201
    _register(client, "u3@example.com")
    res = client.post("/api/connections", json={"email": "u3@example.com"}, headers=_h(a_tok))
    assert res.status_code == 429


def test_connections_need_auth(client):
    assert client.get("/api/connections").status_code == 401
    assert client.post("/api/connections", json={"email": "x@example.com"}).status_code == 401


# ----- memories -----

def _memory(client, token, clone_id, **kw):
    body = {"kind": "story", "title": "", "body": "A story.", "question": "",
            "answer": "", "language": None, "event_date": None, "voice_sample_clone_id": None}
    body.update(kw)
    return client.post(f"/api/clones/{clone_id}/memories", json=body, headers=_h(token))


def test_memory_crud_and_kinds(client):
    tok, _ = _register(client, "a@example.com")
    clone = _clone(client, tok)
    story = _memory(client, tok, clone["id"], kind="story", body="We drove all night to the sea.")
    assert story.status_code == 201, story.text
    qa = _memory(client, tok, clone["id"], kind="qa",
                 question="What do you always say about family?",
                 answer="Family first, always.", language="hi-IN")
    assert qa.status_code == 201 and qa.json()["language"] == "hi-IN"
    mile = _memory(client, tok, clone["id"], kind="milestone", title="Married",
                   event_date="2010-06-05", body="In the village hall.")
    assert mile.status_code == 201 and mile.json()["event_date"] == "2010-06-05"
    photo = _memory(client, tok, clone["id"], kind="photo_note", body="Us at the lake, 1998.")
    assert photo.status_code == 201
    rows = client.get(f"/api/clones/{clone['id']}/memories", headers=_h(tok)).json()["memories"]
    assert [r["kind"] for r in rows] == ["story", "qa", "milestone", "photo_note"]
    out = client.delete(f"/api/memories/{story.json()['id']}", headers=_h(tok))
    assert out.status_code == 200
    rows = client.get(f"/api/clones/{clone['id']}/memories", headers=_h(tok)).json()["memories"]
    assert len(rows) == 3


def test_memory_validation(client):
    tok, _ = _register(client, "a@example.com")
    clone = _clone(client, tok)
    assert _memory(client, tok, clone["id"], kind="qa", question="Q?").status_code == 422
    assert _memory(client, tok, clone["id"], kind="milestone").status_code == 422
    assert _memory(client, tok, clone["id"], kind="story", body="   ").status_code == 422
    assert _memory(client, tok, clone["id"], kind="bogus", body="x").status_code == 422
    assert _memory(client, tok, clone["id"], kind="story", body="bad\x01text").status_code == 422
    assert _memory(client, tok, clone["id"], kind="story", body="x" * 2001).status_code == 422
    assert _memory(client, tok, clone["id"], kind="milestone", title="Day",
                   event_date="June 5 2010").status_code == 422
    assert _memory(client, tok, clone["id"], kind="qa", question="Q", answer="A",
                   language="xx-YY").status_code == 422


def test_memory_voice_note_points_at_existing_sample_only(client):
    tok, _ = _register(client, "a@example.com")
    clone = _clone(client, tok)
    # No sample yet: a voice note has nothing to point at.
    assert _memory(client, tok, clone["id"], kind="voice_note").status_code == 422
    _activate(client, tok, clone)
    ok = _memory(client, tok, clone["id"], kind="voice_note")
    assert ok.status_code == 201 and ok.json()["voice_sample_clone_id"] == clone["id"]


def test_memory_isolation(client):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, _ = _register(client, "b@example.com")
    clone = _clone(client, a_tok)
    mid = _memory(client, a_tok, clone["id"]).json()["id"]
    assert client.get(f"/api/clones/{clone['id']}/memories", headers=_h(b_tok)).status_code == 404
    assert _memory(client, b_tok, clone["id"]).status_code == 404
    assert client.delete(f"/api/memories/{mid}", headers=_h(b_tok)).status_code == 404


def test_shared_memory_gating(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    c_tok, _ = _register(client, "c@example.com")
    clone = _clone(client, a_tok)
    # Shared paths reach only ACTIVE clones (fix round): activate
    # before any guest interaction in these tests.
    _activate(client, a_tok, clone)
    _memory(client, a_tok, clone["id"], kind="qa", question="Best advice?",
            answer="Save a little every week.")
    _memory(client, a_tok, clone["id"], kind="phrase", body="Arre wah!")
    _connect(client, a_tok, "b@example.com", b_tok)
    # Share switch starts OFF: even a connection reads nothing.
    assert client.get(f"/api/clones/{clone['id']}/shared-memories",
                      headers=_h(b_tok)).status_code == 403
    patched = client.patch(f"/api/clones/{clone['id']}",
                           json={"share_memory": True}, headers=_h(a_tok))
    assert patched.status_code == 200 and patched.json()["share_memory"] is True
    # On: the connection sees Q&A and stories only — not phrases.
    out = client.get(f"/api/clones/{clone['id']}/shared-memories", headers=_h(b_tok))
    assert out.status_code == 200
    assert [m["kind"] for m in out.json()["memories"]] == ["qa"]
    clones = client.get(f"/api/users/{a_id}/shared-clones", headers=_h(b_tok)).json()["clones"]
    assert [c["id"] for c in clones] == [clone["id"]]
    # A stranger gets nothing either way.
    assert client.get(f"/api/clones/{clone['id']}/shared-memories",
                      headers=_h(c_tok)).status_code == 403
    assert client.get(f"/api/users/{a_id}/shared-clones", headers=_h(c_tok)).status_code == 403
    # Turning the switch off ends it again.
    client.patch(f"/api/clones/{clone['id']}", json={"share_memory": False}, headers=_h(a_tok))
    assert client.get(f"/api/clones/{clone['id']}/shared-memories",
                      headers=_h(b_tok)).status_code == 403


# ----- ask my clone -----

def test_ask_hit_and_miss(client):
    tok, _ = _register(client, "a@example.com")
    clone = _clone(client, tok)
    _memory(client, tok, clone["id"], kind="qa",
            question="What do you always say about family?",
            answer="Family first, always.", language="te-IN")
    hit = client.post(f"/api/clones/{clone['id']}/ask",
                      json={"question": "Tell me about family"}, headers=_h(tok))
    assert hit.status_code == 200
    body = hit.json()
    assert body["matched"] is True and body["answer"] == "Family first, always."
    assert body["language"] == "te-IN"
    miss = client.post(f"/api/clones/{clone['id']}/ask",
                       json={"question": "How do I fix a tractor gearbox?"}, headers=_h(tok))
    body = miss.json()
    assert body["matched"] is False
    assert body["answer"] == "I haven't saved an answer for that yet."


def test_ask_gating_for_connections(client):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, _ = _register(client, "b@example.com")
    clone = _clone(client, a_tok)
    _activate(client, a_tok, clone)
    _memory(client, a_tok, clone["id"], kind="qa",
            question="What is your motto?", answer="Keep it simple.")
    _connect(client, a_tok, "b@example.com", b_tok)
    # Not shared yet.
    assert client.post(f"/api/clones/{clone['id']}/ask",
                       json={"question": "What is your motto?"},
                       headers=_h(b_tok)).status_code == 403
    client.patch(f"/api/clones/{clone['id']}", json={"share_memory": True}, headers=_h(a_tok))
    out = client.post(f"/api/clones/{clone['id']}/ask",
                      json={"question": "What is your motto?"}, headers=_h(b_tok))
    assert out.status_code == 200 and out.json()["answer"] == "Keep it simple."


# ----- time capsules -----

def _future(days=30):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M")


def _capsule(client, token, clone_id, **kw):
    body = {"recipient_id": None, "kind": "message", "text": "Happy birthday!",
            "language": "en-US", "deliver_at": _future(), "tz_offset_minutes": 0}
    body.update(kw)
    return client.post(f"/api/clones/{clone_id}/capsules", json=body, headers=_h(token))


def test_capsule_create_list_edit_delete(client):
    a_tok, _ = _register(client, "a@example.com")
    clone = _clone(client, a_tok)
    _activate(client, a_tok, clone)
    made = _capsule(client, a_tok, clone["id"])
    assert made.status_code == 201, made.text
    cap = made.json()
    assert cap["delivered"] is False and cap["recipient_id"] is None
    rows = client.get(f"/api/clones/{clone['id']}/capsules", headers=_h(a_tok)).json()["capsules"]
    assert [r["id"] for r in rows] == [cap["id"]]
    edited = client.patch(f"/api/capsules/{cap['id']}",
                          json={"text": "Happy graduation!"}, headers=_h(a_tok))
    assert edited.status_code == 200 and edited.json()["text"] == "Happy graduation!"
    assert client.delete(f"/api/capsules/{cap['id']}", headers=_h(a_tok)).status_code == 200
    rows = client.get(f"/api/clones/{clone['id']}/capsules", headers=_h(a_tok)).json()["capsules"]
    assert rows == []


def test_capsule_validation(client):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    clone = _clone(client, a_tok)
    _activate(client, a_tok, clone)
    past = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    assert _capsule(client, a_tok, clone["id"], deliver_at=past).status_code == 422
    assert _capsule(client, a_tok, clone["id"], deliver_at="next spring").status_code == 422
    assert _capsule(client, a_tok, clone["id"], kind="surprise").status_code == 422
    assert _capsule(client, a_tok, clone["id"], language="xx-YY").status_code == 422
    # Recipient must be in the circle.
    assert _capsule(client, a_tok, clone["id"], recipient_id=b_id).status_code == 422
    _connect(client, a_tok, "b@example.com", b_tok)
    assert _capsule(client, a_tok, clone["id"], recipient_id=b_id).status_code == 201


def test_capsule_inbox_timing_and_delivery(client):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    clone = _clone(client, a_tok)
    _activate(client, a_tok, clone)
    _connect(client, a_tok, "b@example.com", b_tok)
    cap = _capsule(client, a_tok, clone["id"], recipient_id=b_id).json()
    # Not yet time: the inbox is empty, the capsule is invisible.
    assert client.get("/api/capsules/inbox", headers=_h(b_tok)).json()["capsules"] == []
    # Move its delivery time into the past (test-side, as if it arrived).
    _db("UPDATE capsules SET deliver_at_utc = ? WHERE id = ?",
        ((datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"), cap["id"]))
    inbox = client.get("/api/capsules/inbox", headers=_h(b_tok)).json()["capsules"]
    assert [c["id"] for c in inbox] == [cap["id"]]
    assert inbox[0]["from"]["email"] == "a@example.com"
    # Fetching marked it delivered for the owner too, and it can no
    # longer be edited.
    rows = client.get(f"/api/clones/{clone['id']}/capsules", headers=_h(a_tok)).json()["capsules"]
    assert rows[0]["delivered"] is True
    assert client.patch(f"/api/capsules/{cap['id']}", json={"text": "Too late"},
                        headers=_h(a_tok)).status_code == 409


def test_capsule_circle_addressing_and_stranger_invisible(client):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, _ = _register(client, "b@example.com")
    c_tok, _ = _register(client, "c@example.com")
    clone = _clone(client, a_tok)
    _activate(client, a_tok, clone)
    _connect(client, a_tok, "b@example.com", b_tok)
    cap = _capsule(client, a_tok, clone["id"], recipient_id=None).json()  # whole circle
    _db("UPDATE capsules SET deliver_at_utc = ? WHERE id = ?",
        ((datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"), cap["id"]))
    assert len(client.get("/api/capsules/inbox", headers=_h(b_tok)).json()["capsules"]) == 1
    # c is not in a's circle: a circle capsule is not for them.
    assert client.get("/api/capsules/inbox", headers=_h(c_tok)).json()["capsules"] == []
    # And capsule rows are owner-only surfaces — answered with
    # the same 404 as a missing capsule, so existence is not
    # confirmed to another account.
    assert client.get(f"/api/clones/{clone['id']}/capsules", headers=_h(b_tok)).status_code == 404
    assert client.delete(f"/api/capsules/{cap['id']}", headers=_h(b_tok)).status_code == 404


# ----- vault -----

def test_vault_attestation_persists(client):
    tok, _ = _register(client, "a@example.com")
    before = client.get("/api/vault", headers=_h(tok)).json()
    assert before["no_training_attested_at"] is None
    assert "never used to train" in before["privacy_lock"]
    done = client.post("/api/vault/attest", headers=_h(tok))
    stamp = done.json()["no_training_attested_at"]
    assert stamp
    again = client.post("/api/vault/attest", headers=_h(tok)).json()
    assert again["no_training_attested_at"] == stamp  # first stamp stands
    assert client.get("/api/vault", headers=_h(tok)).json()["no_training_attested_at"] == stamp


def test_vault_export_only_own_data(client):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, _ = _register(client, "b@example.com")
    a_clone = _clone(client, a_tok, "Alpha")
    _activate(client, a_tok, a_clone)
    b_clone = _clone(client, b_tok, "Beta")
    _memory(client, a_tok, a_clone["id"], body="Alpha story")
    _memory(client, b_tok, b_clone["id"], body="Beta story")
    _capsule(client, a_tok, a_clone["id"])
    res = client.post("/api/vault/export", json={"password": PW}, headers=_h(a_tok))
    assert res.status_code == 200
    assert "attachment" in res.headers["content-disposition"]
    data = res.json()
    assert data["exported_for"]["email"] == "a@example.com"
    assert [c["name"] for c in data["clones"]] == ["Alpha"]
    assert [m["body"] for m in data["memories"]] == ["Alpha story"]
    assert len(data["capsules"]) == 1
    assert "Beta" not in res.text and "b@example.com" not in res.text
    # No password hash leaks into an export either.
    assert "password_hash" not in res.text


# ----- safe-word -----

def test_safeword_hash_only_storage_and_password_gate(client):
    tok, uid = _register(client, "a@example.com")
    clone = _clone(client, tok)
    bad = client.put(f"/api/clones/{clone['id']}/safe-word",
                     json={"safe_word": "purple mango", "current_password": "wrong-pass"},
                     headers=_h(tok))
    assert bad.status_code == 401
    ok = client.put(f"/api/clones/{clone['id']}/safe-word",
                    json={"safe_word": "purple mango", "current_password": PW},
                    headers=_h(tok))
    assert ok.status_code == 200 and ok.json()["safe_word_set"] is True
    rows = _db("SELECT safe_word_hash FROM clones WHERE id = ?", (clone["id"],))
    stored = rows[0]["safe_word_hash"]
    assert stored and "purple mango" not in stored and "$" in stored
    # Removal also needs the account password.
    assert client.post(f"/api/clones/{clone['id']}/safe-word/remove",
                       json={"current_password": "wrong-pass"},
                       headers=_h(tok)).status_code == 401
    gone = client.post(f"/api/clones/{clone['id']}/safe-word/remove",
                       json={"current_password": PW}, headers=_h(tok))
    assert gone.status_code == 200 and gone.json()["safe_word_set"] is False


def test_safeword_verify_pass_and_ask_gate(client):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, _ = _register(client, "b@example.com")
    clone = _clone(client, a_tok)
    _activate(client, a_tok, clone)
    _memory(client, a_tok, clone["id"], kind="qa",
            question="What is your motto?", answer="Keep it simple.")
    _connect(client, a_tok, "b@example.com", b_tok)
    client.patch(f"/api/clones/{clone['id']}", json={"share_memory": True}, headers=_h(a_tok))
    client.put(f"/api/clones/{clone['id']}/safe-word",
               json={"safe_word": "purple mango", "current_password": PW}, headers=_h(a_tok))
    # No pass yet: asking is refused.
    blocked = client.post(f"/api/clones/{clone['id']}/ask",
                          json={"question": "What is your motto?"}, headers=_h(b_tok))
    assert blocked.status_code == 403 and blocked.json()["detail"] == "Safe-word required"
    # Wrong word: one generic failure.
    wrong = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                        json={"safe_word": "green banana"}, headers=_h(b_tok))
    assert wrong.status_code == 403
    assert wrong.json()["detail"] == "That safe-word is not right."
    # Right word: a pass, and asking works with it.
    good = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                       json={"safe_word": "purple mango"}, headers=_h(b_tok))
    assert good.status_code == 200
    pass_token = good.json()["pass_token"]
    out = client.post(f"/api/clones/{clone['id']}/ask",
                      json={"question": "What is your motto?", "pass_token": pass_token},
                      headers=_h(b_tok))
    assert out.status_code == 200 and out.json()["answer"] == "Keep it simple."
    from app.main import check_conversation_pass
    b_id = client.get("/api/auth/me", headers=_h(b_tok)).json()["user"]["id"]
    assert check_conversation_pass(pass_token, b_id, clone["id"]) is True
    assert check_conversation_pass(pass_token, b_id, 99999) is False
    assert check_conversation_pass("nonsense", b_id, clone["id"]) is False


def test_safeword_pass_expires_and_attempts_limited(client, monkeypatch):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    clone = _clone(client, a_tok)
    _activate(client, a_tok, clone)
    _connect(client, a_tok, "b@example.com", b_tok)
    client.put(f"/api/clones/{clone['id']}/safe-word",
               json={"safe_word": "purple mango", "current_password": PW}, headers=_h(a_tok))
    good = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                       json={"safe_word": "purple mango"}, headers=_h(b_tok)).json()
    _db("UPDATE conversation_passes SET expires_at = ? WHERE user_id = ?",
        ((datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"), b_id))
    from app.main import check_conversation_pass
    assert check_conversation_pass(good["pass_token"], b_id, clone["id"]) is False
    # Attempt limit: failed tries per member per clone are
    # counted in the database (5 per 15 minutes by default; 3
    # here) — the cap refuses further tries until the window
    # passes.
    monkeypatch.setenv("TWINVISIT_RL_SAFEWORD_VERIFY_MAX", "3")
    from app import ratelimit
    ratelimit.reset()
    codes = [
        client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                    json={"safe_word": "nope"}, headers=_h(b_tok)).status_code
        for _ in range(4)
    ]
    assert codes[:3] == [403, 403, 403] and codes[3] == 429


def test_safeword_verify_open_when_none_set_and_stranger_refused(client):
    a_tok, _ = _register(client, "a@example.com")
    b_tok, _ = _register(client, "b@example.com")
    c_tok, _ = _register(client, "c@example.com")
    clone = _clone(client, a_tok)
    _activate(client, a_tok, clone)
    _connect(client, a_tok, "b@example.com", b_tok)
    out = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                      json={"safe_word": "anything"}, headers=_h(b_tok))
    assert out.status_code == 200 and out.json()["required"] is False
    assert out.json()["pass_token"]
    # A stranger is not in the circle at all.
    assert client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                       json={"safe_word": "anything"}, headers=_h(c_tok)).status_code == 403


# ----- account deletion with cross-user rows -----

def test_delete_account_with_guest_holding_live_pass(client):
    """Regression: a guest's conversation pass names the OWNER's
    clone, so deleting the owner's account used to fail the
    conversation_passes foreign key (HTTP 500) while the pass was
    live. The account delete must clear passes by clone too."""
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    clone = _clone(client, a_tok)
    _activate(client, a_tok, clone)
    _connect(client, a_tok, "b@example.com", b_tok)
    client.put(f"/api/clones/{clone['id']}/safe-word",
               json={"safe_word": "purple mango", "current_password": PW}, headers=_h(a_tok))
    good = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                       json={"safe_word": "purple mango"}, headers=_h(b_tok))
    assert good.status_code == 200
    pass_token = good.json()["pass_token"]
    from app.main import check_conversation_pass
    assert check_conversation_pass(pass_token, b_id, clone["id"]) is True
    # Owner deletes the account while the guest's pass is live.
    res = client.request("DELETE", "/api/auth/me", json={"password": PW}, headers=_h(a_tok))
    assert res.status_code == 200, res.text
    # Owner and clone are gone.
    assert client.get("/api/auth/me", headers=_h(a_tok)).status_code == 401
    assert _db("SELECT id FROM users WHERE id = ?", (a_id,)) == []
    assert _db("SELECT id FROM clones WHERE id = ?", (clone["id"],)) == []
    # The guest's pass on the owner's clone is gone with it.
    assert _db("SELECT token_hash FROM conversation_passes WHERE clone_id = ?",
               (clone["id"],)) == []
    assert check_conversation_pass(pass_token, b_id, clone["id"]) is False
    # The guest's own account is untouched.
    assert client.get("/api/auth/me", headers=_h(b_tok)).status_code == 200
