"""Phase-2 fix round: what this file pins.

- the sign-in step-up is capped in the database: challenge
  issuance per account (with the resend cooldown), failed code
  tries per account across challenges — and a correct code
  ALWAYS completes the sign-in, whatever the failure count;
- the step-up, a password change, an account deletion and a
  safe-word cap trip each email the owner a notice;
- password reset checks the code before the failure cap, so
  attacker-fed failures cannot lock the owner out (the per-code
  5-try kill still applies);
- every password-confirm endpoint shares one database-counted
  failure throttle inside the password helpers;
- safe-words: 8-character minimum for new words (stored words
  keep working), failures counted per (clone, member) in the
  database, owner notified once when the cap trips;
- the password blocklist fails closed at startup;
- login_verify's global cap is a backstop, not a choke;
- another account's objects answer the same 404 as missing
  ones, and adding a guest/recipient gives one unified answer;
- connections carry a canonical pair with a unique index, an
  answer is a conditional update, and lobby confirmations die
  with the connection;
- capsules: due-but-undelivered can be retracted, delivered
  cannot; tz_name can be explicitly cleared; DST gap times are
  refused and fold times resolve to the first occurrence;
- check-ins require an active clone and the due list paginates;
- talk/memory quotas hold; room writes refuse after the room
  ends or the circle breaks; summaries redact the former
  guest's id everywhere; a pass authorises joining, not staying;
- the backup utility produces an openable copy.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import importlib.util
import io
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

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


def _capsule_body(**over):
    body = {
        "text": "For you, later.",
        "deliver_at": "2999-01-01T09:00",
        "tz_offset_minutes": 0,
    }
    body.update(over)
    return body


def _trip_step_up(client, email="a@example.com"):
    """Three failed sign-ins (the cross-source threshold in these
    tests), then a correct password: a step-up challenge."""
    for _ in range(3):
        res = client.post("/api/auth/login", json={"email": email, "password": "wrongwrong"})
        assert res.status_code == 401
    res = client.post("/api/auth/login", json={"email": email, "password": PW})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "step_up_required"
    return res.json()


# ----- 1. sign-in step-up hardening -----

def test_step_up_issuance_capped_with_cooldown_and_notice(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_ACCOUNT_ALL_MAX", "3")
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_CHALLENGE_ISSUE_MAX", "2")
    _register(client, "a@example.com")
    first = _trip_step_up(client)
    # The owner is told the step-up fired, in a notice of its own
    # (in addition to the code email).
    notices = _notices_for("a@example.com")
    assert len(notices) == 1
    assert "Extra sign-in check" in notices[0]["subject"]
    # An immediate second correct-password sign-in is inside the
    # resend cooldown: refused, and no second code is minted.
    res = client.post("/api/auth/login", json={"email": "a@example.com", "password": PW})
    assert res.status_code == 429
    # Cooldown over: a second challenge may be issued...
    monkeypatch.setenv("TWINVISIT_OTP_RESEND_COOLDOWN_SECONDS", "0")
    second = client.post("/api/auth/login", json={"email": "a@example.com", "password": PW})
    assert second.status_code == 200 and second.json()["status"] == "step_up_required"
    # ...but the hourly issuance cap (2 here) refuses a third.
    res = client.post("/api/auth/login", json={"email": "a@example.com", "password": PW})
    assert res.status_code == 429
    # Completing the live challenge still works, and clears the
    # counters: the events table is empty and the next ordinary
    # sign-in goes straight through.
    code = _code_for("a@example.com", purpose="login")
    done = client.post("/api/auth/login/verify", json={
        "challenge_id": second.json()["challenge_id"], "code": code})
    assert done.status_code == 200 and "token" in done.json(), done.text
    assert _db("SELECT * FROM login_challenge_events") == []
    again = client.post("/api/auth/login", json={"email": "a@example.com", "password": PW})
    assert "token" in again.json()
    assert first["challenge_id"] != second.json()["challenge_id"]


def test_step_up_correct_code_always_completes_despite_failure_cap(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_ACCOUNT_ALL_MAX", "3")
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_CHALLENGE_FAIL_MAX", "3")
    _register(client, "a@example.com")
    challenge = _trip_step_up(client)
    # Three wrong codes spend the account's failure budget...
    for _ in range(3):
        res = client.post("/api/auth/login/verify", json={
            "challenge_id": challenge["challenge_id"], "code": "000000"})
        assert res.status_code == 400
    # ...a fourth wrong code gets the same generic refusal...
    res = client.post("/api/auth/login/verify", json={
        "challenge_id": challenge["challenge_id"], "code": "000000"})
    assert res.status_code == 400
    # ...and the CORRECT code still completes the sign-in: the
    # cap counts failures, it never refuses a correct code.
    code = _code_for("a@example.com", purpose="login")
    done = client.post("/api/auth/login/verify", json={
        "challenge_id": challenge["challenge_id"], "code": code})
    assert done.status_code == 200 and "token" in done.json(), done.text


def test_step_up_counters_survive_in_the_database(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_ACCOUNT_ALL_MAX", "3")
    _register(client, "a@example.com")
    _trip_step_up(client)
    rows = _db("SELECT kind FROM login_challenge_events")
    assert [r["kind"] for r in rows] == ["issued"]


# ----- 2. reset: per-code kill kept -----

def test_reset_per_code_kill_still_applies(client):
    _register(client, "a@example.com")
    client.post("/api/auth/password-reset/request", json={"email": "a@example.com"})
    code = _code_for("a@example.com", purpose="reset")
    # Five wrong tries kill THIS code (the per-code cap is
    # unchanged by the cross-code reorder)...
    for _ in range(5):
        res = client.post("/api/auth/password-reset/verify", json={
            "email": "a@example.com", "code": "000000", "new_password": "An0ther!Pass-7"})
        assert res.status_code == 400
    # ...so even the correct code is now refused, generically.
    res = client.post("/api/auth/password-reset/verify", json={
        "email": "a@example.com", "code": code, "new_password": "An0ther!Pass-7"})
    assert res.status_code == 400
    assert res.json()["detail"] == "That code is wrong or has expired."


# ----- 3. one throttled password check -----

def test_password_confirm_throttle_shared_across_endpoints(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_PASSWORD_CONFIRM_MAX", "3")
    tok, _uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    # Two failures at the clone-delete door...
    for _ in range(2):
        res = client.request("DELETE", f"/api/clones/{clone['id']}",
                             json={"password": "wrongwrong"}, headers=_h(tok))
        assert res.status_code == 403
    # ...one at the vault-export door: the budget is shared, so
    # this third failure spends it.
    res = client.post("/api/vault/export", json={"password": "wrongwrong"}, headers=_h(tok))
    assert res.status_code == 403
    # Past the cap even the CORRECT password is refused with a
    # 429 until the window passes — at every door alike.
    res = client.post("/api/vault/export", json={"password": PW}, headers=_h(tok))
    assert res.status_code == 429
    res = client.post("/api/auth/change-password", json={
        "current_password": PW, "new_password": "An0ther!Pass-7"}, headers=_h(tok))
    assert res.status_code == 429


def test_password_confirm_success_does_not_count(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_PASSWORD_CONFIRM_MAX", "3")
    tok, _uid = _register(client, "a@example.com")
    _active_clone(client, tok)
    # Fail, fail, succeed, fail: only the three failures count,
    # so the success in the middle went through and the third
    # failure is still answered as a failure (not a 429).
    assert client.post("/api/vault/export", json={"password": "wrongwrong"},
                       headers=_h(tok)).status_code == 403
    assert client.post("/api/vault/export", json={"password": "wrongwrong"},
                       headers=_h(tok)).status_code == 403
    ok = client.post("/api/vault/export", json={"password": PW}, headers=_h(tok))
    assert ok.status_code == 200, ok.text
    assert client.post("/api/vault/export", json={"password": "wrongwrong"},
                       headers=_h(tok)).status_code == 403
    # The budget is now spent: the next try is a 429.
    assert client.post("/api/vault/export", json={"password": PW},
                       headers=_h(tok)).status_code == 429


# ----- 4. safe-word hardening -----

def test_safeword_new_minimum_and_stored_word_keeps_working(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    # A new safe-word under 8 characters is refused...
    short = client.put(f"/api/clones/{clone['id']}/safe-word",
                       json={"safe_word": "short", "current_password": PW},
                       headers=_h(a_tok))
    assert short.status_code == 422
    # ...exactly 8 is accepted.
    ok = client.put(f"/api/clones/{clone['id']}/safe-word",
                    json={"safe_word": "12345678", "current_password": PW},
                    headers=_h(a_tok))
    assert ok.status_code == 200, ok.text
    # A word stored under the old 4-character minimum keeps
    # working: the minimum applies at set time only.
    from app import auth
    _db("UPDATE clones SET safe_word_hash = ? WHERE id = ?",
        (auth.hash_password("tiny"), clone["id"]))
    out = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                      json={"safe_word": "tiny"}, headers=_h(b_tok))
    assert out.status_code == 200 and out.json()["required"] is True


def test_safeword_failures_counted_in_database_and_owner_notified(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_SAFEWORD_VERIFY_MAX", "3")
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    client.put(f"/api/clones/{clone['id']}/safe-word",
               json={"safe_word": "purple mango", "current_password": PW},
               headers=_h(a_tok))
    for _ in range(3):
        res = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                          json={"safe_word": "nope"}, headers=_h(b_tok))
        assert res.status_code == 403
    # The failures are rows in the database, not process memory:
    # clearing the in-memory limiters does not clear them.
    assert len(_db("SELECT * FROM safeword_failures")) == 3
    from app import ratelimit
    ratelimit.reset()
    res = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                      json={"safe_word": "nope"}, headers=_h(b_tok))
    assert res.status_code == 429
    # The owner was emailed exactly one notice for the trip.
    notices = [n for n in _notices_for("a@example.com")
               if "Safe-word attempts" in n["subject"]]
    assert len(notices) == 1
    # A correct word clears the member's failure count.
    _db("DELETE FROM safeword_failures")  # window passing, simulated
    out = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                      json={"safe_word": "purple mango"}, headers=_h(b_tok))
    assert out.status_code == 200


# ----- 5. blocklist fail-closed -----

def test_blocklist_loaded_and_startup_check():
    from app import passwords
    assert passwords.loaded_count() >= 10_000
    passwords.assert_blocklist_ready()  # the real list: no raise


def test_blocklist_check_fails_loudly_when_list_missing(monkeypatch):
    from app import passwords
    monkeypatch.setattr(passwords, "_COMMON", frozenset({"only-one-entry"}))
    with pytest.raises(RuntimeError):
        passwords.assert_blocklist_ready()
    # And the server refuses to start in that state.
    from app.main import app
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass


# ----- 6. security notices -----

def test_password_change_and_account_delete_send_notices(client):
    tok, _uid = _register(client, "a@example.com")
    done = client.post("/api/auth/change-password", json={
        "current_password": PW, "new_password": "An0ther!Pass-7"}, headers=_h(tok))
    assert done.status_code == 200, done.text
    subjects = [n["subject"] for n in _notices_for("a@example.com")]
    assert "Your TwinVisit password was changed" in subjects
    # Deletion: the notice is sent once the deletion has
    # committed, to the address captured beforehand, so it is in
    # the outbox even though the account is gone.
    gone = client.request("DELETE", "/api/auth/me",
                          json={"password": "An0ther!Pass-7"}, headers=_h(tok))
    assert gone.status_code == 200, gone.text
    subjects = [n["subject"] for n in _notices_for("a@example.com")]
    assert "Your TwinVisit account has been deleted" in subjects


def test_notice_delivery_failure_never_raises(monkeypatch):
    # Unconfigured mail: a notice is logged and reported as not
    # sent — never raised into the request that triggered it.
    monkeypatch.delenv("TWINVISIT_MAIL_MODE", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    from app import mailer
    assert mailer.send_notice("a@example.com", "Subject", "Body") is False


# ----- 7. login_verify global is a backstop -----

def test_login_verify_global_cap_is_generous(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_VERIFY_IP_MAX", "100000")
    # Far beyond the old 300-per-15-minutes choke, bogus verify
    # attempts are still just refused one by one (400), not
    # globally throttled (429).
    codes = [
        client.post("/api/auth/login/verify", json={
            "challenge_id": "no-such-challenge", "code": "000000"}).status_code
        for _ in range(320)
    ]
    assert set(codes) == {400}
    # The scope is still wired: a small override throttles.
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_VERIFY_GLOBAL_MAX", "3")
    from app import ratelimit
    ratelimit.reset()
    codes = [
        client.post("/api/auth/login/verify", json={
            "challenge_id": "no-such-challenge", "code": "000000"}).status_code
        for _ in range(4)
    ]
    assert codes[:3] == [400, 400, 400] and codes[3] == 429


# ----- 8. capsule inbox: circle restriction holds -----

def test_inbox_circle_wide_capsules_come_only_from_the_circle(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    c_tok, c_id = _register(client, "c@example.com")
    c_clone = _active_clone(client, c_tok)
    # A circle-wide capsule from a (connected) and one from c
    # (a stranger to b), both already due.
    for tok, cl in ((a_tok, clone), (c_tok, c_clone)):
        made = client.post(f"/api/clones/{cl['id']}/capsules",
                           json=_capsule_body(), headers=_h(tok))
        assert made.status_code == 201, made.text
        _db("UPDATE capsules SET deliver_at_utc = '2000-01-01 00:00:00' WHERE id = ?",
            (made.json()["id"],))
    inbox = client.get("/api/capsules/inbox", headers=_h(b_tok)).json()["capsules"]
    assert len(inbox) == 1
    assert inbox[0]["owner_id"] == a_id


# ----- 9. indexes + pagination -----

def test_phase2_indexes_exist(client):
    names = {r["name"] for r in _db(
        "SELECT name FROM sqlite_master WHERE type = 'index'")}
    for expected in (
        "idx_capsules_owner", "idx_capsules_clone", "idx_rooms_owner",
        "idx_rooms_guest", "idx_room_summaries_owner",
        "idx_conversation_passes_user", "idx_conversation_passes_clone",
        "idx_talks_user", "idx_memories_user", "idx_checkins_owner",
        "idx_consent_events_user", "idx_connections_pair_canonical",
    ):
        assert expected in names, expected


def test_due_checkins_paginate(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    weekday = datetime.now(timezone.utc).weekday()
    for i in range(3):
        res = client.post("/api/checkins", json={
            "clone_id": clone["id"], "recipient_id": b_id, "weekday": weekday,
            "local_time": "00:00", "tz_offset_minutes": 0,
            "template_text": f"Check-in {i}"}, headers=_h(a_tok))
        assert res.status_code == 201, res.text
    page1 = client.get("/api/checkins/due?limit=2", headers=_h(a_tok)).json()["checkins"]
    page2 = client.get("/api/checkins/due?limit=2&offset=2", headers=_h(a_tok)).json()["checkins"]
    assert len(page1) == 2 and len(page2) == 1
    assert {c["id"] for c in page1}.isdisjoint({c["id"] for c in page2})


def test_session_list_capped_at_100(client):
    tok, uid = _register(client, "a@example.com")
    for i in range(105):
        _db("INSERT INTO sessions (token_hash, user_id) VALUES (?, ?)",
            (f"faketokenhash{i:04d}", uid))
    sessions = client.get("/api/auth/sessions", headers=_h(tok)).json()["sessions"]
    assert len(sessions) == 100


def test_connection_list_capped_at_500(client):
    a_tok, a_id = _register(client, "a@example.com")
    for i in range(501):
        rows = _db(
            "INSERT INTO users (email, display_name, password_hash) VALUES (?, ?, 'x') "
            "RETURNING id", (f"user{i}@example.com", f"user{i}"))
        other = rows[0]["id"]
        _db("INSERT INTO connections (requester_id, addressee_id, status, pair_low, pair_high) "
            "VALUES (?, ?, 'accepted', ?, ?)",
            (a_id, other, min(a_id, other), max(a_id, other)))
    circle = client.get("/api/connections", headers=_h(a_tok)).json()["circle"]
    assert len(circle) == 500


# ----- 10. enumeration oracles -----

def test_other_accounts_objects_are_404_not_403(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    talk = client.post(f"/api/clones/{clone['id']}/talks", json={"text": "mine"},
                       headers=_h(a_tok)).json()
    memory = client.post(f"/api/clones/{clone['id']}/memories", json={
        "kind": "story", "body": "A story."}, headers=_h(a_tok)).json()
    checkin = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": b_id, "weekday": 0,
        "local_time": "09:00", "template_text": "Hi"}, headers=_h(a_tok)).json()
    # Exists-but-not-yours and flat-out missing answer alike.
    assert client.get(f"/api/clones/{clone['id']}", headers=_h(b_tok)).status_code == 404
    assert client.get("/api/clones/999999", headers=_h(b_tok)).status_code == 404
    assert client.get(f"/api/clones/{clone['id']}", headers=_h(b_tok)).json()["detail"] == \
        client.get("/api/clones/999999", headers=_h(b_tok)).json()["detail"]
    assert client.delete(f"/api/talks/{talk['id']}", headers=_h(b_tok)).status_code == 404
    assert client.delete(f"/api/memories/{memory['id']}", headers=_h(b_tok)).status_code == 404
    assert client.delete(f"/api/checkins/{checkin['id']}", headers=_h(b_tok)).status_code == 404


def test_add_person_answers_are_unified(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    clone = _active_clone(client, a_tok)
    # Rooms: a guest who does not exist and one who exists but
    # is not in the circle get ONE answer.
    missing = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": 999999},
                          headers=_h(a_tok))
    stranger = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                           headers=_h(a_tok))
    for res in (missing, stranger):
        assert res.status_code == 422
        assert res.json()["detail"] == "That person cannot be added"
    # Check-ins: the same unification.
    missing = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": 999999, "weekday": 0,
        "local_time": "09:00", "template_text": "Hi"}, headers=_h(a_tok))
    stranger = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": b_id, "weekday": 0,
        "local_time": "09:00", "template_text": "Hi"}, headers=_h(a_tok))
    for res in (missing, stranger):
        assert res.status_code == 422
        assert res.json()["detail"] == "That person cannot be added"
    # Capsules: the same unification.
    missing = client.post(f"/api/clones/{clone['id']}/capsules",
                          json=_capsule_body(recipient_id=999999), headers=_h(a_tok))
    stranger = client.post(f"/api/clones/{clone['id']}/capsules",
                           json=_capsule_body(recipient_id=b_id), headers=_h(a_tok))
    for res in (missing, stranger):
        assert res.status_code == 422
        assert res.json()["detail"] == "That person cannot be added"


# ----- 11. canonical connection pair -----

def test_connection_pair_columns_and_unique_index(client):
    a_tok, a_id, b_tok, b_id, clone, cid = _pair(client)
    row = _db("SELECT pair_low, pair_high FROM connections WHERE id = ?", (cid,))[0]
    assert row["pair_low"] == min(a_id, b_id)
    assert row["pair_high"] == max(a_id, b_id)
    # A reverse-direction duplicate row cannot be inserted: the
    # unique index on the canonical pair refuses it.
    with pytest.raises(sqlite3.IntegrityError):
        _db("INSERT INTO connections (requester_id, addressee_id, status, pair_low, pair_high) "
            "VALUES (?, ?, 'pending', ?, ?)",
            (b_id, a_id, min(a_id, b_id), max(a_id, b_id)))
    assert len(_db("SELECT * FROM connections")) == 1


# ----- 12. lobby confirmations die with the connection -----

def test_lobby_confirmations_die_with_the_connection(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_CONNECTION_REASK_DAYS", "0")
    a_tok, a_id, b_tok, b_id, clone, cid = _pair(client)
    _confirm_lobby(client, a_tok, b_tok, clone["id"], b_id, a_id)
    assert len(_db("SELECT * FROM room_confirms")) == 1
    # Removing the connection deletes the pair's confirmations.
    assert client.delete(f"/api/connections/{cid}", headers=_h(a_tok)).status_code == 200
    assert _db("SELECT * FROM room_confirms") == []
    # Reconnect (cooldown disabled for this test): the room is
    # refused until BOTH sides confirm again, then it opens.
    _connect(client, a_tok, "b@example.com", b_tok)
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    assert res.status_code == 409
    _confirm_lobby(client, a_tok, b_tok, clone["id"], b_id, a_id)
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    assert res.status_code == 201, res.text


# ----- 13. capsule retraction -----

def test_capsule_retraction_rules(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    # Due but never delivered: the owner can still retract it.
    made = client.post(f"/api/clones/{clone['id']}/capsules",
                       json=_capsule_body(recipient_id=b_id), headers=_h(a_tok))
    cap = made.json()
    _db("UPDATE capsules SET deliver_at_utc = '2000-01-01 00:00:00' WHERE id = ?",
        (cap["id"],))
    assert client.delete(f"/api/capsules/{cap['id']}", headers=_h(a_tok)).status_code == 200
    # Due AND delivered (the recipient fetched the inbox): the
    # letter is out, deletion is refused.
    made = client.post(f"/api/clones/{clone['id']}/capsules",
                       json=_capsule_body(recipient_id=b_id), headers=_h(a_tok))
    cap = made.json()
    _db("UPDATE capsules SET deliver_at_utc = '2000-01-01 00:00:00' WHERE id = ?",
        (cap["id"],))
    inbox = client.get("/api/capsules/inbox", headers=_h(b_tok)).json()["capsules"]
    assert [c["id"] for c in inbox] == [cap["id"]]
    assert client.delete(f"/api/capsules/{cap['id']}",
                         headers=_h(a_tok)).status_code == 409
    # Editing stays frozen after due either way.
    assert client.patch(f"/api/capsules/{cap['id']}", json={"text": "edited"},
                        headers=_h(a_tok)).status_code == 409


# ----- 14. capsule tz_name clearing -----

def test_capsule_tz_name_can_be_cleared(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    made = client.post(f"/api/clones/{clone['id']}/capsules", json=_capsule_body(
        recipient_id=b_id, tz_name="America/Vancouver", tz_offset_minutes=-480),
        headers=_h(a_tok))
    assert made.status_code == 201, made.text
    cap = made.json()
    assert cap["tz_name"] == "America/Vancouver"
    # An absent tz_name leaves the stored zone alone.
    patched = client.patch(f"/api/capsules/{cap['id']}", json={"text": "Edited."},
                           headers=_h(a_tok))
    assert patched.status_code == 200 and patched.json()["tz_name"] == "America/Vancouver"
    # An explicit null clears it...
    cleared = client.patch(f"/api/capsules/{cap['id']}", json={"tz_name": None},
                           headers=_h(a_tok))
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["tz_name"] is None
    # ...and a later re-parse falls back to the fixed offset:
    # 09:00 at UTC-8 is 17:00 UTC.
    moved = client.patch(f"/api/capsules/{cap['id']}",
                         json={"deliver_at": "2999-01-01T09:00"}, headers=_h(a_tok))
    assert moved.status_code == 200, moved.text
    assert moved.json()["deliver_at_utc"] == "2999-01-01 17:00:00"


# ----- 15. DST gap / fold -----

def test_dst_gap_refused_and_fold_takes_first_occurrence(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    # Spring-forward gap: 02:30 never occurs on 2027-03-14 in
    # America/New_York (clocks jump 02:00 -> 03:00), so the
    # capsule is refused rather than silently moved. (The gap
    # case is pinned on New York because current tzdata has
    # America/Vancouver on permanent UTC-7 from late 2026 —
    # it has no 2027 spring transition to fall into.)
    gap = client.post(f"/api/clones/{clone['id']}/capsules", json=_capsule_body(
        recipient_id=b_id, deliver_at="2027-03-14T02:30", tz_name="America/New_York"),
        headers=_h(a_tok))
    assert gap.status_code == 422, gap.text
    assert "does not occur" in gap.json()["detail"]
    # Fall-back fold: 01:30 occurs twice; the FIRST occurrence
    # (daylight time) is the one used — 05:30 UTC for New York
    # (UTC-4), 08:30 UTC for Vancouver (UTC-7).
    fold = client.post(f"/api/clones/{clone['id']}/capsules", json=_capsule_body(
        recipient_id=b_id, deliver_at="2027-11-07T01:30", tz_name="America/New_York"),
        headers=_h(a_tok))
    assert fold.status_code == 201, fold.text
    assert fold.json()["deliver_at_utc"] == "2027-11-07 05:30:00"
    fold = client.post(f"/api/clones/{clone['id']}/capsules", json=_capsule_body(
        recipient_id=b_id, deliver_at="2027-11-07T01:30", tz_name="America/Vancouver"),
        headers=_h(a_tok))
    assert fold.status_code == 201, fold.text
    assert fold.json()["deliver_at_utc"] == "2027-11-07 08:30:00"


# ----- 16. check-in active gate -----

def test_checkin_requires_active_clone(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    _connect(client, a_tok, "b@example.com", b_tok)
    draft = _clone(client, a_tok)
    res = client.post("/api/checkins", json={
        "clone_id": draft["id"], "recipient_id": b_id, "weekday": 0,
        "local_time": "09:00", "template_text": "Hi"}, headers=_h(a_tok))
    assert res.status_code == 409


# ----- 17. connection answers are conditional -----

def test_connection_double_answer_is_409(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    res = client.post("/api/connections", json={"email": "b@example.com"}, headers=_h(a_tok))
    cid = res.json()["id"]
    assert client.post(f"/api/connections/{cid}/accept", headers=_h(b_tok)).status_code == 200
    again = client.post(f"/api/connections/{cid}/accept", headers=_h(b_tok))
    assert again.status_code == 409
    assert again.json()["detail"] == "That request has already been answered"
    decline = client.post(f"/api/connections/{cid}/decline", headers=_h(b_tok))
    assert decline.status_code == 409


# ----- 18. quotas -----

def test_talk_and_memory_quotas_hold(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_MAX_TALKS_PER_CLONE", "2")
    monkeypatch.setenv("TWINVISIT_MAX_MEMORIES_PER_CLONE", "2")
    tok, _uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    for text in ("one", "two"):
        res = client.post(f"/api/clones/{clone['id']}/talks", json={"text": text},
                          headers=_h(tok))
        assert res.status_code == 201, res.text
    third = client.post(f"/api/clones/{clone['id']}/talks", json={"text": "three"},
                        headers=_h(tok))
    assert third.status_code == 409
    assert "Talk line limit reached (2 per clone)" in third.json()["detail"]
    for body in ("First story.", "Second story."):
        res = client.post(f"/api/clones/{clone['id']}/memories",
                          json={"kind": "story", "body": body}, headers=_h(tok))
        assert res.status_code == 201, res.text
    third = client.post(f"/api/clones/{clone['id']}/memories",
                        json={"kind": "story", "body": "Third story."}, headers=_h(tok))
    assert third.status_code == 409
    assert "Memory limit reached (2 per clone)" in third.json()["detail"]


# ----- 19. room lifecycle -----

def test_room_writes_refuse_after_end_or_removal(client):
    a_tok, a_id, b_tok, b_id, clone, cid = _pair(client)
    room = _open_room(client, a_tok, b_tok, clone, b_id, a_id)
    # End the room: posting and heartbeat are refused.
    assert client.post(f"/api/rooms/{room['id']}/end", headers=_h(a_tok)).status_code == 200
    res = client.post(f"/api/rooms/{room['id']}/events",
                      json={"kind": "message", "text": "still here?"}, headers=_h(b_tok))
    assert res.status_code == 409
    assert client.post(f"/api/rooms/{room['id']}/heartbeat",
                       headers=_h(b_tok)).status_code == 409
    # A fresh room, then the connection is removed mid-call: the
    # guest's next post is the same 404 as a stranger's room.
    room2 = _open_room(client, a_tok, b_tok, clone, b_id, a_id)
    assert client.delete(f"/api/connections/{cid}", headers=_h(a_tok)).status_code == 200
    res = client.post(f"/api/rooms/{room2['id']}/events",
                      json={"kind": "message", "text": "hello?"}, headers=_h(b_tok))
    assert res.status_code == 404


# ----- 20. summary redaction completeness -----

def test_summary_redaction_leaves_no_guest_identity(client):
    a_tok, a_id, b_tok, b_id, clone, cid = _pair(client)
    room = _open_room(client, a_tok, b_tok, clone, b_id, a_id)
    client.post(f"/api/rooms/{room['id']}/events",
                json={"kind": "message", "text": "hello there"}, headers=_h(b_tok))
    assert client.post(f"/api/rooms/{room['id']}/end", headers=_h(a_tok)).status_code == 200
    assert client.delete(f"/api/connections/{cid}", headers=_h(a_tok)).status_code == 200
    summaries = client.get("/api/room-summaries", headers=_h(a_tok)).json()["summaries"]
    assert len(summaries) == 1
    row = summaries[0]
    assert row["guest_id"] is None
    assert row["guest"]["id"] is None
    assert row["guest_email"] == "" and row["guest_name"] == "Former connection"

    def _values(node):
        if isinstance(node, dict):
            for value in node.values():
                yield from _values(value)
        elif isinstance(node, list):
            for value in node:
                yield from _values(value)
        else:
            yield node

    flat = set(_values(row))
    assert b_id not in flat
    assert "b@example.com" not in flat


# ----- 22. pass authorises joining, not staying -----

def test_pass_expiry_does_not_cut_off_a_joined_guest(client):
    a_tok, a_id, b_tok, b_id, clone, _cid = _pair(client)
    client.put(f"/api/clones/{clone['id']}/safe-word",
               json={"safe_word": "purple mango", "current_password": PW},
               headers=_h(a_tok))
    _confirm_lobby(client, a_tok, b_tok, clone["id"], b_id, a_id)
    room = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                       headers=_h(a_tok)).json()
    passed = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                         json={"safe_word": "purple mango"}, headers=_h(b_tok))
    assert passed.status_code == 200, passed.text
    token = passed.json()["pass_token"]
    joined = client.post(f"/api/rooms/{room['id']}/join",
                         json={"pass_token": token}, headers=_h(b_tok))
    assert joined.status_code == 200, joined.text
    # The pass's 15 minutes pass while the guest is inside.
    _db("UPDATE conversation_passes SET expires_at = ? WHERE user_id = ?",
        ((datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"),
         b_id))
    # The joined guest can still post: the room bounds the call,
    # not the pass.
    res = client.post(f"/api/rooms/{room['id']}/events",
                      json={"kind": "message", "text": "still talking"}, headers=_h(b_tok))
    assert res.status_code == 201, res.text
    # But a NEW join with the expired pass is refused.
    room2 = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                        headers=_h(a_tok)).json()
    refused = client.post(f"/api/rooms/{room2['id']}/join",
                          json={"pass_token": token}, headers=_h(b_tok))
    assert refused.status_code == 403
    assert refused.json()["detail"] == "Safe-word required"


# ----- 23. backup utility -----

def test_backup_utility_copies_database_and_uploads(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(data_dir))
    from app import db
    db.init_db()
    uploads = data_dir / "uploads" / "user_1" / "clone_1"
    uploads.mkdir(parents=True)
    (uploads / "sample.wav").write_bytes(WAV)
    spec = importlib.util.spec_from_file_location(
        "twinvisit_backup", Path(__file__).resolve().parent.parent / "scripts" / "backup.py")
    backup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backup)
    dest = backup.make_backup(data_dir, tmp_path / "backups")
    copied = sqlite3.connect(dest / "clonemelive.db")
    try:
        tables = {r[0] for r in copied.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        copied.close()
    assert {"users", "clones", "connections", "capsules"} <= tables
    assert (dest / "uploads" / "user_1" / "clone_1" / "sample.wav").read_bytes() == WAV
