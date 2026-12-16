"""Phase-0 fix-round regression tests for TwinVisit.

Each test here pins one of the fix-round behaviours: the consent
gate (activation only through the recorded voice sample), room
revocation the moment a connection is removed, whisper delivery
(the guest hears a clone line, never sees a whisper), co-pilot
silence in Take Over mode and while memory sharing is off, the
safe-word on shared memories, capsule delivery re-checking the
circle, account deletion that never erases another person's
records, paragraphs in long text, strict email validation, the
fail-closed mailer, keyed + atomically counted one-time codes, a
clean 413 for chunked oversized bodies, the lobby/heartbeat/
pre-join consistency fixes, draft clones being unreachable on
shared paths, and login throttling that cannot lock an owner out.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import hashlib
import hmac as hmac_mod
import io
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PW = "Str0ng!Pass-42"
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


def _h(token):
    return {"Authorization": f"Bearer {token}"}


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


def _db(sql, params=()):
    from app import db
    conn = db.connect()
    try:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _clone(client, token, name="My Clone"):
    res = client.post("/api/clones", json={"name": name}, headers=_h(token))
    assert res.status_code == 201, res.text
    return res.json()


def _activate(client, token, clone):
    res = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        files={"file": ("sample.wav", io.BytesIO(WAV), "audio/wav")},
        data={"phrase": clone["consent_phrase"], "recorded_in_browser": "true"},
        headers=_h(token),
    )
    assert res.status_code == 200, res.text
    return res.json()


def _active_clone(client, token, name="My Clone"):
    return _activate(client, token, _clone(client, token, name))


def _connect(client, a_tok, b_email, b_tok):
    res = client.post("/api/connections", json={"email": b_email}, headers=_h(a_tok))
    assert res.status_code == 201, res.text
    cid = res.json()["id"]
    done = client.post(f"/api/connections/{cid}/accept", headers=_h(b_tok))
    assert done.status_code == 200, done.text
    return cid


def _pair(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    cid = _connect(client, a_tok, "b@example.com", b_tok)
    clone = _active_clone(client, a_tok)
    return a_tok, a_id, b_tok, b_id, clone, cid


def _confirm_both(client, a_tok, b_tok, clone_id, guest_id, owner_id):
    r1 = client.post(f"/api/clones/{clone_id}/lobby-confirm",
                     json={"other_id": guest_id}, headers=_h(a_tok))
    assert r1.status_code == 200, r1.text
    r2 = client.post(f"/api/clones/{clone_id}/lobby-confirm",
                     json={"other_id": owner_id}, headers=_h(b_tok))
    assert r2.status_code == 200, r2.text


def _room(client, a_tok, b_tok, clone_id, guest_id, owner_id, join=True):
    _confirm_both(client, a_tok, b_tok, clone_id, guest_id, owner_id)
    res = client.post("/api/rooms", json={"clone_id": clone_id, "guest_id": guest_id},
                      headers=_h(a_tok))
    assert res.status_code == 201, res.text
    room = res.json()
    if join:
        joined = client.post(f"/api/rooms/{room['id']}/join", json={}, headers=_h(b_tok))
        assert joined.status_code == 200, joined.text
    return room


def _share_on(client, a_tok, clone_id):
    res = client.patch(f"/api/clones/{clone_id}", json={"share_memory": True},
                       headers=_h(a_tok))
    assert res.status_code == 200, res.text


def _seed_qa(client, a_tok, clone_id):
    res = client.post(f"/api/clones/{clone_id}/memories", json={
        "kind": "qa", "question": "What do you always say about family dinners?",
        "answer": "Family first, always. Sit together, eat together.",
        "language": "en-US"}, headers=_h(a_tok))
    assert res.status_code == 201, res.text


# ----- 1. consent gate -----

def test_no_text_only_activation_path(client):
    tok, _ = _register(client, "a@example.com")
    clone = _clone(client, tok)
    # The old endpoint is gone entirely — even the exact phrase,
    # which the owner is handed to read aloud, activates nothing.
    res = client.post(f"/api/clones/{clone['id']}/consent",
                      json={"phrase": clone["consent_phrase"]}, headers=_h(tok))
    assert res.status_code in (404, 405)  # no such route any more
    still = client.get(f"/api/clones/{clone['id']}", headers=_h(tok)).json()
    assert still["status"] == "draft" and still["consent_confirmed_at"] is None


def test_first_consent_timestamp_stands_on_re_record(client):
    tok, _ = _register(client, "a@example.com")
    clone = _activate(client, tok, _clone(client, tok))
    first = clone["consent_confirmed_at"]
    assert first
    # A later re-recording replaces the sample but must not move
    # the moment consent was first given.
    again = _activate(client, tok, clone)
    assert again["status"] == "active"
    assert again["consent_confirmed_at"] == first


def test_shared_clone_view_hides_phrase_and_sample_name(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    _share_on(client, a_tok, clone["id"])
    mine = client.get(f"/api/clones/{clone['id']}", headers=_h(a_tok)).json()
    assert mine["consent_phrase"] == clone["consent_phrase"]  # owner reads it aloud
    shared = client.get(f"/api/users/{a_id}/shared-clones", headers=_h(b_tok)).json()["clones"]
    assert [c["id"] for c in shared] == [clone["id"]]
    assert "consent_phrase" not in shared[0]
    assert "voice_sample_name" not in shared[0]


# ----- 2. room revocation -----

def test_removed_guest_loses_open_room_everywhere(client):
    a_tok, a_id, b_tok, b_id, clone, cid = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    # Sanity: the guest is in before the removal.
    assert client.get(f"/api/rooms/{rid}", headers=_h(b_tok)).status_code == 200
    client.delete(f"/api/connections/{cid}", headers=_h(a_tok))
    # Every room surface closes at once, with the same 404 a
    # stranger gets — the room's state is not discoverable.
    assert client.get(f"/api/rooms/{rid}", headers=_h(b_tok)).status_code == 404
    assert client.get(f"/api/rooms/{rid}/events", headers=_h(b_tok)).status_code == 404
    assert client.post(f"/api/rooms/{rid}/events",
                       json={"kind": "message", "text": "still here?"},
                       headers=_h(b_tok)).status_code == 404
    assert client.post(f"/api/rooms/{rid}/heartbeat", headers=_h(b_tok)).status_code == 404
    assert client.post(f"/api/rooms/{rid}/speaking",
                       json={"speaking": True}, headers=_h(b_tok)).status_code == 404
    assert client.post(f"/api/rooms/{rid}/end", headers=_h(b_tok)).status_code == 404
    listed = client.get("/api/rooms", headers=_h(b_tok)).json()["rooms"]
    assert all(r["id"] != rid for r in listed)
    # The owner is completely unaffected.
    assert client.get(f"/api/rooms/{rid}", headers=_h(a_tok)).status_code == 200
    assert client.get(f"/api/rooms/{rid}/events", headers=_h(a_tok)).status_code == 200
    owner_listed = client.get("/api/rooms", headers=_h(a_tok)).json()["rooms"]
    assert any(r["id"] == rid for r in owner_listed)


# ----- 3. whisper delivery -----

def test_guest_receives_whisper_only_as_clone_line(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    out = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "whisper", "text": "Hello beta, how are you?"},
                      headers=_h(a_tok))
    assert out.status_code == 201 and out.json()["event"]["kind"] == "whisper"
    # The guest's copy: a clone line, no whisper kind, no owner
    # sender, the words exactly as whispered, marked as spoken.
    guest_events = client.get(f"/api/rooms/{rid}/events?after=0",
                              headers=_h(b_tok)).json()["events"]
    assert all(e["kind"] != "whisper" for e in guest_events)
    spoken = [e for e in guest_events if e["text"] == "Hello beta, how are you?"]
    assert len(spoken) == 1
    line = spoken[0]
    assert line["kind"] == "clone" and line["sender_id"] is None
    assert line["payload"] and line["payload"].get("spoken") is True
    # The owner's copy still shows the whisper as a whisper.
    owner_events = client.get(f"/api/rooms/{rid}/events?after=0",
                              headers=_h(a_tok)).json()["events"]
    whispers = [e for e in owner_events if e["kind"] == "whisper"]
    assert len(whispers) == 1 and whispers[0]["sender_id"] == a_id
    # Summaries never carry event text at all, so nothing leaks
    # there either once the room ends.
    client.post(f"/api/rooms/{rid}/end", headers=_h(a_tok))
    summaries = client.get("/api/room-summaries", headers=_h(a_tok)).json()["summaries"]
    assert summaries and "Hello beta" not in str(summaries)


# ----- 4. co-pilot correctness -----

def test_copilot_silent_in_live_mode(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    _seed_qa(client, a_tok, clone["id"])
    _share_on(client, a_tok, clone["id"])
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    client.post(f"/api/rooms/{rid}/copilot", json={"enabled": True}, headers=_h(a_tok))
    client.post(f"/api/rooms/{rid}/mode", json={"mode": "live"}, headers=_h(a_tok))
    out = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "message", "text": "What about family dinners?"},
                      headers=_h(b_tok))
    # The real person has the floor: no clone reply at all.
    assert out.json()["clone_events"] == []


def test_copilot_fallback_only_when_sharing_off(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    _seed_qa(client, a_tok, clone["id"])  # sharing stays OFF
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    client.post(f"/api/rooms/{rid}/copilot", json={"enabled": True}, headers=_h(a_tok))
    out = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "message", "text": "What about family dinners?"},
                      headers=_h(b_tok))
    replies = out.json()["clone_events"]
    assert len(replies) == 1
    # The honest fallback — never the unshared Q&A content.
    assert replies[0]["text"] == "I haven't saved an answer for that yet."
    assert "Family first" not in replies[0]["text"]


# ----- 5. safe-word on shared memories -----

def test_shared_memories_require_safe_word_pass(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    _seed_qa(client, a_tok, clone["id"])
    _share_on(client, a_tok, clone["id"])
    client.put(f"/api/clones/{clone['id']}/safe-word",
               json={"safe_word": "purple mango", "current_password": PW},
               headers=_h(a_tok))
    url = f"/api/clones/{clone['id']}/shared-memories"
    no_pass = client.get(url, headers=_h(b_tok))
    assert no_pass.status_code == 403 and no_pass.json()["detail"] == "Safe-word required"
    bogus = client.get(url, headers={**_h(b_tok), "X-Pass-Token": "nonsense"})
    assert bogus.status_code == 403
    good = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                       json={"safe_word": "purple mango"}, headers=_h(b_tok))
    assert good.status_code == 200, good.text
    # The pass travels in the X-Pass-Token header only: the real
    # token in the query string is ignored (URLs land in logs).
    in_query = client.get(url + f"?pass_token={good.json()['pass_token']}", headers=_h(b_tok))
    assert in_query.status_code == 403
    ok = client.get(url, headers={**_h(b_tok), "X-Pass-Token": good.json()["pass_token"]})
    assert ok.status_code == 200
    assert [m["kind"] for m in ok.json()["memories"]] == ["qa"]


# ----- 6. capsule inbox re-check -----

def _due_capsule(client, a_tok, clone_id, recipient_id):
    res = client.post(f"/api/clones/{clone_id}/capsules", json={
        "recipient_id": recipient_id, "kind": "message",
        "text": "For when it matters.", "language": "en-US",
        "deliver_at": "2999-01-01T09:00", "tz_offset_minutes": 0},
        headers=_h(a_tok))
    assert res.status_code == 201, res.text
    capsule = res.json()
    _db("UPDATE capsules SET deliver_at_utc = '2000-01-01 09:00:00' WHERE id = ?",
        (capsule["id"],))
    return capsule


def test_capsule_delivery_rechecks_circle_for_both_shapes(client):
    a_tok, a_id, b_tok, b_id, clone, cid = _pair(client)
    direct = _due_capsule(client, a_tok, clone["id"], b_id)
    circle = _due_capsule(client, a_tok, clone["id"], None)
    inbox = client.get("/api/capsules/inbox", headers=_h(b_tok)).json()["capsules"]
    assert {c["id"] for c in inbox} == {direct["id"], circle["id"]}
    # Removal ends delivery for BOTH the addressed capsule and
    # the circle-wide one.
    client.delete(f"/api/connections/{cid}", headers=_h(a_tok))
    inbox = client.get("/api/capsules/inbox", headers=_h(b_tok)).json()["capsules"]
    assert inbox == []


# ----- 7. account deletion cascades -----

def test_guest_deletion_preserves_owners_records(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    capsule = _due_capsule(client, a_tok, clone["id"], b_id)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    client.post(f"/api/rooms/{room['id']}/end", headers=_h(a_tok))
    assert client.get("/api/room-summaries", headers=_h(a_tok)).json()["summaries"]
    res = client.request("DELETE", "/api/auth/me", json={"password": PW}, headers=_h(b_tok))
    assert res.status_code == 200, res.text
    assert client.get("/api/auth/me", headers=_h(b_tok)).status_code == 401
    # The owner's capsule is still the owner's record...
    mine = client.get(f"/api/clones/{clone['id']}/capsules",
                      headers=_h(a_tok)).json()["capsules"]
    assert [c["id"] for c in mine] == [capsule["id"]]
    # ...the owner's room and its summary survive...
    rooms = client.get("/api/rooms", headers=_h(a_tok)).json()["rooms"]
    assert any(r["id"] == room["id"] for r in rooms)
    summaries = client.get("/api/room-summaries", headers=_h(a_tok)).json()["summaries"]
    assert len(summaries) == 1
    # ...with the guest anonymised, and the guest's own delivery
    # rows gone.
    row = _db("SELECT recipient_id FROM capsules WHERE id = ?", (capsule["id"],))[0]
    assert row["recipient_id"] != b_id
    assert _db("SELECT capsule_id FROM capsule_deliveries WHERE user_id = ?",
               (b_id,)) == []


def test_owner_deletion_removes_everything_of_theirs(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    _due_capsule(client, a_tok, clone["id"], b_id)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    client.post(f"/api/rooms/{room['id']}/end", headers=_h(a_tok))
    res = client.request("DELETE", "/api/auth/me", json={"password": PW}, headers=_h(a_tok))
    assert res.status_code == 200, res.text
    assert _db("SELECT id FROM clones WHERE user_id = ?", (a_id,)) == []
    assert _db("SELECT id FROM capsules WHERE owner_id = ?", (a_id,)) == []
    assert _db("SELECT id FROM rooms WHERE owner_id = ?", (a_id,)) == []
    assert _db("SELECT id FROM room_summaries WHERE owner_id = ?", (a_id,)) == []
    # The guest's account is untouched.
    assert client.get("/api/auth/me", headers=_h(b_tok)).status_code == 200


# ----- 8. newlines in long text -----

def test_paragraphs_allowed_in_long_text_only(client):
    tok, _ = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    story = client.post(f"/api/clones/{clone['id']}/memories", json={
        "kind": "story", "body": "Para one.\n\nPara two.\tTabbed."}, headers=_h(tok))
    assert story.status_code == 201, story.text
    assert story.json()["body"] == "Para one.\n\nPara two.\tTabbed."
    talk = client.post(f"/api/clones/{clone['id']}/talks", json={
        "text": "First line.\nSecond line."}, headers=_h(tok))
    assert talk.status_code == 201, talk.text
    # Short fields stay single-line...
    bad_name = client.post("/api/clones", json={"name": "Two\nLines"}, headers=_h(tok))
    assert bad_name.status_code == 422
    # ...and other control characters are still refused everywhere.
    bell = client.post(f"/api/clones/{clone['id']}/memories", json={
        "kind": "story", "body": "Ring\x07the bell"}, headers=_h(tok))
    assert bell.status_code == 422
    cr = client.post(f"/api/clones/{clone['id']}/memories", json={
        "kind": "story", "body": "Carriage\rreturn"}, headers=_h(tok))
    # A carriage return in long text is not refused: pasted text
    # arrives with CRLF endings, so it is normalised to a newline
    # and stored that way.
    assert cr.status_code == 201, cr.text
    assert cr.json()["body"] == "Carriage\nreturn"
    crlf = client.post(f"/api/clones/{clone['id']}/talks", json={
        "text": "One\r\nTwo"}, headers=_h(tok))
    assert crlf.status_code == 201 and crlf.json()["text"] == "One\nTwo"


# ----- 9. email validation -----

@pytest.mark.parametrize("bad", [
    "plainaddress", "a@@example.com", "@example.com", "a@example",
    "a b@example.com", "a@x.com,victim@y.com", "a@.com", "a@example.",
    "a@exam ple.com", "a@-example.com", "a@example..com",
])
def test_register_rejects_malformed_emails(client, bad):
    res = client.post("/api/auth/register", json={
        "email": bad, "password": PW, "age_confirmed": True})
    assert res.status_code == 422, bad


def test_register_accepts_ordinary_addresses(client):
    res = client.post("/api/auth/register", json={
        "email": "first.last+tag@sub.example.co.uk", "password": PW,
        "age_confirmed": True})
    assert res.status_code == 201, res.text


def test_connection_request_malformed_email_is_plain_not_found(client):
    tok, _ = _register(client, "a@example.com")
    res = client.post("/api/connections", json={"email": "a@x.com,victim@y.com"},
                      headers=_h(tok))
    assert res.status_code == 404


# ----- 10. one-time codes: keyed hashes + atomic counting -----

def test_code_hash_is_keyed_hmac_not_bare_sha256(monkeypatch):
    from app import otp
    monkeypatch.setattr(otp, "_SECRET_CACHE", b"unit-test-secret")
    got = otp.hash_code("pending_registrations", 7, "123456")
    expected = hmac_mod.new(
        b"unit-test-secret", b"pending_registrations:7:123456", hashlib.sha256
    ).hexdigest()
    assert got == expected
    bare = hashlib.sha256(b"pending_registrations:7:123456").hexdigest()
    assert got != bare


def test_otp_secret_persists_in_data_dir(client, tmp_path, monkeypatch):
    from app import otp
    monkeypatch.setattr(otp, "_SECRET_CACHE", None)
    monkeypatch.delenv("TWINVISIT_OTP_SECRET", raising=False)
    otp.hash_code("pending_registrations", 1, "000000")
    secret_file = tmp_path / "data" / "otp-secret.key"
    assert secret_file.exists()
    assert (secret_file.stat().st_mode & 0o777) == 0o600
    # Stable across a cold cache: the same file is re-read.
    first = otp._secret()
    monkeypatch.setattr(otp, "_SECRET_CACHE", None)
    assert otp._secret() == first


def test_code_attempts_counted_atomically_under_threads(client):
    res = client.post("/api/auth/register", json={
        "email": "race@example.com", "password": PW, "age_confirmed": True})
    assert res.status_code == 201, res.text
    from app import db
    from app.main import _record_code_failure
    row = _db("SELECT id FROM pending_registrations WHERE email = ?",
              ("race@example.com",))[0]

    def fail():
        conn = db.connect()
        try:
            _record_code_failure(conn, "pending_registrations", row["id"])
        finally:
            conn.close()

    # Eight parallel wrong tries against a 5-try cap: with the old
    # read-modify-write the counter could end below the cap and the
    # row would survive; the atomic increment kills it exactly.
    threads = [threading.Thread(target=fail) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert _db("SELECT id FROM pending_registrations WHERE id = ?",
               (row["id"],)) == []


# ----- 11. clean 413 for chunked bodies -----

def test_chunked_oversized_body_gets_clean_413(client):
    def chunks():
        yield b'{"email":"a@b.com","password":"Str0ng!Pass-42","pad":"'
        yield b"x" * (80 * 1024)
        yield b'"}'

    res = client.post("/api/auth/login", content=chunks(),
                      headers={"Content-Type": "application/json"})
    assert res.status_code == 413
    assert res.json()["detail"] == "Request body too large"


# ----- 12. consistency fixes -----

def test_lobby_status_owner_branch_requires_connection(client):
    a_tok, a_id = _register(client, "a@example.com")
    _b_tok, b_id = _register(client, "b@example.com")
    clone = _active_clone(client, a_tok)
    # b is not in a's circle: the owner cannot probe lobby state
    # for arbitrary user ids.
    res = client.get(f"/api/clones/{clone['id']}/lobby-confirm?other_id={b_id}",
                     headers=_h(a_tok))
    assert res.status_code == 403


def test_heartbeat_rejected_after_room_ends(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    client.post(f"/api/rooms/{room['id']}/end", headers=_h(a_tok))
    res = client.post(f"/api/rooms/{room['id']}/heartbeat", headers=_h(a_tok))
    assert res.status_code == 409


def test_guest_cannot_read_events_before_joining(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id, join=False)
    res = client.get(f"/api/rooms/{room['id']}/events?after=0", headers=_h(b_tok))
    assert res.status_code == 409
    # The owner reads from creation, as always.
    assert client.get(f"/api/rooms/{room['id']}/events?after=0",
                      headers=_h(a_tok)).status_code == 200
    joined = client.post(f"/api/rooms/{room['id']}/join", json={}, headers=_h(b_tok))
    assert joined.status_code == 200
    assert client.get(f"/api/rooms/{room['id']}/events?after=0",
                      headers=_h(b_tok)).status_code == 200


def test_draft_clone_unreachable_on_shared_paths(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    _connect(client, a_tok, "b@example.com", b_tok)
    clone = _clone(client, a_tok)  # stays a draft
    _seed_qa(client, a_tok, clone["id"])
    _share_on(client, a_tok, clone["id"])
    assert client.get(f"/api/clones/{clone['id']}/shared-memories",
                      headers=_h(b_tok)).status_code == 409
    ask = client.post(f"/api/clones/{clone['id']}/ask",
                      json={"question": "What about family dinners?"},
                      headers=_h(b_tok))
    assert ask.status_code == 409
    listed = client.get(f"/api/users/{a_id}/shared-clones",
                        headers=_h(b_tok)).json()["clones"]
    assert listed == []
    verify = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                         json={"safe_word": "anything"}, headers=_h(b_tok))
    assert verify.status_code == 409
    # Activation opens the shared paths again.
    _activate(client, a_tok, clone)
    assert client.get(f"/api/clones/{clone['id']}/shared-memories",
                      headers=_h(b_tok)).status_code == 200
    listed = client.get(f"/api/users/{a_id}/shared-clones",
                        headers=_h(b_tok)).json()["clones"]
    assert [c["id"] for c in listed] == [clone["id"]]


# ----- 13. login throttling -----

def test_login_failures_throttle_but_successes_are_free(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_ACCOUNT_MAX", "3")
    _register(client, "a@example.com")
    bad = {"email": "a@example.com", "password": "wrongwrong"}
    good = {"email": "a@example.com", "password": PW}
    assert client.post("/api/auth/login", json=bad).status_code == 401
    assert client.post("/api/auth/login", json=bad).status_code == 401
    # Successful sign-ins in between cost no failure allowance:
    # under the old every-attempt counting these would have burned
    # the account's budget and locked the owner out.
    for _ in range(3):
        assert client.post("/api/auth/login", json=good).status_code == 200
    assert client.post("/api/auth/login", json=bad).status_code == 401
    # Three failures from this source: the pair is throttled now.
    assert client.post("/api/auth/login", json=bad).status_code == 429
