"""Room-mutation atomicity + security self-audit fix round.

- the five room mutations (heartbeat, speaking, event post,
  co-pilot, mode) re-check and write under one BEGIN IMMEDIATE
  transaction: a room ending that tries to land between the
  re-check and the write is blocked by the write lock, not
  slipped past;
- join verifies circle, lobby confirmations and the safe-word
  pass inside that same write transaction, so a safe-word
  rotation retiring the pass cannot land between the check
  and the join;
- an OTP code retired by a resend that lands between the
  verify read and the try reservation no longer verifies
  against the pre-resend snapshot (sign-up and reset flows);
- the clone-video sniffer accepts only video ftyp brands —
  image (heic/avif) and audio (M4A) containers are refused,
  mirroring the voice-sample sniffer's brand rule;
- security headers carry form-action and a Permissions-Policy
  (camera/microphone for this origin only), and every app
  database connection runs with secure_delete on.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import sqlite3

import pytest
from fastapi.testclient import TestClient

PW = "Str0ng!Pass-42"


def _wav_bytes(seconds=1.0, rate=8000):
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


def _register(client, email):
    res = client.post("/api/auth/register", json={
        "email": email, "password": PW,
        "display_name": email.split("@")[0], "age_confirmed": True})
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


def _pair_room(client, join=True):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    res = client.post("/api/connections", json={"email": "b@example.com"},
                      headers=_h(a_tok))
    cid = res.json()["id"]
    assert client.post(f"/api/connections/{cid}/accept",
                       headers=_h(b_tok)).status_code == 200
    clone = client.post("/api/clones", json={"name": "My Clone"},
                        headers=_h(a_tok)).json()
    res = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        files={"file": ("sample.wav", io.BytesIO(WAV), "audio/wav")},
        data={"phrase": clone["consent_phrase"], "recorded_in_browser": "true"},
        headers=_h(a_tok))
    assert res.status_code == 200, res.text
    clone = res.json()
    for tok, other in ((a_tok, b_id), (b_tok, a_id)):
        r = client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                        json={"other_id": other}, headers=_h(tok))
        assert r.status_code == 200, r.text
    room = client.post("/api/rooms",
                       json={"clone_id": clone["id"], "guest_id": b_id},
                       headers=_h(a_tok))
    assert room.status_code == 201, room.text
    room = room.json()
    if join:
        joined = client.post(f"/api/rooms/{room['id']}/join", json={},
                             headers=_h(b_tok))
        assert joined.status_code == 200, joined.text
    return a_tok, a_id, b_tok, b_id, clone, room


class _HookConn:
    """Fires a one-shot hook just after the Nth statement
    matching a needle has run on any connection in the span."""

    def __init__(self, real, needle, target, hook, shared):
        self._real = real
        self._needle = needle
        self._target = target
        self._hook = hook
        self._shared = shared

    def execute(self, sql, params=()):
        cur = self._real.execute(sql, params)
        if self._needle in sql:
            self._shared["seen"] += 1
            if self._shared["seen"] == self._target and self._hook is not None:
                hook, self._hook = self._hook, None
                hook()
        return cur

    def __getattr__(self, name):
        return getattr(self._real, name)


class _hook_db_connect_nth:
    def __init__(self, needle, target, hook):
        self._needle = needle
        self._target = target
        self._hook = hook

    def __enter__(self):
        from app import db
        self._db = db
        self._real_connect = db.connect
        real_connect = self._real_connect
        needle, target, hook = self._needle, self._target, self._hook
        shared = {"seen": 0}
        db.connect = lambda: _HookConn(real_connect(), needle, target, hook, shared)
        return self

    def __exit__(self, *exc):
        self._db.connect = self._real_connect
        return False


def _raw_attempt(sql, params, outcome):
    """One write from a raw, short-timeout connection — the
    racing request in these tests."""
    from app import db
    attempt = sqlite3.connect(str(db.db_path()), timeout=0.3)
    try:
        attempt.execute(sql, params)
        attempt.commit()
        outcome["landed"] = True
    except sqlite3.OperationalError:
        outcome["blocked"] = True
    finally:
        attempt.close()


# ----- room mutations are one serial step -----

def test_room_mutations_hold_write_lock_across_recheck_and_write(client):
    a_tok, _a_id, b_tok, _b_id, _clone, room = _pair_room(client)
    rid = room["id"]
    mutations = [
        ("heartbeat", lambda: client.post(
            f"/api/rooms/{rid}/heartbeat", headers=_h(b_tok)), 200),
        ("speaking", lambda: client.post(
            f"/api/rooms/{rid}/speaking", json={"speaking": True},
            headers=_h(b_tok)), 200),
        ("event", lambda: client.post(
            f"/api/rooms/{rid}/events",
            json={"kind": "message", "text": "hello"}, headers=_h(b_tok)), 201),
        ("copilot", lambda: client.post(
            f"/api/rooms/{rid}/copilot", json={"enabled": True},
            headers=_h(a_tok)), 200),
        ("mode", lambda: client.post(
            f"/api/rooms/{rid}/mode", json={"mode": "live"},
            headers=_h(a_tok)), 200),
    ]
    for name, call, want in mutations:
        outcome = {}
        # The 2nd room-row read is the write connection's
        # re-check (the 1st is the participant pre-check). A
        # racing end-room write fired at exactly that point
        # must be blocked by the write lock the re-check holds
        # — before the fix it landed, and the mutation then
        # wrote into the ended room.
        with _hook_db_connect_nth(
            "SELECT * FROM rooms WHERE id = ?", 2,
            lambda: _raw_attempt(
                "UPDATE rooms SET status = 'ended' WHERE id = ?",
                (rid,), outcome),
        ):
            res = call()
        assert res.status_code == want, (name, res.text)
        assert outcome.get("blocked") is True, (name, outcome)
        assert "landed" not in outcome, (name, outcome)
    row = _db("SELECT status, mode, copilot_enabled, guest_speaking "
              "FROM rooms WHERE id = ?", (rid,))[0]
    assert row["status"] == "open"
    assert row["mode"] == "live" and row["copilot_enabled"] == 1
    assert row["guest_speaking"] == 1


def test_room_join_verifies_safeword_inside_write_transaction(client):
    a_tok, _a_id, b_tok, b_id, clone, room = _pair_room(client, join=False)
    rid = room["id"]
    # The room was created before the word was set; setting it
    # ends open rooms, so set the word on a fresh room instead:
    # end this one, set the word, open another.
    assert client.post(f"/api/rooms/{rid}/end",
                       headers=_h(a_tok)).status_code == 200
    res = client.put(f"/api/clones/{clone['id']}/safe-word",
                     json={"safe_word": "purple mango",
                           "current_password": PW},
                     headers=_h(a_tok))
    assert res.status_code == 200, res.text
    room = client.post("/api/rooms",
                       json={"clone_id": clone["id"], "guest_id": b_id},
                       headers=_h(a_tok)).json()
    rid = room["id"]
    passed = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                         json={"safe_word": "purple mango"}, headers=_h(b_tok))
    assert passed.status_code == 200, passed.text
    token = passed.json()["pass_token"]

    outcome = {}
    # Fire the rotation's pass retirement at the join's
    # write-connection re-read: under the write lock it is
    # blocked and the verified pass admits the guest; before
    # the fix the check had already happened on another
    # connection and the retirement landed mid-join.
    with _hook_db_connect_nth(
        "SELECT * FROM rooms WHERE id = ?", 2,
        lambda: _raw_attempt(
            "DELETE FROM conversation_passes WHERE clone_id = ?",
            (clone["id"],), outcome),
    ):
        joined = client.post(f"/api/rooms/{rid}/join",
                             json={"pass_token": token}, headers=_h(b_tok))
    assert joined.status_code == 200, joined.text
    assert outcome.get("blocked") is True, outcome
    assert _db("SELECT * FROM conversation_passes WHERE clone_id = ?",
               (clone["id"],))

    # And a pass retired BEFORE the join is refused at the door.
    _db("DELETE FROM conversation_passes WHERE clone_id = ?", (clone["id"],))
    room2 = client.post("/api/rooms",
                        json={"clone_id": clone["id"], "guest_id": b_id},
                        headers=_h(a_tok)).json()
    refused = client.post(f"/api/rooms/{room2['id']}/join",
                          json={"pass_token": token}, headers=_h(b_tok))
    assert refused.status_code == 403
    assert refused.json()["detail"] == "Safe-word required"


# ----- OTP: a retired code does not verify -----

def _retire_code(table, scope, live_code):
    """Simulate a resend landing in the verify gap: the stored
    hash is replaced with a different code's, tries reset."""
    from app import db, otp
    other = "999999" if live_code != "999999" else "111111"
    conn = db.connect()
    try:
        row = conn.execute(f"SELECT id FROM {table}").fetchone()
        conn.execute(
            f"UPDATE {table} SET code_hash = ?, attempts = 0 WHERE id = ?",
            (otp.hash_code(scope, row["id"], other), row["id"]))
        conn.commit()
    finally:
        conn.close()


