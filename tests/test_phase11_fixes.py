"""Phase-11 fix round: what this file pins.

- a circle removal cannot land between create_checkin's gate
  re-verification and its conditional insert: re-verification
  and insert are one serial step under the write lock, so a
  plan is never created on a read that stopped being true in
  the gap (the insert's own WHERE guards the quota counts, but
  it never re-checked the link);
- a safe-word try is judged against the word in force when it
  mints, not the word in force when it started: a rotation
  landing between the try's reservation/judgement and its mint
  refuses the old word (the reservation standing as the one
  failure record for the try), and the new word still mints
  and clears the episode.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import sqlite3

import pytest
from fastapi.testclient import TestClient

PW = "Str0ng!Pass-42"


def _wav_bytes(seconds=1.0, rate=8000):
    """A real PCM WAV: proper fmt/data chunks, `seconds` of
    silence at 16-bit mono."""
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


def _active_clone(client, token, name="My Clone"):
    clone = _clone(client, token, name)
    res = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        files={"file": ("sample.wav", io.BytesIO(WAV), "audio/wav")},
        data={"phrase": clone["consent_phrase"], "recorded_in_browser": "true"},
        headers=_h(token),
    )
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


def _raw_attempt(sql, params, outcome):
    """One write from a raw, short-timeout connection — the
    racing request in these tests. It either commits (the gap
    was open: outcome "landed") or is turned away by the write
    lock the endpoint already holds (outcome "blocked")."""
    from app import db
    attempt = sqlite3.connect(str(db.db_path()), timeout=3)
    try:
        attempt.execute(sql, params)
        attempt.commit()
        outcome["landed"] = True
    except sqlite3.OperationalError:
        outcome["blocked"] = True
    finally:
        attempt.close()


class _CountingHookConn:
    """A connection wrapper that fires a one-shot hook just
    after the Nth statement matching a needle has run on any
    connection — the deterministic way to place a racing write
    inside the gap between an endpoint's re-verification (the
    second matching read: the pre-check is the first) and its
    insert."""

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
    """Swap db.connect for counting-hook connections for the
    span of one request, then put the original back."""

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
        # The count is shared across every connection the span
        # opens: each db.connect() builds a fresh wrapper, and
        # the reads being counted run on different connections.
        shared = {"seen": 0}
        db.connect = lambda: _CountingHookConn(real_connect(), needle, target, hook, shared)
        return self

    def __exit__(self, *exc):
        self._db.connect = self._real_connect
        return False


# ----- 1. create_checkin: a removal cannot land mid-create -----

def test_create_checkin_removal_cannot_land_between_recheck_and_insert(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    outcome = {}

    def attempt_removal():
        # The circle link is removed in the gap between
        # create_checkin's re-verification (on its write
        # connection) and its conditional insert. Under the
        # deferred opening the removal committed in the gap and
        # the plan was still created, on a read that had
        # stopped being true — the insert's WHERE counts rows,
        # it does not re-check the link. Under the write lock
        # the removal is turned away until the plan exists.
        _raw_attempt(
            "DELETE FROM connections WHERE (requester_id = ? AND addressee_id = ?) "
            "OR (requester_id = ? AND addressee_id = ?)",
            (a_id, b_id, b_id, a_id), outcome)

    # The connections read runs twice in this request: the
    # are_connected pre-check is the first, the write
    # connection's re-verification is the second. The hook
    # fires in the gap right after the second.
    with _hook_db_connect_nth("SELECT * FROM connections WHERE", 2, attempt_removal):
        res = client.post("/api/checkins", json={
            "clone_id": clone["id"], "recipient_id": b_id, "weekday": 0,
            "local_time": "09:00", "template_text": "Thinking of you"},
            headers=_h(a_tok))
    assert res.status_code == 201, res.text
    assert outcome.get("blocked") is True
    assert "landed" not in outcome
    # The plan stands, and so does the link it was gated on.
    assert _db("SELECT COUNT(*) AS n FROM checkins WHERE id = ?",
               (res.json()["id"],))[0]["n"] == 1
    assert _db("SELECT COUNT(*) AS n FROM connections WHERE status = 'accepted' "
               "AND ((requester_id = ? AND addressee_id = ?) "
               "OR (requester_id = ? AND addressee_id = ?))",
               (a_id, b_id, b_id, a_id))[0]["n"] == 1


# ----- 2. verify_safe_word: judged against the word in force at the mint -----

def test_safeword_verify_refuses_the_old_word_after_a_mid_flight_rotation(client, monkeypatch):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    res = client.put(f"/api/clones/{clone['id']}/safe-word",
                     json={"safe_word": "purple mango", "current_password": PW},
                     headers=_h(a_tok))
    assert res.status_code == 200, res.text

    from app import auth
    real_verify = auth.verify_password
    rotated = []

    def judge_then_rotate(password, stored):
        # The word is judged — and in the same instant the
        # owner rotates it (a direct write standing in for the
        # rotation request, which commits on its own
        # connection). The rotation lands after this try's
        # reservation and judgement, before its mint.
        result = real_verify(password, stored)
        if not rotated:
            rotated.append(True)
            _db("UPDATE clones SET safe_word_hash = ? WHERE id = ?",
                (auth.hash_password("copper kettle"), clone["id"]))
        return result

    monkeypatch.setattr(auth, "verify_password", judge_then_rotate)
    res = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                      json={"safe_word": "purple mango"}, headers=_h(b_tok))
    # The old word no longer stands: the try is refused and no
    # pass is minted under it.
    assert res.status_code == 403, res.text
    assert _db("SELECT COUNT(*) AS n FROM conversation_passes WHERE clone_id = ?",
               (clone["id"],))[0]["n"] == 0
    # The refused try counts exactly once: the reservation it
    # made is its failure record — neither erased by the
    # refusal nor doubled by the second judgement.
    assert _db("SELECT COUNT(*) AS n FROM safeword_failures "
               "WHERE clone_id = ? AND user_id = ?",
               (clone["id"], b_id))[0]["n"] == 1
    # The word now in force still mints, and the success clears
    # the episode as always. (The real function is restored by
    # setting it back — monkeypatch.undo() would also undo the
    # fixture's environment, which the session lookup needs.)
    monkeypatch.setattr(auth, "verify_password", real_verify)
    res = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                      json={"safe_word": "copper kettle"}, headers=_h(b_tok))
    assert res.status_code == 200, res.text
    assert res.json()["required"] is True
    assert _db("SELECT COUNT(*) AS n FROM conversation_passes WHERE clone_id = ?",
               (clone["id"],))[0]["n"] == 1
    assert _db("SELECT COUNT(*) AS n FROM safeword_failures WHERE clone_id = ?",
               (clone["id"],))[0]["n"] == 0
