"""Phase-3 fix round: what this file pins.

- account deletion DELETES check-ins addressed to the deleter
  (a recurring schedule does not get re-pointed at the
  placeholder), while records belonging to other owners — a
  capsule written for the deleter — still stand, anonymised;
- the deletion notice is sent only AFTER the deletion commits:
  a deletion that fails mid-transaction sends no notice and
  leaves the account standing;
- the vault export applies the summary list's redaction: a
  former guest's id (and ended_by, when it was them) is nulled
  in the exported copy only — the stored row is untouched;
- sign-up verify treats only a genuine duplicate (an integrity
  error from the users insert) as a 409 that spends the pending
  registration; any other failure propagates and the pending
  registration survives for a retry;
- a failed password-reset send cleans up only the exact reset
  row that request created — a newer row that raced in is the
  owner's live code and survives;
- a safe-word pass is one-per-member-per-clone: minting a new
  pass retires the member's earlier passes for that clone;
- room creation re-verifies the circle and the lobby
  confirmations inside the write transaction, not only in the
  pre-checks;
- the room-event append retries past five lost sequence races;
- the shared-memory read is bounded at 500 entries.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import sqlite3
import time

import pytest
from fastapi import HTTPException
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


def _notices_for(email):
    from app import mailer
    return [m for m in mailer.outbox if m["to"] == email and m["purpose"] == "notice"]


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
    clone = _active_clone(client, a_tok)
    cid = _connect(client, a_tok, "b@example.com", b_tok)
    return a_tok, a_id, b_tok, b_id, clone, cid


def _confirm_lobby(client, a_tok, b_tok, clone_id, b_id, a_id):
    r1 = client.post(f"/api/clones/{clone_id}/lobby-confirm",
                     json={"other_id": b_id}, headers=_h(a_tok))
    assert r1.status_code == 200, r1.text
    r2 = client.post(f"/api/clones/{clone_id}/lobby-confirm",
                     json={"other_id": a_id}, headers=_h(b_tok))
    assert r2.status_code == 200, r2.text


def _open_room(client, a_tok, b_tok, clone, b_id, a_id):
    _confirm_lobby(client, a_tok, b_tok, clone["id"], b_id, a_id)
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    assert res.status_code == 201, res.text
    room = res.json()
    joined = client.post(f"/api/rooms/{room['id']}/join", json={}, headers=_h(b_tok))
    assert joined.status_code == 200, joined.text
    return room


# ----- 1. account deletion: check-ins and the notice -----

def test_delete_account_deletes_checkins_addressed_to_deleter(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    # A schedules a recurring check-in ON B, and writes B a capsule.
    res = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": b_id, "weekday": 0,
        "local_time": "09:00", "template_text": "Thinking of you"}, headers=_h(a_tok))
    assert res.status_code == 201, res.text
    res = client.post(f"/api/clones/{clone['id']}/capsules", json={
        "recipient_id": b_id, "text": "For later.",
        "deliver_at": "2999-01-01T09:00", "tz_offset_minutes": 0}, headers=_h(a_tok))
    assert res.status_code == 201, res.text

    gone = client.request("DELETE", "/api/auth/me",
                          json={"password": PW}, headers=_h(b_tok))
    assert gone.status_code == 200, gone.text

    # The check-in addressed to B is GONE — not re-pointed at the
    # placeholder account the deletion created.
    assert _db("SELECT COUNT(*) AS n FROM checkins WHERE recipient_id = ?",
               (b_id,))[0]["n"] == 0
    placeholders = _db("SELECT id FROM users WHERE email LIKE 'deleted-%@deleted.invalid'")
    assert len(placeholders) == 1
    placeholder_id = placeholders[0]["id"]
    assert _db("SELECT COUNT(*) AS n FROM checkins WHERE recipient_id = ?",
               (placeholder_id,))[0]["n"] == 0
    # The capsule A wrote for B belongs to A: it still stands,
    # with B's place in it anonymised to the placeholder.
    capsules = _db("SELECT recipient_id FROM capsules WHERE owner_id = ?", (a_id,))
    assert len(capsules) == 1 and capsules[0]["recipient_id"] == placeholder_id
    # And the notice went out (after the commit) to B's address.
    subjects = [n["subject"] for n in _notices_for("b@example.com")]
    assert "Your TwinVisit account has been deleted" in subjects


def test_failed_account_deletion_sends_no_notice(client, monkeypatch):
    tok, uid = _register(client, "a@example.com")
    # Force the deletion transaction to fail: the placeholder
    # account it inserts collides with a row already there.
    monkeypatch.setattr("app.main.secrets.token_hex", lambda n: "ab" * n)
    _db("INSERT INTO users (email, display_name, password_hash) VALUES (?, ?, ?)",
        (f"deleted-{'ab' * 8}@deleted.invalid", "Deleted account", "x"))
    with pytest.raises(sqlite3.IntegrityError):
        client.request("DELETE", "/api/auth/me",
                       json={"password": PW}, headers=_h(tok))
    # No "your account has been deleted" notice for a deletion
    # that never happened, and the account is still standing.
    subjects = [n["subject"] for n in _notices_for("a@example.com")]
    assert "Your TwinVisit account has been deleted" not in subjects
    assert _db("SELECT COUNT(*) AS n FROM users WHERE id = ?", (uid,))[0]["n"] == 1


# ----- 2. vault export summary redaction -----

def test_vault_export_redacts_former_guest_summary(client):
    a_tok, a_id, b_tok, b_id, clone, cid = _pair(client)
    room = _open_room(client, a_tok, b_tok, clone, b_id, a_id)
    # The GUEST ends the call, so the summary names them twice
    # over: as guest and as the one who ended it.
    assert client.post(f"/api/rooms/{room['id']}/end", headers=_h(b_tok)).status_code == 200

    def _export():
        res = client.post("/api/vault/export", json={"password": PW}, headers=_h(a_tok))
        assert res.status_code == 200, res.text
        return res.json()["room_summaries"]

    # Still in the circle: the export names the guest in full.
    summaries = _export()
    assert len(summaries) == 1
    assert summaries[0]["guest_id"] == b_id and summaries[0]["ended_by"] == b_id
    # Out of the circle: the exported copy is redacted…
    assert client.delete(f"/api/connections/{cid}", headers=_h(a_tok)).status_code == 200
    summaries = _export()
    assert summaries[0]["guest_id"] is None and summaries[0]["ended_by"] is None
    # …but the stored row keeps the owner's full record.
    rows = _db("SELECT guest_id, ended_by FROM room_summaries WHERE owner_id = ?", (a_id,))
    assert rows[0]["guest_id"] == b_id and rows[0]["ended_by"] == b_id


# ----- 3. sign-up verify: only a duplicate is a 409 -----

def test_register_verify_duplicate_is_409_and_spends_pending(client):
    res = client.post("/api/auth/register", json={
        "email": "c@example.com", "password": PW, "display_name": "c",
        "age_confirmed": True})
    assert res.status_code == 201, res.text
    pending_id = res.json()["pending_id"]
    code = _code_for("c@example.com")
    # The email gets registered by another path before the code
    # is entered: the verify's insert now hits the unique email.
    _db("INSERT INTO users (email, display_name, password_hash) VALUES (?, ?, ?)",
        ("c@example.com", "c", "x"))
    done = client.post("/api/auth/register/verify",
                       json={"pending_id": pending_id, "code": code})
    assert done.status_code == 409, done.text
    assert _db("SELECT COUNT(*) AS n FROM pending_registrations WHERE email = ?",
               ("c@example.com",))[0]["n"] == 0


class _BoomOnUserInsert:
    """A connection stand-in whose users insert fails with a
    plain runtime error — a stand-in for any transient fault
    that is NOT a duplicate-email integrity error."""

    def __init__(self, real):
        self._real = real

    def execute(self, sql, params=()):
        if sql.lstrip().upper().startswith("INSERT INTO USERS"):
            raise RuntimeError("simulated transient failure")
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_register_verify_other_errors_propagate_and_pending_survives(client, monkeypatch):
    res = client.post("/api/auth/register", json={
        "email": "d@example.com", "password": PW, "display_name": "d",
        "age_confirmed": True})
    assert res.status_code == 201, res.text
    pending_id = res.json()["pending_id"]
    code = _code_for("d@example.com")
    from app import db
    real_connect = db.connect
    monkeypatch.setattr(db, "connect", lambda: _BoomOnUserInsert(real_connect()))
    with pytest.raises(RuntimeError):
        client.post("/api/auth/register/verify",
                    json={"pending_id": pending_id, "code": code})
    # The failure was NOT reported as "email exists", no account
    # was created, and the pending registration is still there.
    assert _db("SELECT COUNT(*) AS n FROM users WHERE email = ?",
               ("d@example.com",))[0]["n"] == 0
    assert _db("SELECT COUNT(*) AS n FROM pending_registrations WHERE email = ?",
               ("d@example.com",))[0]["n"] == 1
    # With the fault gone, the same code completes the sign-up.
    # (Restore just this one patch — a blanket undo would also
    # revert the fixture's environment.)
    monkeypatch.setattr(db, "connect", real_connect)
    done = client.post("/api/auth/register/verify",
                       json={"pending_id": pending_id, "code": code})
    assert done.status_code == 201, done.text


# ----- 4. reset cleanup removes only its own row -----

def test_reset_cleanup_removes_only_the_row_it_created(client, monkeypatch):
    _tok, uid = _register(client, "a@example.com")
    from app import mailer

    def _racing_send(to, code, purpose):
        # While this request's send is in flight, a NEWER reset
        # request replaces the row (the table's flow deletes and
        # re-inserts). The newer row is the owner's live code.
        _db("DELETE FROM password_resets WHERE email = ?", (to,))
        _db("INSERT INTO password_resets "
            "(user_id, email, code_hash, code_sent_at, code_expires_at) "
            "VALUES (?, ?, 'sentinel-hash', ?, ?)",
            (uid, to, time.time(), time.time() + 600))
        raise mailer.MailDeliveryError("simulated send failure")

    monkeypatch.setattr(mailer, "send_code", _racing_send)
    res = client.post("/api/auth/password-reset/request",
                      json={"email": "a@example.com"})
    assert res.status_code == 200, res.text
    rows = _db("SELECT code_hash FROM password_resets WHERE email = ?",
               ("a@example.com",))
    assert len(rows) == 1 and rows[0]["code_hash"] == "sentinel-hash"


# ----- 5. one live pass per member per clone -----

def test_safe_word_new_pass_retires_the_previous_one(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    res = client.put(f"/api/clones/{clone['id']}/safe-word",
                     json={"safe_word": "purple mango", "current_password": PW},
                     headers=_h(a_tok))
    assert res.status_code == 200, res.text
    first = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                        json={"safe_word": "purple mango"}, headers=_h(b_tok))
    assert first.status_code == 200, first.text
    second = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                         json={"safe_word": "purple mango"}, headers=_h(b_tok))
    assert second.status_code == 200, second.text
    token1, token2 = first.json()["pass_token"], second.json()["pass_token"]
    assert token1 != token2
    from app.main import check_conversation_pass
    assert not check_conversation_pass(token1, b_id, clone["id"])
    assert check_conversation_pass(token2, b_id, clone["id"])
    rows = _db("SELECT COUNT(*) AS n FROM conversation_passes "
               "WHERE clone_id = ? AND user_id = ?", (clone["id"], b_id))
    assert rows[0]["n"] == 1


# ----- 6. room creation gates, pre-check and in-transaction -----

def test_create_room_refuses_stranger_and_unconfirmed_guest(client):
    a_tok, a_id = _register(client, "a@example.com")
    _b_tok, b_id = _register(client, "b@example.com")
    c_tok, c_id = _register(client, "c@example.com")
    clone = _active_clone(client, a_tok)
    # Not in the circle at all: the unified 422.
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": c_id},
                      headers=_h(a_tok))
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "That person cannot be added"
    # In the circle, but the lobby confirmations are missing.
    _connect(client, a_tok, "b@example.com", _b_tok)
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    assert res.status_code == 409, res.text
    assert res.json()["detail"].startswith("Lobby confirmations are not complete")


def test_create_room_rechecks_gates_on_the_write_connection(client, monkeypatch):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    clone = _active_clone(client, a_tok)
    from app import main
    # The pre-checks are neutralised, as if the world changed
    # between them and the write: the in-transaction re-check is
    # the only thing standing between this call and a room.
    monkeypatch.setattr(main, "are_connected", lambda *args: True)
    monkeypatch.setattr(main, "_require_confirmed", lambda *args: None)
    user = {"id": a_id, "email": "a@example.com", "display_name": "a"}
    body = main.RoomCreateBody(clone_id=clone["id"], guest_id=b_id)
    # No connection row exists: the write-time circle check fires.
    with pytest.raises(HTTPException) as caught:
        main.create_room(body, None, user)
    assert caught.value.status_code == 422
    assert caught.value.detail == "That person cannot be added"
    # A real connection now exists, but no lobby confirmations:
    # the write-time lobby check fires with the usual wording.
    _connect(client, a_tok, "b@example.com", b_tok)
    with pytest.raises(HTTPException) as caught:
        main.create_room(body, None, user)
    assert caught.value.status_code == 409
    assert caught.value.detail.startswith("Lobby confirmations are not complete")
    # Nothing was written by either refused attempt.
    assert _db("SELECT COUNT(*) AS n FROM rooms")[0]["n"] == 0


# ----- 7. event append retries -----

class _FlakyEventInsert:
    """A connection stand-in that loses the sequence race a set
    number of times before letting an event insert through."""

    def __init__(self, real, failures):
        self._real = real
        self._failures = failures

    def execute(self, sql, params=()):
        if sql.lstrip().upper().startswith("INSERT INTO ROOM_EVENTS") and self._failures > 0:
            self._failures -= 1
            raise sqlite3.IntegrityError("UNIQUE constraint failed: room_events.room_id, room_events.seq")
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_append_event_retries_past_five_lost_races(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    room = _open_room(client, a_tok, b_tok, clone, b_id, a_id)
    from app import db
    from app.main import _append_event
    # Six lost races in a row: the old bound of five attempts
    # would have raised; the append now lands.
    conn = db.connect()
    try:
        event = _append_event(_FlakyEventInsert(conn, 6), room["id"], b_id,
                              "message", "still landed")
        conn.commit()
    finally:
        conn.close()
    assert event["text"] == "still landed"
    # Twenty-five lost races exhaust the bound and the error surfaces.
    conn = db.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _append_event(_FlakyEventInsert(conn, 25), room["id"], b_id,
                          "message", "never lands")
        conn.rollback()
    finally:
        conn.close()


# ----- 8. shared-memory read is bounded by the quota -----

def test_shared_memories_bounded_by_quota_not_500(client):
    tok, uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    from app import db
    conn = db.connect()
    try:
        conn.executemany(
            "INSERT INTO memories (clone_id, user_id, kind, question, answer) "
            "VALUES (?, ?, 'qa', ?, ?)",
            [(clone["id"], uid, f"Question number {i}", f"Answer number {i}")
             for i in range(505)],
        )
        conn.commit()
    finally:
        conn.close()
    res = client.get(f"/api/clones/{clone['id']}/shared-memories", headers=_h(tok))
    assert res.status_code == 200, res.text
    # The read bound is the per-clone quota (1,000), not the old
    # fixed 500 that silently hid stored entries past it.
    assert len(res.json()["memories"]) == 505
    # Ask still matches over the bounded read.
    res = client.post(f"/api/clones/{clone['id']}/ask",
                      json={"question": "Question number 12"}, headers=_h(tok))
    assert res.status_code == 200, res.text
    assert res.json()["matched"] is True