def test_otp_retired_signup_code_does_not_verify(client):
    res = client.post("/api/auth/register", json={
        "email": "new@example.com", "password": PW,
        "display_name": "New", "age_confirmed": True})
    assert res.status_code == 201, res.text
    code = _code_for("new@example.com")
    with _hook_db_connect_nth(
        "FROM pending_registrations WHERE handle_hash", 1,
        lambda: _retire_code("pending_registrations",
                             "pending_registrations", code),
    ):
        out = client.post("/api/auth/register/verify", json={
            "pending_id": res.json()["pending_id"], "code": code})
    assert out.status_code == 400, out.text
    assert _db("SELECT * FROM users WHERE email = ?",
               ("new@example.com",)) == []


def test_otp_retired_reset_code_does_not_verify(client):
    _register(client, "sam@example.com")
    res = client.post("/api/auth/password-reset/request",
                      json={"email": "sam@example.com"})
    assert res.status_code == 200, res.text
    code = _code_for("sam@example.com", "reset")
    with _hook_db_connect_nth(
        "FROM password_resets WHERE email", 1,
        lambda: _retire_code("password_resets", "password_resets", code),
    ):
        out = client.post("/api/auth/password-reset/verify", json={
            "email": "sam@example.com", "code": code,
            "new_password": "newpassword456"})
    assert out.status_code == 400, out.text
    # The password was not touched by the retired code.
    assert client.post("/api/auth/login", json={
        "email": "sam@example.com", "password": PW}).status_code == 200


