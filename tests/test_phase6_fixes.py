"""Phase-6 fix round: what this file pins.

- safe-word verification reserves its failure slot before the
  word is checked, so a parallel burst of wrong guesses cannot
  push the counted failures past the cap — and the owner is
  told exactly once when the cap trips;
- registration validates the address before charging its
  per-email rate-limit bucket, so malformed input spends no
  allowance and leaves no limiter state;
- replacing a pending registration is a single atomic upsert:
  concurrent sign-ups for one address all answer cleanly,
  exactly one pending row remains, and the surviving
  registration is the one that verifies;
- capsule edits run their delivered / due checks on the
  connection that writes the update;
- check-in creation re-verifies the circle on the connection
  that writes the plan, and a recipient outside the circle is
  still refused;
- session revocation requires the full 12-character reference
  the session list shows: an 8-character prefix of a live
  session's hash no longer revokes it.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import threading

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


def _capsule(client, token, clone_id, recipient_id, **overrides):
    body = {"recipient_id": recipient_id, "text": "For later.",
            "deliver_at": "2030-06-15T09:00", "tz_offset_minutes": 0}
    body.update(overrides)
    res = client.post(f"/api/clones/{clone_id}/capsules", json=body, headers=_h(token))
    assert res.status_code == 201, res.text
    return res.json()


def _set_safe_word(client, a_tok, clone_id, word="purple mango"):
    res = client.put(f"/api/clones/{clone_id}/safe-word",
                     json={"safe_word": word, "current_password": PW},
                     headers=_h(a_tok))
    assert res.status_code == 200, res.text


# ----- 1. safe-word failure cap under a parallel burst -----

def test_safeword_burst_cannot_exceed_cap_and_notifies_once(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_SAFEWORD_VERIFY_MAX", "5")
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    _set_safe_word(client, a_tok, clone["id"])
    from app import main
    start = threading.Barrier(12)
    results = []

    def guess():
        start.wait(timeout=15)
        with TestClient(main.app, raise_server_exceptions=False) as c:
            res = c.post(f"/api/clones/{clone['id']}/safe-word/verify",
                         json={"safe_word": "wrong guess"}, headers=_h(b_tok))
            results.append(res.status_code)

    threads = [threading.Thread(target=guess) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Exactly the cap's worth of guesses were checked (and
    # failed, 403); the rest were refused at the gate (429)
    # without their words ever being checked. Count-then-record
    # let a burst like this verify every guess before the first
    # failure landed.
    assert results.count(403) == 5, results
    assert results.count(429) == 7, results
    # The counted failures in the database stop at the cap...
    rows = _db("SELECT * FROM safeword_failures WHERE clone_id = ?", (clone["id"],))
    assert len(rows) == 5
    # ...and the owner heard about the trip exactly once.
    notices = [n for n in _notices_for("a@example.com")
               if n["subject"] == "Safe-word attempts on your TwinVisit clone"]
    assert len(notices) == 1


def test_safeword_success_after_failures_still_clears_the_count(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    _set_safe_word(client, a_tok, clone["id"])
    for _ in range(2):
        res = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                          json={"safe_word": "wrong guess"}, headers=_h(b_tok))
        assert res.status_code == 403
    assert len(_db("SELECT * FROM safeword_failures")) == 2
    # The correct word succeeds — and its own reservation goes
    # with the rest of the episode: a success never counts.
    out = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                      json={"safe_word": "purple mango"}, headers=_h(b_tok))
    assert out.status_code == 200, out.text
    assert out.json()["required"] is True
    assert _db("SELECT * FROM safeword_failures") == []


# ----- 2. registration: validation order + atomic replacement -----

def test_register_malformed_email_spends_no_rate_limit(client):
    from app import ratelimit
    for _ in range(6):
        res = client.post("/api/auth/register", json={
            "email": "not-an-address", "password": PW,
            "display_name": "Nobody", "age_confirmed": True})
        assert res.status_code == 422, res.text
    # Six malformed tries — over the per-email limit of five —
    # and the bucket was never charged: the address is refused
    # before its allowance is touched.
    assert ratelimit.hits("register_email", "not-an-address", 3600) == 0
    # And a well-formed registration from the same source still
    # goes through: nothing about the garbage slowed it down.
    res = client.post("/api/auth/register", json={
        "email": "real@example.com", "password": PW,
        "display_name": "Real", "age_confirmed": True})
    assert res.status_code == 201, res.text


def test_register_concurrent_same_email_one_pending_row(client):
    from app import main, otp
    start = threading.Barrier(4)
    results = []

    def ask():
        start.wait(timeout=15)
        with TestClient(main.app, raise_server_exceptions=False) as c:
            res = c.post("/api/auth/register", json={
                "email": "race@example.com", "password": PW,
                "display_name": "Race", "age_confirmed": True})
            results.append(res)

    threads = [threading.Thread(target=ask) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Every crossing sign-up answered cleanly — a 201 with a
    # pending id, never a 500 from the unique index.
    assert all(r.status_code == 201 for r in results), [r.status_code for r in results]
    # Exactly one pending registration exists for the address,
    # and it belongs to one of the sign-ups that crossed: the
    # writes replaced each other atomically instead of stacking
    # or colliding.
    rows = _db("SELECT * FROM pending_registrations WHERE email = ?",
               ("race@example.com",))
    assert len(rows) == 1
    handles = {otp.hash_handle(r.json()["pending_id"]) for r in results}
    assert rows[0]["handle_hash"] in handles


def test_register_sequential_replacement_verifies_with_new_handle(client):
    first = client.post("/api/auth/register", json={
        "email": "swap@example.com", "password": PW,
        "display_name": "Swap", "age_confirmed": True})
    assert first.status_code == 201, first.text
    second = client.post("/api/auth/register", json={
        "email": "swap@example.com", "password": PW,
        "display_name": "Swap", "age_confirmed": True})
    assert second.status_code == 201, second.text
    rows = _db("SELECT * FROM pending_registrations WHERE email = ?",
               ("swap@example.com",))
    assert len(rows) == 1
    # The first sign-up's handle was replaced, not stacked: it
    # no longer resolves to a pending registration.
    stale = client.post("/api/auth/register/verify", json={
        "pending_id": first.json()["pending_id"],
        "code": _code_for("swap@example.com")})
    assert stale.status_code == 400, stale.text
    # The surviving registration verifies into the account.
    done = client.post("/api/auth/register/verify", json={
        "pending_id": second.json()["pending_id"],
        "code": _code_for("swap@example.com")})
    assert done.status_code == 201, done.text
    assert done.json()["user"]["email"] == "swap@example.com"


def test_register_replacement_resets_code_attempts(client):
    # A re-registration replaces the pending row wholesale: code
    # tries spent against the old code do not follow the new one.
    res = client.post("/api/auth/register", json={
        "email": "redo@example.com", "password": PW,
        "display_name": "Redo", "age_confirmed": True})
    assert res.status_code == 201, res.text
    real = _code_for("redo@example.com")
    wrong = "000000" if real != "000000" else "111111"
    for _ in range(2):
        bad = client.post("/api/auth/register/verify", json={
            "pending_id": res.json()["pending_id"], "code": wrong})
        assert bad.status_code == 400, bad.text
    assert _db("SELECT attempts FROM pending_registrations "
               "WHERE email = ?", ("redo@example.com",))[0]["attempts"] == 2
    again = client.post("/api/auth/register", json={
        "email": "redo@example.com", "password": PW,
        "display_name": "Redo", "age_confirmed": True})
    assert again.status_code == 201, again.text
    rows = _db("SELECT attempts FROM pending_registrations WHERE email = ?",
               ("redo@example.com",))
    assert len(rows) == 1 and rows[0]["attempts"] == 0


# ----- 3. capsule edits: the checks ride the write connection -----

def test_patch_capsule_delivered_still_refused(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    cap = _capsule(client, a_tok, clone["id"], b_id)
    _db("INSERT INTO capsule_deliveries (capsule_id, user_id) VALUES (?, ?)",
        (cap["id"], b_id))
    res = client.patch(f"/api/capsules/{cap['id']}",
                       json={"text": "Changed after delivery."}, headers=_h(a_tok))
    assert res.status_code == 409, res.text
    assert _db("SELECT text FROM capsules WHERE id = ?", (cap["id"],))[0]["text"] == "For later."


def test_patch_capsule_past_due_still_refused(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    cap = _capsule(client, a_tok, clone["id"], b_id)
    # The stored moment passes without any delivery: the letter
    # is effectively sent and stays uneditable.
    _db("UPDATE capsules SET deliver_at_utc = '2020-01-01 00:00:00' WHERE id = ?",
        (cap["id"],))
    res = client.patch(f"/api/capsules/{cap['id']}",
                       json={"text": "Too late."}, headers=_h(a_tok))
    assert res.status_code == 409, res.text
    assert _db("SELECT text FROM capsules WHERE id = ?", (cap["id"],))[0]["text"] == "For later."


def test_patch_capsule_normal_edit_still_works(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    cap = _capsule(client, a_tok, clone["id"], b_id, tz_name="UTC")
    assert cap["deliver_at_utc"] == "2030-06-15 09:00:00"
    # A text edit and a timezone-only edit both still land, the
    # latter still reinterpreting the wall time in the new zone
    # — now derived from the row the write connection just read.
    res = client.patch(f"/api/capsules/{cap['id']}",
                       json={"text": "New words."}, headers=_h(a_tok))
    assert res.status_code == 200, res.text
    assert res.json()["text"] == "New words."
    res = client.patch(f"/api/capsules/{cap['id']}",
                       json={"tz_name": "Asia/Kolkata"}, headers=_h(a_tok))
    assert res.status_code == 200, res.text
    assert res.json()["deliver_at_utc"] == "2030-06-15 03:30:00"


# ----- 4. check-in creation: circle re-verified at the write -----

def test_create_checkin_for_non_connected_recipient_refused(client):
    a_tok, a_id = _register(client, "a@example.com")
    _b_tok, b_id = _register(client, "b@example.com")
    clone = _active_clone(client, a_tok)
    # b exists but is not in a's circle: one 422, no plan stored.
    res = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": b_id, "weekday": 0,
        "local_time": "09:00", "template_text": "Thinking of you"},
        headers=_h(a_tok))
    assert res.status_code == 422, res.text
    # A recipient who does not exist at all gets the same answer.
    res = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": 999999, "weekday": 0,
        "local_time": "09:00", "template_text": "Thinking of you"},
        headers=_h(a_tok))
    assert res.status_code == 422, res.text
    assert _db("SELECT * FROM checkins") == []


def test_create_checkin_for_circle_member_still_works(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    res = client.post("/api/checkins", json={
        "clone_id": clone["id"], "recipient_id": b_id, "weekday": 2,
        "local_time": "08:30", "template_text": "Morning!"},
        headers=_h(a_tok))
    assert res.status_code == 201, res.text
    assert res.json()["recipient_id"] == b_id


# ----- 5. session revocation needs the full reference -----

def test_revoke_session_short_prefix_no_longer_revokes(client):
    tok, _uid = _register(client, "a@example.com")
    other = client.post("/api/auth/login", json={
        "email": "a@example.com", "password": PW})
    assert other.status_code == 200, other.text
    sessions = client.get("/api/auth/sessions", headers=_h(tok)).json()["sessions"]
    assert len(sessions) == 2
    # The other sign-in's session — the one this token is not
    # using — is the revocation target.
    target = [s for s in sessions if not s["current"]][0]
    full = target["id"]
    assert len(full) == 12
    # The first 8 characters of its reference: refused, and the
    # session survives the attempt.
    res = client.delete(f"/api/auth/sessions/{full[:8]}", headers=_h(tok))
    assert res.status_code == 404, res.text
    assert len(client.get("/api/auth/sessions", headers=_h(tok)).json()["sessions"]) == 2
    # The full 12-character reference the list shows still works.
    res = client.delete(f"/api/auth/sessions/{full}", headers=_h(tok))
    assert res.status_code == 200, res.text
    remaining = client.get("/api/auth/sessions", headers=_h(tok)).json()["sessions"]
    assert [s["id"] for s in remaining] == [s["id"] for s in sessions if s["current"]]
