"""Phase-1 regression tests for TwinVisit.

Each test pins one behaviour from the second hardening round:

- sign-in step-up: failed sign-ins are counted per account across
  every source, and past the threshold a correct password earns a
  one-time code challenge instead of a session;
- common-password refusal at sign-up, reset, and change-password;
- session listing and revocation, change-password semantics;
- destructive actions (delete account, delete clone, vault
  export) require the account password;
- a cumulative cap on failed reset-code attempts across codes;
- the append-only consent ledger (hashes, never the phrase);
- Take Over mode never speaks for the owner, and saved phrases
  are memory content gated by the share switch;
- rotating the safe-word ends open rooms at once, and room
  heartbeat/speaking require a joined guest;
- account deletion blanks the deleter's words in other people's
  rooms, not just their name;
- mail capture mode needs its explicit test flag;
- capsule consent gates, the due-capsule edit freeze, and
  overflow-date refusal;
- per-clone quotas, the talk rate limit, and list pagination;
- /health reports the database honestly;
- room summaries stop identifying a removed connection;
- concurrent room posts keep sequence numbers unique and gapless;
- IANA time zones on capsules and check-ins honour DST.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import sqlite3
import threading
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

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


def _login(client, email, password=PW):
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200 and "token" in res.json(), res.text
    return res.json()["token"]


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
    clone = _active_clone(client, a_tok)
    cid = _connect(client, a_tok, "b@example.com", b_tok)
    return a_tok, a_id, b_tok, b_id, clone, cid


def _room(client, a_tok, clone_id, guest_id):
    res = client.post("/api/rooms", json={"clone_id": clone_id, "guest_id": guest_id},
                      headers=_h(a_tok))
    assert res.status_code == 201, res.text
    return res.json()


def _confirm_lobby(client, a_tok, b_tok, clone_id, b_id, a_id):
    r1 = client.post(f"/api/clones/{clone_id}/lobby-confirm",
                     json={"other_id": b_id}, headers=_h(a_tok))
    assert r1.status_code == 200, r1.text
    r2 = client.post(f"/api/clones/{clone_id}/lobby-confirm",
                     json={"other_id": a_id}, headers=_h(b_tok))
    assert r2.status_code == 200, r2.text


def _open_room(client, a_tok, b_tok, clone, b_id, a_id):
    _confirm_lobby(client, a_tok, b_tok, clone["id"], b_id, a_id)
    room = _room(client, a_tok, clone["id"], b_id)
    joined = client.post(f"/api/rooms/{room['id']}/join", json={},
                         headers=_h(b_tok))
    assert joined.status_code == 200, joined.text
    return room


# ----- 1. sign-in step-up -----

def test_login_step_up_after_cross_source_failures(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_ACCOUNT_ALL_MAX", "3")
    _register(client, "a@example.com")
    # Three failed sign-ins (the test client presents one source,
    # but the counter is per account across all sources).
    for _ in range(3):
        res = client.post("/api/auth/login",
                          json={"email": "a@example.com", "password": "wrongwrong"})
        assert res.status_code == 401
    # A correct password no longer earns a session directly: it
    # earns a one-time code challenge.
    res = client.post("/api/auth/login", json={"email": "a@example.com", "password": PW})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "step_up_required" and "token" not in body
    # A wrong code is refused; the right code completes the sign-in.
    bad = client.post("/api/auth/login/verify", json={
        "challenge_id": body["challenge_id"], "email": "a@example.com", "code": "00000"})
    assert bad.status_code == 400
    code = _code_for("a@example.com", purpose="login")
    done = client.post("/api/auth/login/verify", json={
        "challenge_id": body["challenge_id"], "email": "a@example.com", "code": code})
    assert done.status_code == 200 and "token" in done.json(), done.text
    assert client.get("/api/auth/me", headers=_h(done.json()["token"])).status_code == 200
    # Completing the step-up cleared the failure count: the next
    # ordinary sign-in goes straight through.
    again = client.post("/api/auth/login", json={"email": "a@example.com", "password": PW})
    assert "token" in again.json()


def test_login_below_threshold_is_direct(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_ACCOUNT_ALL_MAX", "3")
    _register(client, "a@example.com")
    for _ in range(2):
        assert client.post("/api/auth/login", json={
            "email": "a@example.com", "password": "wrongwrong"}).status_code == 401
    res = client.post("/api/auth/login", json={"email": "a@example.com", "password": PW})
    assert "token" in res.json()


# ----- 2 + 3. password quality, change-password, sessions -----

def test_common_password_refused_at_register(client):
    res = client.post("/api/auth/register", json={
        "email": "a@example.com", "password": "password123", "age_confirmed": True})
    assert res.status_code == 422
    assert "data breaches" in res.json()["detail"]


def test_change_password_flow_and_session_invalidation(client):
    tok1, _ = _register(client, "a@example.com")
    tok2 = _login(client, "a@example.com")
    sessions = client.get("/api/auth/sessions", headers=_h(tok1)).json()["sessions"]
    assert len(sessions) == 2
    assert sum(1 for s in sessions if s["current"]) == 1
    # Wrong current password: refused, nothing changes.
    bad = client.post("/api/auth/change-password", json={
        "current_password": "wrongwrong", "new_password": "An0ther!Pass-7"}, headers=_h(tok1))
    assert bad.status_code == 401
    # A common new password is refused too.
    common = client.post("/api/auth/change-password", json={
        "current_password": PW, "new_password": "password123"}, headers=_h(tok1))
    assert common.status_code == 422
    # The real change: this session survives, the other dies.
    done = client.post("/api/auth/change-password", json={
        "current_password": PW, "new_password": "An0ther!Pass-7"}, headers=_h(tok1))
    assert done.status_code == 200, done.text
    assert client.get("/api/auth/me", headers=_h(tok1)).status_code == 200
    assert client.get("/api/auth/me", headers=_h(tok2)).status_code == 401
    assert client.post("/api/auth/login", json={
        "email": "a@example.com", "password": PW}).status_code == 401
    assert "token" in client.post("/api/auth/login", json={
        "email": "a@example.com", "password": "An0ther!Pass-7"}).json()


def test_session_revoke_one_and_all(client):
    tok1, _ = _register(client, "a@example.com")
    tok2 = _login(client, "a@example.com")
    tok3 = _login(client, "a@example.com")
    sessions = client.get("/api/auth/sessions", headers=_h(tok1)).json()["sessions"]
    assert len(sessions) == 3
    other = [s for s in sessions if not s["current"]][0]
    assert client.delete("/api/auth/sessions/nope-nope-nope",
                         headers=_h(tok1)).status_code == 404
    gone = client.delete(f"/api/auth/sessions/{other['id']}", headers=_h(tok1))
    assert gone.status_code == 200
    remaining = client.get("/api/auth/sessions", headers=_h(tok1)).json()["sessions"]
    assert len(remaining) == 2
    # Revoke-all keeps only the caller's session.
    assert client.post("/api/auth/sessions/revoke-all",
                       headers=_h(tok1)).status_code == 200
    assert client.get("/api/auth/me", headers=_h(tok3)).status_code == 401
    assert client.get("/api/auth/me", headers=_h(tok1)).status_code == 200
    assert len(client.get("/api/auth/sessions",
                          headers=_h(tok1)).json()["sessions"]) == 1
    # Revoking your own current session by name is a deliberate
    # sign-out of this device, and it works.
    mine = client.get("/api/auth/sessions", headers=_h(tok1)).json()["sessions"][0]
    assert client.delete(f"/api/auth/sessions/{mine['id']}",
                         headers=_h(tok1)).status_code == 200
    assert client.get("/api/auth/me", headers=_h(tok1)).status_code == 401


def test_reset_rejects_common_password_without_burning_code(client):
    _register(client, "a@example.com")
    client.post("/api/auth/password-reset/request", json={"email": "a@example.com"})
    code = _code_for("a@example.com", purpose="reset")
    weak = client.post("/api/auth/password-reset/verify", json={
        "email": "a@example.com", "code": code, "new_password": "password123"})
    assert weak.status_code == 422
    # The code was not consumed by the refused password.
    done = client.post("/api/auth/password-reset/verify", json={
        "email": "a@example.com", "code": code, "new_password": "An0ther!Pass-7"})
    assert done.status_code == 200, done.text


# ----- 5. cumulative reset cap -----

def test_reset_failures_cap_across_codes(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_RESET_FAIL_ACCOUNT_MAX", "3")
    _register(client, "a@example.com")
    client.post("/api/auth/password-reset/request", json={"email": "a@example.com"})
    for _ in range(3):
        res = client.post("/api/auth/password-reset/verify", json={
            "email": "a@example.com", "code": "00000", "new_password": "An0ther!Pass-7"})
        assert res.status_code == 400
    # The account's cross-code failure budget (3 here) is spent.
    # A wrong code still gets exactly the generic failure — the
    # cap itself reveals nothing.
    res = client.post("/api/auth/password-reset/verify", json={
        "email": "a@example.com", "code": "00000", "new_password": "An0ther!Pass-7"})
    assert res.status_code == 400
    assert res.json()["detail"] == "That code is wrong or has expired."
    # But the CORRECT code completes the reset even at the cap:
    # the failures may all be an attacker's, and refusing the
    # owner's mailbox proof for them would hand the attacker a
    # 24-hour lockout of the account's recovery path. (The code
    # below is the first one sent: a re-request inside the resend
    # cooldown does not replace it.)
    code = _code_for("a@example.com", purpose="reset")
    res = client.post("/api/auth/password-reset/verify", json={
        "email": "a@example.com", "code": code, "new_password": "An0ther!Pass-7"})
    assert res.status_code == 200, res.text
    assert "token" in client.post("/api/auth/login", json={
        "email": "a@example.com", "password": "An0ther!Pass-7"}).json()


# ----- 4. destructive step-up -----

def test_destructive_actions_require_account_password(client):
    tok, uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    # Clone deletion: no password, wrong password, right password.
    assert client.request("DELETE", f"/api/clones/{clone['id']}",
                          headers=_h(tok)).status_code == 403
    assert client.request("DELETE", f"/api/clones/{clone['id']}",
                          json={"password": "wrongwrong"},
                          headers=_h(tok)).status_code == 403
    assert client.get(f"/api/clones/{clone['id']}",
                      headers=_h(tok)).status_code == 200  # still there
    assert client.request("DELETE", f"/api/clones/{clone['id']}",
                          json={"password": PW},
                          headers=_h(tok)).status_code == 200
    # Vault export moved to POST and requires the password too.
    assert client.get("/api/vault/export", headers=_h(tok)).status_code in (404, 405)
    assert client.post("/api/vault/export", json={},
                       headers=_h(tok)).status_code == 403
    assert client.post("/api/vault/export", json={"password": "wrongwrong"},
                       headers=_h(tok)).status_code == 403
    ok = client.post("/api/vault/export", json={"password": PW}, headers=_h(tok))
    assert ok.status_code == 200 and "attachment" in ok.headers["content-disposition"]
    # Account deletion: same gate.
    assert client.request("DELETE", "/api/auth/me",
                          headers=_h(tok)).status_code == 403
    assert client.request("DELETE", "/api/auth/me", json={"password": PW},
                          headers=_h(tok)).status_code == 200
    assert client.get("/api/auth/me", headers=_h(tok)).status_code == 401


# ----- 6. consent ledger -----

def test_consent_ledger_records_hashes_never_the_phrase(client):
    tok, uid = _register(client, "a@example.com")
    clone = _clone(client, tok)
    rows = _db("SELECT kind, phrase_hash, client_ip FROM consent_events"
               " WHERE clone_id = ?", (clone["id"],))
    assert [r["kind"] for r in rows] == ["created"]
    assert rows[0]["phrase_hash"] and rows[0]["phrase_hash"] != clone["consent_phrase"]
    assert clone["consent_phrase"] not in str([dict(r) for r in rows])
    assert rows[0]["client_ip"]  # the client address is recorded
    _activate(client, tok, clone)
    rows = _db("SELECT kind FROM consent_events WHERE clone_id = ? ORDER BY id",
               (clone["id"],))
    assert [r["kind"] for r in rows] == ["created", "activated"]
    # Deleting the account erases the owner's ledger rows with
    # everything else of theirs.
    client.request("DELETE", "/api/auth/me", json={"password": PW}, headers=_h(tok))
    assert _db("SELECT id FROM consent_events WHERE user_id = ?", (uid,)) == []


def test_consent_copy_is_attestation_wording():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    html = (root / "static" / "index.html").read_text()
    readme = (root / "README.md").read_text()
    assert "dual-party verification" not in html
    assert "dual-party verification" not in readme
    assert "recorded attestation" in html


# ----- 7. Take Over silence + share-gated phrases -----

def test_takeover_mode_never_speaks_and_phrases_need_sharing(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    client.post(f"/api/clones/{clone['id']}/memories", json={
        "kind": "phrase", "body": "Rest now, my saved phrase.", "language": "en-US"},
        headers=_h(a_tok))
    room = _open_room(client, a_tok, b_tok, clone, b_id, a_id)

    def _events():
        return client.get(f"/api/rooms/{room['id']}/events",
                          headers=_h(a_tok)).json()["events"]

    def _kinds():
        return [(e["kind"], e.get("sender")) for e in _events()]

    # Autopilot + sharing OFF: the mood line is a built-in, never
    # the owner's saved phrase.
    client.post(f"/api/rooms/{room['id']}/events",
                json={"kind": "mood", "text": "", "payload": {"mood": "sad"}}, headers=_h(b_tok))
    clone_lines = [e for e in _events() if e["kind"] == "clone"]
    assert clone_lines and "saved phrase" not in clone_lines[-1]["text"]
    # Sharing ON: the saved phrase may be used.
    client.patch(f"/api/clones/{clone['id']}", json={"share_memory": True},
                 headers=_h(a_tok))
    client.post(f"/api/rooms/{room['id']}/events",
                json={"kind": "mood", "text": "", "payload": {"mood": "sad"}}, headers=_h(b_tok))
    clone_lines = [e for e in _events() if e["kind"] == "clone"]
    assert "saved phrase" in clone_lines[-1]["text"]
    # Take Over (live): neither mood nor show-and-tell produces a
    # clone line — the guest's own event is all that is recorded.
    # (The mode switch itself writes its own room events, so the
    # snapshot is taken after it.)
    switched = client.post(f"/api/rooms/{room['id']}/mode",
                           json={"mode": "live"}, headers=_h(a_tok))
    assert switched.status_code == 200, switched.text
    before = len(_events())
    client.post(f"/api/rooms/{room['id']}/events",
                json={"kind": "mood", "text": "", "payload": {"mood": "happy"}}, headers=_h(b_tok))
    client.post(f"/api/rooms/{room['id']}/events",
                json={"kind": "showtell", "text": "Look at this photo"},
                headers=_h(b_tok))
    after = _events()
    assert len(after) == before + 2
    assert all(e["kind"] != "clone" for e in after[before:])


# ----- 8. safe-word rotation evicts; join gates -----

def test_safe_word_change_ends_open_rooms(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    room = _open_room(client, a_tok, b_tok, clone, b_id, a_id)
    res = client.put(f"/api/clones/{clone['id']}/safe-word",
                     json={"safe_word": "purple mango", "current_password": PW},
                     headers=_h(a_tok))
    assert res.status_code == 200, res.text
    # The room that was open is ended for everyone at once: the
    # guest can read its history but can no longer speak or hold
    # presence in it.
    rows = _db("SELECT status FROM rooms WHERE id = ?", (room["id"],))
    assert rows[0]["status"] == "ended"
    assert client.post(f"/api/rooms/{room['id']}/events",
                       json={"kind": "message", "text": "still here?"},
                       headers=_h(b_tok)).status_code == 409
    assert client.post(f"/api/rooms/{room['id']}/heartbeat",
                       headers=_h(b_tok)).status_code == 409


def test_unjoined_guest_heartbeat_and_speaking_refused(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    _confirm_lobby(client, a_tok, b_tok, clone["id"], b_id, a_id)
    room = _room(client, a_tok, clone["id"], b_id)
    # The guest is invited but has not joined: presence calls are
    # refused exactly like event reads.
    assert client.post(f"/api/rooms/{room['id']}/heartbeat",
                       headers=_h(b_tok)).status_code == 409
    assert client.post(f"/api/rooms/{room['id']}/speaking",
                       json={"speaking": True}, headers=_h(b_tok)).status_code == 409
    joined = client.post(f"/api/rooms/{room['id']}/join", json={},
                         headers=_h(b_tok))
    assert joined.status_code == 200
    assert client.post(f"/api/rooms/{room['id']}/heartbeat",
                       headers=_h(b_tok)).status_code == 200
    assert client.post(f"/api/rooms/{room['id']}/speaking",
                       json={"speaking": True}, headers=_h(b_tok)).status_code == 200


# ----- 9. erasure blanks the deleter's words -----

def test_account_deletion_blanks_room_words(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    room = _open_room(client, a_tok, b_tok, clone, b_id, a_id)
    posted = client.post(f"/api/rooms/{room['id']}/events",
                         json={"kind": "message", "text": "guest words that must vanish"},
                         headers=_h(b_tok))
    assert posted.status_code == 201, posted.text
    res = client.request("DELETE", "/api/auth/me", json={"password": PW},
                         headers=_h(b_tok))
    assert res.status_code == 200, res.text
    rows = _db("SELECT sender_id, text, payload FROM room_events WHERE id = ?",
               (posted.json()["event"]["id"],))
    assert len(rows) == 1  # the row stays (it is the owner's record)
    assert rows[0]["sender_id"] is None
    assert rows[0]["text"] == "" and rows[0]["payload"] is None


# ----- 11. capture mode needs its flag -----

def test_capture_mode_requires_explicit_flag(monkeypatch):
    from app import mailer
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.delenv("TWINVISIT_ALLOW_CAPTURE", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    # Capture chosen but not explicitly allowed: the app behaves
    # as if no mailer were configured rather than swallowing mail.
    assert mailer.mode() == "unconfigured"
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    assert mailer.mode() == "capture"


# ----- 13. capsule gates -----

def _capsule_body(**kw):
    body = {"recipient_id": None, "kind": "message", "text": "For later",
            "language": "en-US", "deliver_at": "2999-01-01T09:00",
            "tz_offset_minutes": 0}
    body.update(kw)
    return body


def test_capsule_requires_active_clone(client):
    tok, _ = _register(client, "a@example.com")
    draft = _clone(client, tok)
    res = client.post(f"/api/clones/{draft['id']}/capsules",
                      json=_capsule_body(), headers=_h(tok))
    assert res.status_code == 409


def test_due_capsule_is_frozen_and_overflow_dates_refused(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    made = client.post(f"/api/clones/{clone['id']}/capsules",
                       json=_capsule_body(recipient_id=b_id), headers=_h(a_tok))
    assert made.status_code == 201, made.text
    cap = made.json()
    # Delivery time passes (moved test-side, as if it arrived):
    # editing is sealed from here — but a capsule nobody has
    # received yet can still be retracted by its owner, even
    # when due (the deletion freeze applies once delivered).
    _db("UPDATE capsules SET deliver_at_utc = '2000-01-01 00:00:00' WHERE id = ?",
        (cap["id"],))
    assert client.patch(f"/api/capsules/{cap['id']}", json={"text": "edited"},
                        headers=_h(a_tok)).status_code == 409
    assert client.delete(f"/api/capsules/{cap['id']}",
                         headers=_h(a_tok)).status_code == 200
    # Dates that overflow the representable range are a clean
    # client error, never a 500.
    under = client.post(f"/api/clones/{clone['id']}/capsules",
                        json=_capsule_body(deliver_at="0001-01-01T00:00",
                                           tz_offset_minutes=840),
                        headers=_h(a_tok))
    assert under.status_code == 422, under.text
    over = client.post(f"/api/clones/{clone['id']}/capsules",
                       json=_capsule_body(deliver_at="9999-12-31T23:59",
                                          tz_offset_minutes=-840),
                       headers=_h(a_tok))
    assert over.status_code == 422, over.text


def test_capsule_inbox_skips_inactive_clones(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    draft = _clone(client, a_tok, "Draft Clone")
    # A due capsule row exists for a clone that never activated
    # (written directly, as a legacy row would look): the inbox
    # must not surface it — no consent was ever completed.
    _db("INSERT INTO capsules (clone_id, owner_id, recipient_id, kind, text,"
        " language, deliver_at_utc) VALUES (?, ?, ?, 'message', 'ghost',"
        " 'en-US', '2000-01-01 00:00:00')", (draft["id"], a_id, b_id))
    inbox = client.get("/api/capsules/inbox", headers=_h(b_tok)).json()["capsules"]
    assert inbox == []


def test_lobby_guest_confirm_requires_active_clone(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    _connect(client, a_tok, "b@example.com", b_tok)
    draft = _clone(client, a_tok)
    guest = client.post(f"/api/clones/{draft['id']}/lobby-confirm",
                        json={"other_id": a_id}, headers=_h(b_tok))
    assert guest.status_code == 409


# ----- 16 + 18. quotas, talk rate limit, pagination -----

def test_per_clone_quotas(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_MAX_TALKS_PER_CLONE", "2")
    monkeypatch.setenv("TWINVISIT_MAX_MEMORIES_PER_CLONE", "1")
    tok, _ = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    for i in range(2):
        res = client.post(f"/api/clones/{clone['id']}/talks",
                          json={"text": f"line {i}"}, headers=_h(tok))
        assert res.status_code == 201, res.text
    over = client.post(f"/api/clones/{clone['id']}/talks",
                       json={"text": "one too many"}, headers=_h(tok))
    assert over.status_code == 409
    one = client.post(f"/api/clones/{clone['id']}/memories",
                      json={"kind": "story", "body": "first"}, headers=_h(tok))
    assert one.status_code == 201
    two = client.post(f"/api/clones/{clone['id']}/memories",
                      json={"kind": "story", "body": "second"}, headers=_h(tok))
    assert two.status_code == 409


def test_talk_create_rate_limit(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_TALK_USER_MAX", "3")
    tok, _ = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    for i in range(3):
        assert client.post(f"/api/clones/{clone['id']}/talks",
                           json={"text": f"line {i}"},
                           headers=_h(tok)).status_code == 201
    assert client.post(f"/api/clones/{clone['id']}/talks",
                       json={"text": "fourth"}, headers=_h(tok)).status_code == 429


def test_list_pagination_slices(client):
    tok, _ = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    for i in range(3):
        client.post(f"/api/clones/{clone['id']}/talks",
                    json={"text": f"line {i}"}, headers=_h(tok))
    page1 = client.get(f"/api/clones/{clone['id']}/talks?limit=2",
                       headers=_h(tok)).json()["talks"]
    page2 = client.get(f"/api/clones/{clone['id']}/talks?limit=2&offset=2",
                       headers=_h(tok)).json()["talks"]
    assert len(page1) == 2 and len(page2) == 1
    assert {t["id"] for t in page1}.isdisjoint({t["id"] for t in page2})
    everything = client.get(f"/api/clones/{clone['id']}/talks",
                            headers=_h(tok)).json()["talks"]
    assert len(everything) == 3


# ----- 20. removal also starts the cooling-off -----

def test_removed_connection_cannot_be_reasked_at_once(client):
    a_tok, a_id, b_tok, b_id, clone, cid = _pair(client)
    gone = client.delete(f"/api/connections/{cid}", headers=_h(a_tok))
    assert gone.status_code == 200
    res = client.post("/api/connections", json={"email": "b@example.com"},
                      headers=_h(a_tok))
    assert res.status_code == 409


# ----- 21. health -----

def test_health_reports_database(client):
    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True and body["app"] == "TwinVisit" and body["db"] == "ok"
    assert "worker_alive" in body["voice"]  # clone worker liveness


def test_health_reports_database_failure(client, monkeypatch):
    from app import db

    def _boom(*args, **kwargs):
        raise sqlite3.OperationalError("gone")

    monkeypatch.setattr(db, "connect", _boom)
    res = client.get("/health")
    assert res.status_code == 503
    assert res.json()["ok"] is False


# ----- 22. summaries redact a removed connection -----

def test_room_summaries_redact_removed_guest(client):
    a_tok, a_id, b_tok, b_id, clone, cid = _pair(client)
    room = _open_room(client, a_tok, b_tok, clone, b_id, a_id)
    client.post(f"/api/rooms/{room['id']}/events",
                json={"kind": "message", "text": "hello there"}, headers=_h(b_tok))
    ended = client.post(f"/api/rooms/{room['id']}/end", headers=_h(a_tok))
    assert ended.status_code == 200, ended.text
    before = client.get("/api/room-summaries", headers=_h(a_tok)).json()["summaries"]
    assert before and before[0]["guest_email"] == "b@example.com"
    # Remove the connection: the summary stays, the identity goes.
    assert client.delete(f"/api/connections/{cid}",
                         headers=_h(a_tok)).status_code == 200
    after = client.get("/api/room-summaries", headers=_h(a_tok)).json()["summaries"]
    assert len(after) == 1
    row = after[0]
    assert row["guest_email"] == ""
    assert row["guest_name"] == "Former connection"
    assert row["guest"]["email"] == ""
    assert row["guest"]["display_name"] == "Former connection"
    assert row["clone_name"] == clone["name"]  # the record itself survives
    assert "b@example.com" not in str(row)


# ----- 23. concurrent room posts -----

def test_concurrent_room_posts_keep_gapless_sequence(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    room = _open_room(client, a_tok, b_tok, clone, b_id, a_id)
    from app import db
    from app.main import _append_event

    errors = []

    def _post_many(n):
        try:
            conn = db.connect()
            try:
                for i in range(5):
                    _append_event(conn, room["id"], b_id, "message",
                                  f"line {n}-{i}", "en-US", None)
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:  # collected, asserted below
            errors.append(exc)

    threads = [threading.Thread(target=_post_many, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    rows = _db("SELECT seq FROM room_events WHERE room_id = ? AND kind = 'message'"
               " ORDER BY seq", (room["id"],))
    seqs = [r["seq"] for r in rows]
    assert len(seqs) == 30
    assert seqs == list(range(seqs[0], seqs[0] + 30))  # unique + gapless


# ----- 24. IANA time zones -----

def test_capsule_delivery_honours_zone_across_dst(client):
    tok, _ = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    # 2027-03-14 is Vancouver's spring-forward day: by 09:00 the
    # zone is on daylight time (UTC-7), so 09:00 local is 16:00
    # UTC — not the 17:00 a stale -480 offset would give.
    made = client.post(f"/api/clones/{clone['id']}/capsules", json=_capsule_body(
        deliver_at="2027-03-14T09:00", tz_offset_minutes=-480,
        tz_name="America/Vancouver"), headers=_h(tok))
    assert made.status_code == 201, made.text
    rows = _db("SELECT deliver_at_utc FROM capsules WHERE id = ?", (made.json()["id"],))
    assert rows[0]["deliver_at_utc"] == "2027-03-14 16:00:00"
    # The same wall time with only the fixed offset lands an hour
    # later — the two modes are observably different.
    plain = client.post(f"/api/clones/{clone['id']}/capsules", json=_capsule_body(
        deliver_at="2027-03-14T09:00", tz_offset_minutes=-480), headers=_h(tok))
    assert plain.status_code == 201
    rows = _db("SELECT deliver_at_utc FROM capsules WHERE id = ?",
               (plain.json()["id"],))
    assert rows[0]["deliver_at_utc"] == "2027-03-14 17:00:00"
    # A zone name that does not exist is refused.
    bad = client.post(f"/api/clones/{clone['id']}/capsules", json=_capsule_body(
        tz_name="Mars/Olympus Mons"), headers=_h(tok))
    assert bad.status_code == 422


class _FakeNow(datetime):
    """A datetime stand-in pinned to one instant (DST test)."""

    FIXED = datetime(2026, 3, 8, 16, 5, tzinfo=timezone.utc)  # 09:05 PDT, a Sunday

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls.FIXED.replace(tzinfo=None)
        return cls.FIXED.astimezone(tz)


def test_checkin_due_uses_zone_not_stale_offset(client, monkeypatch):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    # Weekly on Sunday (weekday 6) at 09:00 Vancouver time; the
    # stored fixed offset is the stale winter one (-480).
    made = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": b_id, "weekday": 6,
        "local_time": "09:00", "tz_offset_minutes": -480,
        "tz_name": "America/Vancouver",
        "template_text": "Thinking of you this morning.",
        "language": "en-US"}, headers=_h(a_tok))
    assert made.status_code == 201, made.text
    assert made.json()["tz_name"] == "America/Vancouver"
    bad = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": b_id, "weekday": 6,
        "local_time": "09:00", "tz_offset_minutes": -480,
        "tz_name": "Nowhere/Special",
        "template_text": "x", "language": "en-US"}, headers=_h(a_tok))
    assert bad.status_code == 422
    # Pin "now" to 09:05 PDT on the spring-forward Sunday: with
    # the zone, the 09:00 check-in is due; with the stale offset
    # it would read 08:05 and not be due for another hour.
    from app import main
    monkeypatch.setattr(main, "datetime", _FakeNow)
    due = client.get("/api/checkins/due", headers=_h(a_tok)).json()["checkins"]
    assert [c["id"] for c in due] == [made.json()["id"]]