# ----- upload sniffing + headers + secure_delete -----

def _ftyp(brand):
    return b"\x00\x00\x00\x18" + b"ftyp" + brand + b"\x00" * 20000


def test_upload_video_sniff_accepts_only_video_ftyp_brands(client):
    from app.main import _sniff_video
    for brand in (b"isom", b"iso2", b"avc1", b"mp41", b"mp42", b"M4V "):
        assert _sniff_video(_ftyp(brand)) == (".mp4", "video/mp4"), brand
    # Image and audio containers share the ftyp box; none of
    # them is a clone video.
    for brand in (b"heic", b"heix", b"avif", b"mif1", b"M4A ", b"M4B ", b"M4P "):
        assert _sniff_video(_ftyp(brand)) is None, brand
    assert _sniff_video(b"\x1a\x45\xdf\xa3" + b"\x00" * 20000) == (
        ".webm", "video/webm")

    tok, _uid = _register(client, "owner@example.com")
    clone = client.post("/api/clones", json={"name": "Me"},
                        headers=_h(tok)).json()
    res = client.post(
        f"/api/clones/{clone['id']}/clone-video",
        files={"file": ("video.mp4", io.BytesIO(_ftyp(b"heic")), "video/mp4")},
        data={"recorded_in_browser": "true"}, headers=_h(tok))
    assert res.status_code == 422, res.text


def test_security_headers_cover_forms_and_permissions(client):
    for path in ("/", "/api/auth/me"):
        res = client.get(path)
        csp = res.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "form-action 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "object-src 'none'" in csp
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["x-frame-options"] == "DENY"
        assert res.headers["referrer-policy"] == "no-referrer"
        assert res.headers["strict-transport-security"].startswith("max-age=")
        policy = res.headers["permissions-policy"]
        assert "camera=(self)" in policy
        assert "microphone=(self)" in policy
        assert "geolocation=()" in policy


def test_auth_db_connections_use_secure_delete(client):
    from app import db
    conn = db.connect()
    try:
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    finally:
        conn.close()
