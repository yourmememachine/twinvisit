"""Phase-7 fix round: what this file pins.

- the cross-source sign-in failure count that arms the emailed
  step-up lives in the database (login_failure_events), not in
  process memory: failures recorded by hand in the table arm the
  step-up with the in-memory limiters wiped, and a completed
  step-up or password reset clears the table again;
- the rate limiter sweeps its own buckets on the write path: a
  bucket whose newest hit is older than the widest window its
  scope has ever used is dropped, a live bucket is untouched,
  and the limits themselves do not move;
- when the password-reset issuance gate trips, the owner is
  emailed about the pause — exactly once per episode, however
  many further requests are refused — while the caller still
  gets only the generic answer and the already-issued code
  still completes;
- a code's tries are spent BEFORE the code is checked
  (reserve-then-verify) on all three verify routes: a 12-way
  parallel burst of wrong codes against a 5-try code records
  exactly 5 failures and retires the code, where the old
  check-then-count shape measured 12 guesses getting through;
- the room read routes check membership and read their data on
  one connection inside one transaction: a removed guest is
  refused, the check and the read provably share a snapshot,
  and neither route still goes through the split helpers;
- ending a room is one transaction — conditional transition,
  ending event, summary — and a second end, sequential or
  racing, returns the same summary without a second ending
  event or an overwritten ended_by;
- folder removal after a clone or account deletion is owed
  work, recorded in the deletion transaction itself: a failed
  removal keeps its queue row (and the files) for the next
  sweep instead of vanishing silently, a successful sweep
  clears it, and the sweep never touches a path outside the
  uploads tree;
- check-ins carry an account-level stored cap behind the
  per-clone one, and the due list filters circle membership
  and clone status in SQL, bounded by that cap — the Python
  pass keeps only the per-row timezone weekday/clock work;
- a vault-export capsule or check-in whose recipient was
  redacted is marked recipient_redacted on the exported copy,
  so it can be told apart from a genuine whole-circle entry;
  stored rows are untouched;
- the sign-in notice is sent as a background task: against a
  real server, the sign-in response completes while the notice
  is still blocked in a hanging mailer.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import threading
import time

import pytest
from fastapi.testclient import TestClient

PW = "Str0ng!Pass-42"


def _wav_bytes(seconds=1.0, rate=8000):
    """A real PCM WAV: proper fmt/data chunks, `seconds` of
    silence at 16-bit mono (the minimum-plausibility check
    refuses header-only files, so the fixture builds a genuine
    one)."""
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


def _login(client, email="a@example.com", password=PW):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def _seed_login_failures(email, count):
    now = time.time()
    for i in range(count):
        _db("INSERT INTO login_failure_events (email, created_at) VALUES (?, ?)",
            (email, now - i))


# ----- 1. the cross-source sign-in failure count lives in the DB -----

def test_failed_logins_are_counted_in_the_database(client):
    _register(client, "a@example.com")
    for _ in range(3):
        assert _login(client, password="wrongwrong").status_code == 401
    rows = _db("SELECT * FROM login_failure_events WHERE email = ?",
               ("a@example.com",))
    assert len(rows) == 3
    # Below the threshold, a correct password still signs straight
    # in — and a plain successful sign-in does not clear the
    # record (only a mailbox proof does: step-up or reset).
    assert "token" in _login(client).json()
    assert len(_db("SELECT * FROM login_failure_events")) == 3


def test_step_up_arms_from_the_database_count_alone(client):
    from app import ratelimit
    _register(client, "a@example.com")
    # Twenty-five failures recorded directly in the table — the
    # shape a server restart used to erase. The in-memory
    # limiters are wiped too, so nothing but the database can
    # arm the step-up.
    _seed_login_failures("a@example.com", 25)
    ratelimit.reset()
    res = _login(client)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "step_up_required"
    assert "token" not in res.json()


def test_step_up_completion_clears_the_database_count(client):
    _register(client, "a@example.com")
    _seed_login_failures("a@example.com", 25)
    res = _login(client)
    challenge = res.json()["challenge_id"]
    done = client.post("/api/auth/login/verify", json={
        "challenge_id": challenge, "code": _code_for("a@example.com", "login")})
    assert done.status_code == 200 and "token" in done.json(), done.text
    # The mailbox proof ended the episode, in the table as well.
    assert _db("SELECT * FROM login_failure_events") == []
    assert "token" in _login(client).json()


def test_reset_completion_clears_the_database_count(client):
    _register(client, "a@example.com")
    _seed_login_failures("a@example.com", 25)
    res = client.post("/api/auth/password-reset/request",
                      json={"email": "a@example.com"})
    assert res.status_code == 200, res.text
    done = client.post("/api/auth/password-reset/verify", json={
        "email": "a@example.com", "code": _code_for("a@example.com", "reset"),
        "new_password": "An0ther!Pass-7"})
    assert done.status_code == 200, done.text
    assert _db("SELECT * FROM login_failure_events") == []
    # And the account signs in with the new password directly:
    # no step-up hangs over it from the cleared episode.
    assert "token" in _login(client, password="An0ther!Pass-7").json()


def test_account_deletion_clears_login_failure_events(client):
    tok, _uid = _register(client, "a@example.com")
    assert _login(client, password="wrongwrong").status_code == 401
    assert len(_db("SELECT * FROM login_failure_events")) == 1
    gone = client.request("DELETE", "/api/auth/me",
                          json={"password": PW}, headers=_h(tok))
    assert gone.status_code == 200, gone.text
    assert _db("SELECT * FROM login_failure_events") == []


# ----- 7. the limiter sweeps fully-expired buckets on writes -----

def test_limiter_sweep_evicts_only_fully_expired_buckets():
    from collections import deque

    from app import ratelimit
    ratelimit.reset()
    now = time.monotonic()
    # Register both scopes' windows through the normal write path.
    assert ratelimit.allow("stale", "k", 5, 60) is True
    assert ratelimit.allow("fresh", "k", 5, 60) is True
    # Age one bucket far beyond its window, leave the other live,
    # and park a third whose scope has no known window at all
    # (fed only by note()): the sweep may only drop the first.
    ratelimit._hits[("stale", "k")] = deque([now - 3600])
    ratelimit._hits[("fresh", "k")] = deque([now])
    ratelimit.note("nowin", "k")
    ratelimit._hits[("nowin", "k")] = deque([now - 3600])
    # Enough writes to trigger the amortised sweep.
    for _ in range(2 * ratelimit._SWEEP_EVERY):
        ratelimit.note("fresh", "writer")
    assert ("stale", "k") not in ratelimit._hits
    assert ("fresh", "k") in ratelimit._hits
    assert ("nowin", "k") in ratelimit._hits
    ratelimit.reset()


def test_limiter_limits_do_not_move_across_a_sweep():
    from app import ratelimit
    ratelimit.reset()
    for _ in range(3):
        assert ratelimit.allow("cap", "k", 3, 3600) is True
    assert ratelimit.allow("cap", "k", 3, 3600) is False
    # Writes elsewhere trigger sweeps; the live bucket and its
    # count are exactly as they were.
    for _ in range(2 * ratelimit._SWEEP_EVERY):
        ratelimit.note("other", "k")
    assert ratelimit.hits("cap", "k", 3600) == 3
    assert ratelimit.allow("cap", "k", 3, 3600) is False
    ratelimit.reset()


# ----- 6. a tripped reset gate tells the owner, once -----

def _request_reset(client, email="a@example.com"):
    return client.post("/api/auth/password-reset/request", json={"email": email})


def _verify_reset(client, code, email="a@example.com", new_password="An0ther!Pass-7"):
    return client.post("/api/auth/password-reset/verify", json={
        "email": email, "code": code, "new_password": new_password})


def _wrong_code(real):
    return "000000" if real != "000000" else "111111"


def _paused_notices(email="a@example.com"):
    return [n for n in _notices_for(email) if "paused" in n["subject"]]


def test_reset_gate_trip_notifies_the_owner_exactly_once(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_RESET_FAIL_ACCOUNT_MAX", "3")
    monkeypatch.setenv("TWINVISIT_OTP_RESEND_COOLDOWN_SECONDS", "0")
    _register(client, "a@example.com")
    assert _request_reset(client).status_code == 200
    code = _code_for("a@example.com", "reset")
    # Spend the account's failure budget with wrong codes.
    for _ in range(3):
        assert _verify_reset(client, _wrong_code(code)).status_code == 400
    # The gate has tripped: the answer is the same generic line,
    # no new code is issued — and the owner is told about the
    # pause, which is the part that used to happen in silence.
    res = _request_reset(client)
    assert res.status_code == 200
    assert res.json()["detail"] == "If that email has an account, a code is on its way."
    assert len(_mails_for("a@example.com", "reset")) == 1  # no new code email
    assert len(_paused_notices()) == 1
    # Further refused requests in the same episode do not tell
    # the owner again: the notice cannot be farmed for mail.
    res = _request_reset(client)
    assert res.status_code == 200
    assert len(_mails_for("a@example.com", "reset")) == 1
    assert len(_paused_notices()) == 1
    # The code issued before the failures still completes — the
    # gate (and its notice) are about issuance, never about the
    # owner's live code.
    assert _verify_reset(client, code).status_code == 200


# ----- 11. code tries are reserved before the check -----

def _burst(fn, n=12):
    """Run fn(TestClient) from n threads released together."""
    from app.main import app
    barrier = threading.Barrier(n)
    results = []

    def worker():
        c = TestClient(app, raise_server_exceptions=False)
        barrier.wait()
        results.append(fn(c))

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_reset_code_burst_gets_exactly_five_tries(client):
    _register(client, "a@example.com")
    assert _request_reset(client).status_code == 200
    code = _code_for("a@example.com", "reset")
    results = _burst(lambda c: c.post("/api/auth/password-reset/verify", json={
        "email": "a@example.com", "code": _wrong_code(code),
        "new_password": "An0ther!Pass-7"}))
    assert all(r.status_code == 400 for r in results)
    # Twelve parallel guesses, five recorded failures: the cap is
    # the cap even when the tries race, and the spent code is
    # retired — its correct value is no use to anyone now.
    failed = _db("SELECT * FROM reset_events WHERE kind = 'failed'")
    assert len(failed) == 5
    assert _db("SELECT * FROM password_resets") == []
    assert _verify_reset(client, code).status_code == 400


def test_signup_code_burst_gets_exactly_five_tries(client):
    res = client.post("/api/auth/register", json={
        "email": "burst@example.com", "password": PW,
        "display_name": "Burst", "age_confirmed": True})
    assert res.status_code == 201, res.text
    pending_id = res.json()["pending_id"]
    code = _code_for("burst@example.com")
    results = _burst(lambda c: c.post("/api/auth/register/verify", json={
        "pending_id": pending_id, "code": _wrong_code(code)}))
    assert all(r.status_code == 400 for r in results)
    # The pending registration was retired by the fifth try.
    assert _db("SELECT * FROM pending_registrations") == []
    done = client.post("/api/auth/register/verify", json={
        "pending_id": pending_id, "code": code})
    assert done.status_code == 400


def test_step_up_code_burst_gets_exactly_five_tries(client):
    _register(client, "a@example.com")
    _seed_login_failures("a@example.com", 25)
    res = _login(client)
    challenge = res.json()["challenge_id"]
    code = _code_for("a@example.com", "login")
    results = _burst(lambda c: c.post("/api/auth/login/verify", json={
        "challenge_id": challenge, "code": _wrong_code(code)}))
    assert all(r.status_code == 400 for r in results)
    failed = _db("SELECT * FROM login_challenge_events WHERE kind = 'failed'")
    assert len(failed) == 5
    assert _db("SELECT * FROM login_challenges") == []
    done = client.post("/api/auth/login/verify", json={
        "challenge_id": challenge, "code": code})
    assert done.status_code == 400


# ----- 2. room reads: check and data on one connection -----

def _room_with_guest(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    r1 = client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                     json={"other_id": b_id}, headers=_h(a_tok))
    assert r1.status_code == 200, r1.text
    r2 = client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                     json={"other_id": a_id}, headers=_h(b_tok))
    assert r2.status_code == 200, r2.text
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    assert res.status_code == 201, res.text
    room = res.json()
    joined = client.post(f"/api/rooms/{room['id']}/join", json={}, headers=_h(b_tok))
    assert joined.status_code == 200, joined.text
    return a_tok, a_id, b_tok, b_id, room


def test_room_reads_refuse_a_removed_guest(client):
    a_tok, a_id, b_tok, b_id, room = _room_with_guest(client)
    assert client.get(f"/api/rooms/{room['id']}", headers=_h(b_tok)).status_code == 200
    assert client.get(f"/api/rooms/{room['id']}/events",
                      headers=_h(b_tok)).status_code == 200
    cid = _db("SELECT id FROM connections")[0]["id"]
    gone = client.request("DELETE", f"/api/connections/{cid}", headers=_h(a_tok))
    assert gone.status_code == 200, gone.text
    assert client.get(f"/api/rooms/{room['id']}",
                      headers=_h(b_tok)).status_code == 404
    assert client.get(f"/api/rooms/{room['id']}/events",
                      headers=_h(b_tok)).status_code == 404


def test_room_check_and_read_share_one_snapshot(client):
    from fastapi import HTTPException

    from app import db
    from app.main import _room_participant, _room_participant_on
    a_tok, a_id, b_tok, b_id, room = _room_with_guest(client)
    user_b = {"id": b_id}
    conn = db.connect()
    try:
        conn.execute("BEGIN")
        assert _room_participant_on(conn, room["id"], user_b)["id"] == room["id"]
        # The owner removes B from the circle on another
        # connection, mid-transaction.
        other = db.connect()
        try:
            other.execute(
                "DELETE FROM connections WHERE (requester_id = ? AND addressee_id = ?) "
                "OR (requester_id = ? AND addressee_id = ?)", (a_id, b_id, b_id, a_id))
            other.commit()
        finally:
            other.close()
        # Inside the open transaction the check still reads the
        # snapshot it started from — which is the point: the
        # check and the data a response is built from can never
        # disagree with each other.
        assert _room_participant_on(conn, room["id"], user_b)["id"] == room["id"]
    finally:
        conn.close()
    # A fresh check sees the removal and refuses.
    with pytest.raises(HTTPException) as exc:
        _room_participant(room["id"], user_b)
    assert exc.value.status_code == 404


def test_room_reads_do_not_use_the_split_check(client, monkeypatch):
    import app.main as main
    a_tok, a_id, b_tok, b_id, room = _room_with_guest(client)

    def _boom(*args, **kwargs):
        raise AssertionError("room read used the split check-then-read path")

    monkeypatch.setattr(main, "_room_participant", _boom)
    monkeypatch.setattr(main, "are_connected", _boom)
    assert client.get(f"/api/rooms/{room['id']}", headers=_h(b_tok)).status_code == 200
    assert client.get(f"/api/rooms/{room['id']}/events",
                      headers=_h(b_tok)).status_code == 200


# ----- 3. ending a room is one transaction -----

def _ending_events(room_id):
    return _db("SELECT * FROM room_events WHERE room_id = ? AND kind = 'system' "
               "AND text = 'The room ended.'", (room_id,))


def test_second_end_returns_the_same_summary(client):
    a_tok, a_id, b_tok, b_id, room = _room_with_guest(client)
    first = client.post(f"/api/rooms/{room['id']}/end", headers=_h(a_tok))
    assert first.status_code == 200, first.text
    second = client.post(f"/api/rooms/{room['id']}/end", headers=_h(b_tok))
    assert second.status_code == 200, second.text
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["ended_by"] == first.json()["ended_by"] == a_id
    assert len(_ending_events(room["id"])) == 1


def test_concurrent_ends_produce_one_summary_and_one_event(client):
    a_tok, a_id, b_tok, b_id, room = _room_with_guest(client)
    callers = [(a_tok,), (b_tok,)]
    results = _burst(lambda c: c.post(
        f"/api/rooms/{room['id']}/end",
        headers=_h(callers.pop(0)[0] if callers else a_tok)), n=2)
    assert all(r.status_code == 200 for r in results), [r.text for r in results]
    summaries = {r.json()["id"] for r in results}
    assert len(summaries) == 1
    assert len(_db("SELECT * FROM room_summaries WHERE room_id = ?",
                   (room["id"],))) == 1
    assert len(_ending_events(room["id"])) == 1
    room_row = _db("SELECT * FROM rooms WHERE id = ?", (room["id"],))[0]
    summary_row = _db("SELECT * FROM room_summaries WHERE room_id = ?",
                      (room["id"],))[0]
    assert room_row["ended_by"] == summary_row["ended_by"] in (a_id, b_id)


# ----- 4. file cleanup after deletion is durable and retried -----

def _clone_folder(user_id, clone_id):
    from app import db
    return db.uploads_dir(user_id, clone_id)


def test_clone_deletion_removes_files_and_clears_the_queue(client):
    tok, uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    folder = _clone_folder(uid, clone["id"])
    assert folder.exists()
    gone = client.request("DELETE", f"/api/clones/{clone['id']}",
                          json={"password": PW}, headers=_h(tok))
    assert gone.status_code == 200, gone.text
    assert not folder.exists()
    assert _db("SELECT * FROM pending_file_cleanups") == []


def test_failed_clone_cleanup_is_queued_and_retried(client, monkeypatch):
    import shutil

    import app.main as main
    tok, uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    folder = _clone_folder(uid, clone["id"])
    assert folder.exists()

    def _boom(*args, **kwargs):
        raise OSError("simulated filesystem failure")

    real_rmtree = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", _boom)
    gone = client.request("DELETE", f"/api/clones/{clone['id']}",
                          json={"password": PW}, headers=_h(tok))
    # The deletion itself still succeeds from the caller's view —
    # but the failure is no longer silent: the folder is still
    # there and the queue says exactly what is owed.
    assert gone.status_code == 200, gone.text
    assert folder.exists()
    queued = _db("SELECT * FROM pending_file_cleanups")
    assert len(queued) == 1 and queued[0]["path"] == str(folder)
    # The next sweep (startup, or the next deletion) retries and
    # finishes it.
    monkeypatch.setattr(shutil, "rmtree", real_rmtree)
    main._attempt_file_cleanups()
    assert not folder.exists()
    assert _db("SELECT * FROM pending_file_cleanups") == []


def test_failed_account_cleanup_is_queued_and_retried(client, monkeypatch):
    import shutil

    import app.main as main
    from app import db
    tok, uid = _register(client, "a@example.com")
    _active_clone(client, tok)
    folder = db.data_dir() / "uploads" / f"user_{uid}"
    assert folder.exists()

    def _boom(*args, **kwargs):
        raise OSError("simulated filesystem failure")

    real_rmtree = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", _boom)
    gone = client.request("DELETE", "/api/auth/me",
                          json={"password": PW}, headers=_h(tok))
    assert gone.status_code == 200, gone.text
    assert folder.exists()
    assert len(_db("SELECT * FROM pending_file_cleanups")) == 1
    monkeypatch.setattr(shutil, "rmtree", real_rmtree)
    main._attempt_file_cleanups()
    assert not folder.exists()
    assert _db("SELECT * FROM pending_file_cleanups") == []


def test_cleanup_sweep_never_touches_paths_outside_uploads(client, tmp_path):
    import app.main as main
    outside = tmp_path / "not-uploads"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    _db("INSERT INTO pending_file_cleanups (path, created_at) VALUES (?, ?)",
        (str(outside), time.time()))
    main._attempt_file_cleanups()
    assert (outside / "keep.txt").exists()
    # And the planted row is not cleared as if it were done.
    assert len(_db("SELECT * FROM pending_file_cleanups")) == 1


# ----- 5. check-ins: account cap + bounded, SQL-filtered due list -----

def _make_checkin(client, tok, clone_id, recipient_id, weekday=0, local_time="09:00"):
    return client.post("/api/checkins", json={
        "clone_id": clone_id, "recipient_id": recipient_id, "weekday": weekday,
        "local_time": local_time, "template_text": "Thinking of you"},
        headers=_h(tok))


def test_checkin_account_cap_binds_across_clones(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_MAX_CHECKINS_PER_ACCOUNT", "3")
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    clone2 = _active_clone(client, a_tok, "Second Clone")
    assert _make_checkin(client, a_tok, clone["id"], b_id).status_code == 201
    assert _make_checkin(client, a_tok, clone["id"], b_id).status_code == 201
    assert _make_checkin(client, a_tok, clone2["id"], b_id).status_code == 201
    # Neither clone is anywhere near its own per-clone cap (200),
    # but the account total is spent.
    res = _make_checkin(client, a_tok, clone2["id"], b_id)
    assert res.status_code == 409, res.text
    assert "per account" in res.json()["detail"]


def test_due_checkins_sql_stage_bounds_what_it_loads(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_MAX_CHECKINS_PER_ACCOUNT", "2")
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    # Three due plans written straight into the table (past the
    # creation caps, the way a long-lived account's rows would
    # sit): all for today (UTC weekday, offset 0), all reached.
    from datetime import datetime, timezone
    weekday = datetime.now(timezone.utc).weekday()
    for i in range(3):
        _db("INSERT INTO checkins (owner_id, clone_id, recipient_id, weekday, "
            "local_time, tz_offset_minutes, tz_name, template_text, language) "
            "VALUES (?, ?, ?, ?, '00:00', 0, NULL, ?, 'en')",
            (a_id, clone["id"], b_id, weekday, f"Plan {i}"))
    res = client.get("/api/checkins/due?limit=500", headers=_h(a_tok))
    assert res.status_code == 200, res.text
    # The SQL stage returned at most the account bound, so the
    # page is capped no matter how large limit= is.
    assert len(res.json()["checkins"]) == 2


# ----- 9. vault export marks redacted recipients -----

def test_vault_export_marks_redacted_recipients(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    targeted = client.post(f"/api/clones/{clone['id']}/capsules", json={
        "text": "For you, later.", "deliver_at": "2999-01-01T09:00",
        "tz_offset_minutes": 0, "recipient_id": b_id}, headers=_h(a_tok))
    assert targeted.status_code == 201, targeted.text
    circle = client.post(f"/api/clones/{clone['id']}/capsules", json={
        "text": "For everyone.", "deliver_at": "2999-01-01T09:00",
        "tz_offset_minutes": 0}, headers=_h(a_tok))
    assert circle.status_code == 201, circle.text
    assert _make_checkin(client, a_tok, clone["id"], b_id).status_code == 201

    def _export():
        res = client.post("/api/vault/export", json={"password": PW},
                          headers=_h(a_tok))
        assert res.status_code == 200, res.text
        return res.json()

    def _by_text(payload, text):
        return [c for c in payload["capsules"] if c["text"] == text][0]

    # In the circle: the recipient is named and nothing is
    # marked; the whole-circle entry has neither id nor marker.
    payload = _export()
    assert _by_text(payload, "For you, later.")["recipient_id"] == b_id
    assert "recipient_redacted" not in _by_text(payload, "For you, later.")
    assert _by_text(payload, "For everyone.")["recipient_id"] is None
    assert "recipient_redacted" not in _by_text(payload, "For everyone.")
    assert "recipient_redacted" not in payload["checkins"][0]

    # Out of the circle: the redacted copies are marked as
    # redacted — distinguishable from the genuine whole-circle
    # entry, which still carries no marker.
    cid = _db("SELECT id FROM connections")[0]["id"]
    gone = client.request("DELETE", f"/api/connections/{cid}", headers=_h(a_tok))
    assert gone.status_code == 200, gone.text
    payload = _export()
    redacted = _by_text(payload, "For you, later.")
    assert redacted["recipient_id"] is None
    assert redacted["recipient_redacted"] is True
    assert "recipient_redacted" not in _by_text(payload, "For everyone.")
    checkin = payload["checkins"][0]
    assert checkin["recipient_id"] is None
    assert checkin["recipient_redacted"] is True
    # The stored rows keep the owner's full record, unmarked.
    stored = _db("SELECT recipient_id FROM capsules WHERE text = 'For you, later.'")
    assert stored[0]["recipient_id"] == b_id


# ----- 10. the sign-in notice is off the request path -----

def test_login_response_does_not_wait_for_the_notice(client, monkeypatch):
    # A real server, not the test client (which waits for
    # background tasks before returning): the mailer is made to
    # hang on an event that is only released after the response
    # has been read, so a sign-in that still sent its notice
    # synchronously could not answer at all.
    import json as jsonlib
    import urllib.request

    import uvicorn

    import app.main as main
    _register(client, "a@example.com")
    release = threading.Event()

    def _hang(*args, **kwargs):
        release.wait(timeout=30)

    monkeypatch.setattr(main.mailer, "send_notice", _hang)
    server = uvicorn.Server(uvicorn.Config(
        main.app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/auth/login",
            data=jsonlib.dumps(
                {"email": "a@example.com", "password": PW}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        started = time.time()
        with opener.open(req, timeout=10) as resp:
            body = jsonlib.loads(resp.read())
        assert "token" in body
        # Answered while the notice was still hanging.
        assert time.time() - started < 10
        assert not release.is_set()
    finally:
        release.set()
        server.should_exit = True
        thread.join(timeout=15)
