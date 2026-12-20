"""Phase-5 fix round: what this file pins.

- password-reset failures are counted in the database and gate
  the ISSUANCE of new reset codes (a correct code already issued
  always completes; the request answer stays the generic one);
  a completed reset emails the owner a notice;
- the sign-in step-up refuses to issue a new challenge once the
  account's failed-code count reaches its cap;
- the platform-wide "global" caps on the code-verify routes are
  gone: garbage traffic aimed at them cannot freeze every
  account's sign-up, resend, reset or upload;
- a voice sample must be at least 512 bytes, and a WAV must
  carry at least ~0.4 seconds of audio by its own headers — a
  bare container header no longer activates a clone;
- reading a rate-limit counter never creates a bucket, and
  buckets that prune to empty are dropped;
- security notices also cover a safe-word being set or removed,
  a clone's first activation, and a successful password sign-in;
- the password-confirm throttle reserves its slot atomically,
  so parallel guesses cannot slip past the cap before the first
  failure lands;
- two connection requests crossing in flight get the same 409
  the sequential path gives, never a 500;
- the shared-memory read bound follows the per-clone quota;
- clone deletion tolerates a file cleanup that fails;
- the vault export redacts capsule/check-in recipients who have
  left the circle, and the summary list redacts ended_by the
  same way the export does;
- due check-ins hide recipients who left the circle and clones
  that are no longer active;
- turning share_memory off retires the clone's conversation
  passes;
- check-ins have a per-clone stored-row quota like talks and
  memories do.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import threading
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

PW = "Str0ng!Pass-42"


def _wav_bytes(seconds=1.0, rate=8000):
    """A real PCM WAV: proper fmt/data chunks, `seconds` of
    silence at 16-bit mono. The header-only byte strings the
    older fixtures used are exactly what the minimum-plausibility
    check now refuses, so the fixture builds a genuine file."""
    frames = int(rate * seconds)
    pcm = b"\x00\x00" * frames
    fmt = (
        (1).to_bytes(2, "little") + (1).to_bytes(2, "little")
        + rate.to_bytes(4, "little") + (rate * 2).to_bytes(4, "little")
        + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    )
    return (
        b"RIFF" + (36 + len(pcm)).to_bytes(4, "little") + b"WAVE"
        + b"fmt " + (16).to_bytes(4, "little") + fmt
        + b"data" + len(pcm).to_bytes(4, "little") + pcm
    )


WAV = _wav_bytes()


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


def _mails_for(email, purpose):
    from app import mailer
    return [m for m in mailer.outbox if m["to"] == email and m["purpose"] == purpose]


def _notices_for(email):
    return _mails_for(email, "notice")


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


def _activate(client, token, clone, data=WAV, filename="sample.wav", media="audio/wav"):
    return client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        files={"file": (filename, io.BytesIO(data), media)},
        data={"phrase": clone["consent_phrase"], "recorded_in_browser": "true"},
        headers=_h(token),
    )


def _active_clone(client, token, name="My Clone"):
    clone = _clone(client, token, name)
    res = _activate(client, token, clone)
    assert res.status_code == 200, res.text
    return res.json()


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
    _connect(client, a_tok, "b@example.com", b_tok)
    return a_tok, a_id, b_tok, b_id, clone


def _wrong_code(real):
    return "000000" if real != "000000" else "111111"


# ----- 5. rate-limiter buckets are not created by reads -----

def test_ratelimit_read_of_unknown_key_creates_no_bucket():
    from app import ratelimit
    ratelimit.reset()
    for i in range(50):
        assert ratelimit.hits("probe", f"key-{i}", 60) == 0
    assert ratelimit._hits == {}


def test_ratelimit_bucket_pruned_once_empty():
    from app import ratelimit
    ratelimit.reset()
    ratelimit.note("probe", "k")
    assert ratelimit.hits("probe", "k", 60) == 1
    # A zero-length window puts every recorded hit at or before
    # the cutoff: the bucket prunes to empty and is dropped, so
    # expired counters cannot pile up in the dict forever.
    assert ratelimit.hits("probe", "k", 0) == 0
    assert ("probe", "k") not in ratelimit._hits
    # And the scope still works afterwards.
    assert ratelimit.allow("probe", "k", 2, 60) is True
    assert ratelimit.hits("probe", "k", 60) == 1


# ----- 1. password-reset guessing gate -----

def _request_reset(client, email="a@example.com"):
    return client.post("/api/auth/password-reset/request", json={"email": email})


def _verify_reset(client, code, email="a@example.com", new_password="An0ther!Pass-7"):
    return client.post("/api/auth/password-reset/verify", json={
        "email": email, "code": code, "new_password": new_password})


def test_reset_failures_are_db_counted_and_gate_issuance(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_RESET_FAIL_ACCOUNT_MAX", "3")
    monkeypatch.setenv("TWINVISIT_OTP_RESEND_COOLDOWN_SECONDS", "0")
    _register(client, "a@example.com")
    assert _request_reset(client).status_code == 200
    code = _code_for("a@example.com", "reset")
    # Issuance is on the record, in the database.
    issued = _db("SELECT kind FROM reset_events")
    assert [r["kind"] for r in issued] == ["issued"]
    # Three wrong codes: each is counted, in the database.
    for _ in range(3):
        assert _verify_reset(client, _wrong_code(code)).status_code == 400
    failed = _db("SELECT kind FROM reset_events WHERE kind = 'failed'")
    assert len(failed) == 3
    # The gate is the database, not process memory: clearing the
    # in-memory limiters changes nothing.
    from app import ratelimit
    ratelimit.reset()
    # At the cap, a fresh code is NOT issued — and the answer is
    # still the same generic one, so the gate reveals nothing.
    res = _request_reset(client)
    assert res.status_code == 200
    assert res.json()["detail"] == "If that email has an account, a code is on its way."
    assert len(_mails_for("a@example.com", "reset")) == 1  # no new code email
    # The code issued before the failures still completes: the
    # gate is on issuance, never on a correct code — the owner
    # cannot be locked out by someone else's guessing.
    assert _verify_reset(client, code).status_code == 200
    # Completion cleared the account's reset events.
    assert _db("SELECT * FROM reset_events") == []


def test_reset_completion_emails_a_notice(client):
    _register(client, "a@example.com")
    _request_reset(client)
    code = _code_for("a@example.com", "reset")
    assert _verify_reset(client, code).status_code == 200
    subjects = [n["subject"] for n in _notices_for("a@example.com")]
    assert "Your TwinVisit password was reset" in subjects


def test_account_deletion_clears_reset_events(client):
    tok, _uid = _register(client, "a@example.com")
    _request_reset(client)
    code = _code_for("a@example.com", "reset")
    assert _verify_reset(client, _wrong_code(code)).status_code == 400
    assert _db("SELECT * FROM reset_events") != []
    gone = client.request("DELETE", "/api/auth/me",
                          json={"password": PW}, headers=_h(tok))
    assert gone.status_code == 200, gone.text
    assert _db("SELECT * FROM reset_events") == []


# ----- 2. step-up issuance consults the failure count -----

def test_step_up_issuance_refused_once_failure_cap_reached(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_ACCOUNT_ALL_MAX", "3")
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_CHALLENGE_FAIL_MAX", "2")
    monkeypatch.setenv("TWINVISIT_OTP_RESEND_COOLDOWN_SECONDS", "0")
    _register(client, "a@example.com")
    # Three failed sign-ins arm the cross-source counter; the
    # correct password then steps up instead of signing in.
    for _ in range(3):
        res = client.post("/api/auth/login",
                          json={"email": "a@example.com", "password": "wrongwrong"})
        assert res.status_code == 401
    res = client.post("/api/auth/login", json={"email": "a@example.com", "password": PW})
    assert res.status_code == 200 and res.json()["status"] == "step_up_required"
    challenge = res.json()["challenge_id"]
    # Two wrong codes spend the account's failure budget (the
    # challenge itself survives: its own try cap is five).
    for _ in range(2):
        res = client.post("/api/auth/login/verify",
                          json={"challenge_id": challenge, "code": "000000"})
        assert res.status_code == 400
    # A fresh correct-password sign-in still trips the step-up —
    # but with the failure cap reached, no new challenge is
    # issued: the answer is the issuance refusal, not a new code.
    res = client.post("/api/auth/login", json={"email": "a@example.com", "password": PW})
    assert res.status_code == 429, res.text
    assert len(_mails_for("a@example.com", "login")) == 1  # only the first code
    # The live challenge's correct code still completes: the
    # refusal is on issuance, never on a correct code.
    code = _code_for("a@example.com", "login")
    done = client.post("/api/auth/login/verify",
                       json={"challenge_id": challenge, "code": code})
    assert done.status_code == 200 and "token" in done.json()


# ----- 3. no platform-wide caps on the code-verify routes -----
#
# Each test pins the removed scope's env knob to 1: if the
# global cap were still consulted, the SECOND independent flow
# would be refused. Per-IP and per-account limits stay in force
# (covered by the older suites); what is pinned here is that one
# person's traffic can no longer freeze everyone else's.

def test_register_global_cap_removed(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_REGISTER_GLOBAL_MAX", "1")
    _register(client, "a@example.com")
    _register(client, "b@example.com")


def test_register_verify_global_cap_removed(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_OTP_VERIFY_GLOBAL_MAX", "1")
    _register(client, "a@example.com")
    _register(client, "b@example.com")


def test_register_resend_global_cap_removed(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_OTP_RESEND_GLOBAL_MAX", "1")
    monkeypatch.setenv("TWINVISIT_OTP_RESEND_COOLDOWN_SECONDS", "0")
    handles = []
    for email in ("a@example.com", "b@example.com"):
        res = client.post("/api/auth/register", json={
            "email": email, "password": PW, "display_name": "x", "age_confirmed": True})
        assert res.status_code == 201, res.text
        handles.append(res.json()["pending_id"])
    for handle in handles:
        res = client.post("/api/auth/register/resend", json={"pending_id": handle})
        assert res.status_code == 200, res.text


def test_reset_request_global_cap_removed(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_RESET_GLOBAL_MAX", "1")
    _register(client, "a@example.com")
    _register(client, "b@example.com")
    assert _request_reset(client, "a@example.com").status_code == 200
    assert _request_reset(client, "b@example.com").status_code == 200
    # Both codes were really issued — the second request was not
    # silently swallowed by a platform-wide cap either.
    assert len(_mails_for("a@example.com", "reset")) == 1
    assert len(_mails_for("b@example.com", "reset")) == 1


def test_reset_verify_global_cap_removed(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_RESET_VERIFY_GLOBAL_MAX", "1")
    _register(client, "a@example.com")
    _register(client, "b@example.com")
    for email in ("a@example.com", "b@example.com"):
        _request_reset(client, email)
        out = _verify_reset(client, _code_for(email, "reset"), email=email)
        assert out.status_code == 200, out.text


def test_upload_global_cap_removed(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_UPLOAD_GLOBAL_MAX", "1")
    a_tok, _ = _register(client, "a@example.com")
    b_tok, _ = _register(client, "b@example.com")
    assert _activate(client, a_tok, _clone(client, a_tok)).status_code == 200
    assert _activate(client, b_tok, _clone(client, b_tok)).status_code == 200


# ----- 4. voice-sample minimum plausibility -----

def _upload_raw(client, tok, clone, data, name="sample.wav"):
    return client.post(f"/api/clones/{clone['id']}/voice-sample",
                       files={"file": (name, io.BytesIO(data), "application/octet-stream")},
                       data={"phrase": clone["consent_phrase"],
                             "recorded_in_browser": "true"},
                       headers=_h(tok))


def test_tiny_audio_uploads_are_rejected(client):
    tok, _uid = _register(client, "a@example.com")
    clone = _clone(client, tok)
    # A bare container signature and nothing else used to pass
    # the sniff and activate a clone with no voice at all.
    res = _upload_raw(client, tok, clone, b"OggS", name="sample.ogg")
    assert res.status_code == 422, res.text
    # Anything under the size floor is refused, whatever it
    # claims to be.
    res = _upload_raw(client, tok, clone, b"ID3" + b"\x00" * 100, name="sample.mp3")
    assert res.status_code == 422, res.text
    row = _db("SELECT status FROM clones WHERE id = ?", (clone["id"],))[0]
    assert row["status"] == "draft"


def test_wav_duration_floor(client):
    tok, _uid = _register(client, "a@example.com")
    clone = _clone(client, tok)
    # A tenth of a second of real WAV: parses, but far too short
    # to hold a spoken consent phrase.
    res = _upload_raw(client, tok, clone, _wav_bytes(seconds=0.1))
    assert res.status_code == 422, res.text
    # A padded header-only WAV: over the size floor, but its
    # data chunk holds almost nothing.
    import struct
    fmt = struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16)
    junk = b"JUNK" + struct.pack("<I", 600) + b"\x00" * 600
    data = b"\x00" * 100
    body = (b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + junk
            + b"data" + struct.pack("<I", len(data)) + data)
    stub = b"RIFF" + struct.pack("<I", len(body)) + body
    assert len(stub) > 512
    res = _upload_raw(client, tok, clone, stub)
    assert res.status_code == 422, res.text
    # Half a second clears the floor and activates the clone.
    res = _upload_raw(client, tok, clone, _wav_bytes(seconds=0.5))
    assert res.status_code == 200, res.text


# ----- 6. security notices for the remaining events -----

def test_safeword_set_and_remove_send_notices(client):
    tok, _uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    res = client.put(f"/api/clones/{clone['id']}/safe-word",
                     json={"safe_word": "purple mango", "current_password": PW},
                     headers=_h(tok))
    assert res.status_code == 200, res.text
    subjects = [n["subject"] for n in _notices_for("a@example.com")]
    assert any("Safe-word set" in s for s in subjects), subjects
    res = client.post(f"/api/clones/{clone['id']}/safe-word/remove",
                      json={"current_password": PW}, headers=_h(tok))
    assert res.status_code == 200, res.text
    subjects = [n["subject"] for n in _notices_for("a@example.com")]
    assert any("Safe-word removed" in s for s in subjects), subjects


def test_activation_notice_only_on_first_activation(client):
    tok, _uid = _register(client, "a@example.com")
    clone = _clone(client, tok)
    assert _activate(client, tok, clone).status_code == 200
    subjects = [n["subject"] for n in _notices_for("a@example.com")]
    assert sum("is now active" in s for s in subjects) == 1, subjects
    # Re-recording a sample is not a new activation: no second
    # notice, and the consent timestamp stands.
    assert _activate(client, tok, clone).status_code == 200
    subjects = [n["subject"] for n in _notices_for("a@example.com")]
    assert sum("is now active" in s for s in subjects) == 1, subjects


def test_successful_password_login_sends_signin_notice(client):
    _register(client, "a@example.com")
    res = client.post("/api/auth/login", json={"email": "a@example.com", "password": PW})
    assert res.status_code == 200 and "token" in res.json()
    notices = [n for n in _notices_for("a@example.com")
               if "New sign-in" in n["subject"]]
    assert len(notices) == 1, notices
    # The notice names the source the app saw the sign-in from.
    assert "testclient" in notices[0]["body"]


# ----- 7. password-confirm throttle: reserve, then verify -----

def test_check_password_reservation_semantics(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_PASSWORD_CONFIRM_MAX", "3")
    tok, _uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)

    def attempt(password):
        return client.put(f"/api/clones/{clone['id']}/safe-word",
                          json={"safe_word": "purple mango",
                                "current_password": password},
                          headers=_h(tok))

    def rows():
        return len(_db("SELECT * FROM password_confirm_attempts"))

    # (The safe-word route's refusal is a 401; the shared helper
    # is what is under test, not the route's chosen code.)
    assert attempt("wrongwrong").status_code == 401 and rows() == 1
    assert attempt("wrongwrong").status_code == 401 and rows() == 2
    # A success deletes its reservation: it never counts.
    assert attempt(PW).status_code == 200 and rows() == 2
    assert attempt("wrongwrong").status_code == 401 and rows() == 3
    # At the cap, even the correct password waits for the window.
    assert attempt(PW).status_code == 429 and rows() == 3


def test_check_password_burst_cannot_exceed_cap(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_PASSWORD_CONFIRM_MAX", "10")
    _tok, uid = _register(client, "a@example.com")
    import threading
    from fastapi import HTTPException
    from app import main
    outcomes = []

    def guess():
        try:
            main._check_password({"id": uid}, "wrongwrong",
                                 status_code=403, detail="nope")
            outcomes.append(200)
        except HTTPException as exc:
            outcomes.append(exc.status_code)

    threads = [threading.Thread(target=guess) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Exactly the cap's worth of guesses were verified (and
    # failed); the rest were refused at the gate. Count-then-
    # insert let a parallel burst verify far more than the cap.
    assert outcomes.count(403) == 10, outcomes
    assert outcomes.count(429) == 10, outcomes
    assert len(_db("SELECT * FROM password_confirm_attempts")) == 10


# ----- 8. two-way connection-request race -----

def test_request_connection_two_way_race_answers_409(client, monkeypatch):
    a_tok, _a = _register(client, "a@example.com")
    b_tok, _b = _register(client, "b@example.com")
    import threading
    from fastapi.testclient import TestClient
    from app import main
    real = main._connection_between
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    calls = {"n": 0}

    def wrapper(conn, x, y):
        row = real(conn, x, y)
        if row is None:
            with lock:
                calls["n"] += 1
                n = calls["n"]
            if n <= 2:
                # Hold both crossing requests at the "no
                # connection yet" check until both have seen it,
                # so both take the insert path together.
                barrier.wait(timeout=15)
        return row

    monkeypatch.setattr(main, "_connection_between", wrapper)
    results = []

    def ask(tok, email):
        with TestClient(main.app, raise_server_exceptions=False) as c:
            res = c.post("/api/connections", json={"email": email}, headers=_h(tok))
            results.append(res.status_code)

    t1 = threading.Thread(target=ask, args=(a_tok, "b@example.com"))
    t2 = threading.Thread(target=ask, args=(b_tok, "a@example.com"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    # One request lands; the other gets the same 409 the
    # sequential path gives — never a 500 from the canonical-pair
    # unique index.
    assert sorted(results) == [201, 409], results
    rows = _db("SELECT * FROM connections")
    assert len(rows) == 1 and rows[0]["status"] == "pending"


# ----- 9. shared memories: the read bound is the quota -----

def test_shared_memories_reach_the_full_quota(client):
    a_tok, a_id, b_tok, _b, clone = _pair(client)
    res = client.patch(f"/api/clones/{clone['id']}",
                       json={"share_memory": True}, headers=_h(a_tok))
    assert res.status_code == 200, res.text
    # 550 stored Q&A memories — under the 1,000 per-clone quota,
    # over the old 500 read bound.
    conn_rows = [(clone["id"], a_id, "qa", f"Q{i}", f"A{i}") for i in range(550)]
    from app import db
    conn = db.connect()
    try:
        conn.executemany(
            "INSERT INTO memories (clone_id, user_id, kind, question, answer) "
            "VALUES (?, ?, ?, ?, ?)", conn_rows)
        conn.commit()
    finally:
        conn.close()
    res = client.get(f"/api/clones/{clone['id']}/shared-memories", headers=_h(b_tok))
    assert res.status_code == 200, res.text
    assert len(res.json()["memories"]) == 550


# ----- 10. delete_clone tolerates an unremovable folder -----

def test_delete_clone_survives_rmtree_failure(client, monkeypatch):
    tok, _uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    from app import main

    def boom(path, ignore_errors=False):
        # Emulates a removal that fails: shutil raises for it
        # unless the caller passed ignore_errors, in which case
        # the failure is swallowed by the library itself.
        if not ignore_errors:
            raise OSError("folder already gone")

    monkeypatch.setattr(main.shutil, "rmtree", boom)
    res = client.request("DELETE", f"/api/clones/{clone['id']}",
                         json={"password": PW}, headers=_h(tok))
    # The database deletion is the record; a folder that cannot
    # be removed (already gone, locked) must not fail it — the
    # same tolerance account deletion already had.
    assert res.status_code == 200, res.text
    assert _db("SELECT * FROM clones WHERE id = ?", (clone["id"],)) == []


# ----- 11 + 13. redaction parity for former connections -----

def _drop_connection(client, tok):
    circle = client.get("/api/connections", headers=_h(tok)).json()["circle"]
    assert len(circle) == 1
    res = client.delete(f"/api/connections/{circle[0]['id']}", headers=_h(tok))
    assert res.status_code == 200, res.text


def test_vault_export_redacts_former_recipient_ids(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    made = client.post(f"/api/clones/{clone['id']}/capsules", json={
        "text": "For you, later.", "deliver_at": "2999-01-01T09:00",
        "tz_offset_minutes": 0, "recipient_id": b_id}, headers=_h(a_tok))
    assert made.status_code == 201, made.text
    made = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": b_id, "weekday": 0,
        "local_time": "09:00", "template_text": "Thinking of you"},
        headers=_h(a_tok))
    assert made.status_code == 201, made.text

    def _export():
        res = client.post("/api/vault/export", json={"password": PW}, headers=_h(a_tok))
        assert res.status_code == 200, res.text
        return res.json()

    # Still in the circle: the export names the recipient.
    payload = _export()
    assert payload["capsules"][0]["recipient_id"] == b_id
    assert payload["checkins"][0]["recipient_id"] == b_id
    # Out of the circle: capsules and check-ins get the same
    # redaction the summaries already had — the exported copies
    # stop identifying the person who left.
    _drop_connection(client, a_tok)
    payload = _export()
    assert payload["capsules"][0]["recipient_id"] is None
    assert payload["checkins"][0]["recipient_id"] is None
    # The stored rows keep the owner's full record.
    assert _db("SELECT recipient_id FROM capsules")[0]["recipient_id"] == b_id
    assert _db("SELECT recipient_id FROM checkins")[0]["recipient_id"] == b_id


def test_room_summary_list_redacts_former_guest_ended_by(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    _db("INSERT INTO rooms (owner_id, guest_id, clone_id, status) VALUES (?, ?, ?, 'ended')",
        (a_id, b_id, clone["id"]))
    room_id = _db("SELECT id FROM rooms")[0]["id"]
    _db("INSERT INTO room_summaries (room_id, owner_id, guest_id, clone_id, ended_by) "
        "VALUES (?, ?, ?, ?, ?)", (room_id, a_id, b_id, clone["id"], b_id))
    out = client.get("/api/room-summaries", headers=_h(a_tok))
    assert out.status_code == 200, out.text
    item = out.json()["summaries"][0]
    assert item["guest_id"] == b_id and item["ended_by"] == b_id
    _drop_connection(client, a_tok)
    item = client.get("/api/room-summaries", headers=_h(a_tok)).json()["summaries"][0]
    # The former guest is redacted from every field that carried
    # them — including ended_by, which the export already nulled
    # but this list did not.
    assert item["guest_id"] is None and item["ended_by"] is None


# ----- 12. due check-ins: live circle and live clone only -----

def test_due_checkins_skip_former_recipients_and_inactive_clones(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    weekday = datetime.now(timezone.utc).weekday()
    res = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": b_id, "weekday": weekday,
        "local_time": "00:00", "tz_offset_minutes": 0,
        "template_text": "Morning!"}, headers=_h(a_tok))
    assert res.status_code == 201, res.text

    def due():
        return client.get("/api/checkins/due", headers=_h(a_tok)).json()["checkins"]

    assert len(due()) == 1
    # The clone is no longer active: the plan cannot be delivered
    # as that twin, so it leaves the due list.
    _db("UPDATE clones SET status = 'draft' WHERE id = ?", (clone["id"],))
    assert due() == []
    _db("UPDATE clones SET status = 'active' WHERE id = ?", (clone["id"],))
    assert len(due()) == 1
    # The recipient has left the circle: a standing plan to check
    # in on them is no longer the owner's to act on from here.
    _drop_connection(client, a_tok)
    assert due() == []


# ----- 14. turning sharing off retires the clone's passes -----

def test_share_off_deletes_conversation_passes(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    res = client.patch(f"/api/clones/{clone['id']}",
                       json={"share_memory": True}, headers=_h(a_tok))
    assert res.status_code == 200, res.text
    res = client.put(f"/api/clones/{clone['id']}/safe-word",
                     json={"safe_word": "purple mango", "current_password": PW},
                     headers=_h(a_tok))
    assert res.status_code == 200, res.text
    out = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                      json={"safe_word": "purple mango"}, headers=_h(b_tok))
    assert out.status_code == 200, out.text

    def passes():
        return len(_db("SELECT * FROM conversation_passes WHERE clone_id = ?",
                       (clone["id"],)))

    assert passes() == 1
    # A patch that does not turn sharing off leaves passes alone.
    res = client.patch(f"/api/clones/{clone['id']}",
                       json={"share_memory": True}, headers=_h(a_tok))
    assert res.status_code == 200 and passes() == 1
    # Turning sharing off retires every pass for the clone in the
    # same breath: a pass is a key to the shared memory, and the
    # memory just stopped being shared.
    res = client.patch(f"/api/clones/{clone['id']}",
                       json={"share_memory": False}, headers=_h(a_tok))
    assert res.status_code == 200, res.text
    assert passes() == 0


# ----- 15. check-ins have a stored-row quota per clone -----

def test_checkin_quota_per_clone(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_MAX_CHECKINS_PER_CLONE", "2")
    a_tok, a_id, b_tok, b_id, clone = _pair(client)

    def create():
        return client.post("/api/checkins", json={
            "clone_id": clone["id"], "recipient_id": b_id, "weekday": 0,
            "local_time": "09:00", "template_text": "Thinking of you"},
            headers=_h(a_tok))

    assert create().status_code == 201
    assert create().status_code == 201
    # The rate limit (60/hour) is not what stops the third plan —
    # the stored-row quota is, with a clear 409.
    res = create()
    assert res.status_code == 409, res.text
    assert "Check-in limit reached" in res.json()["detail"]
    assert len(_db("SELECT * FROM checkins WHERE clone_id = ?", (clone["id"],))) == 2
    # Deleting a plan frees its slot again.
    first = _db("SELECT id FROM checkins ORDER BY id LIMIT 1")[0]["id"]
    assert client.delete(f"/api/checkins/{first}", headers=_h(a_tok)).status_code == 200
    assert create().status_code == 201
