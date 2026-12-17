"""Phase-10 fix round: what this file pins.

- patch_capsule answers 404, not a crash, when the capsule is
  deleted between the ownership snapshot and the fresh re-read
  its write transaction opens with (the re-read is guarded the
  way patch_clone's identical re-read already was);
- a delivery cannot land between delete_capsule's delivered
  check and its delete: the two are one serial step under the
  write lock, so the inbox's first delivery either lands first
  (and the delete is refused) or waits (and is never recorded
  for a capsule that is gone);
- a circle removal cannot land between create_room's gate
  re-verification and its insert: re-verification and insert
  are one serial step under the write lock, so the room is
  never created on a read that stopped being true in the gap;
- safe-word rotation and removal retire the clone's live
  conversation passes as one transition with the word change
  itself (the transition opens with the write lock, like the
  other multi-step writes);
- the check-in cap refusal names the cap that actually binds,
  including when the two caps are configured inverted (the
  per-account cap below the per-clone cap): the label is
  decided from the stored counts, not from which cap an
  operator was expected to set lower.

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


def _capsule(client, token, clone_id, recipient_id, **overrides):
    body = {"recipient_id": recipient_id, "text": "For later.",
            "deliver_at": "2030-06-15T09:00", "tz_offset_minutes": 0}
    body.update(overrides)
    res = client.post(f"/api/clones/{clone_id}/capsules", json=body, headers=_h(token))
    assert res.status_code == 201, res.text
    return res.json()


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


class _StatementHookConn:
    """A connection wrapper that fires a one-shot hook just
    after a chosen statement has run on it — the deterministic
    way to place a racing write inside the gap between an
    endpoint's check and its write, the same interleaving the
    hook on a helper function gives the endpoints that call
    one mid-flow."""

    def __init__(self, real, needle, hook):
        self._real = real
        self._needle = needle
        self._hook = hook

    def execute(self, sql, params=()):
        cur = self._real.execute(sql, params)
        if self._hook is not None and self._needle in sql:
            hook, self._hook = self._hook, None
            hook()
        return cur

    def __getattr__(self, name):
        return getattr(self._real, name)


class _hook_db_connect:
    """Swap db.connect for statement-hooking connections for
    the span of one request, then put the original back."""

    def __init__(self, needle, hook):
        self._needle = needle
        self._hook = hook

    def __enter__(self):
        from app import db
        self._db = db
        self._real_connect = db.connect
        real_connect, needle, hook = self._real_connect, self._needle, self._hook
        db.connect = lambda: _StatementHookConn(real_connect(), needle, hook)
        return self

    def __exit__(self, *exc):
        self._db.connect = self._real_connect
        return False


# ----- 1. patch_capsule: deleted in the gap -> 404, not a crash -----

def test_patch_capsule_deleted_between_snapshot_and_reread_answers_404(client, monkeypatch):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    capsule = _capsule(client, a_tok, clone["id"], b_id)
    from app import main

    real_own_capsule = main._own_capsule

    def own_capsule_then_delete(capsule_id, user):
        row = real_own_capsule(capsule_id, user)
        if capsule_id == capsule["id"]:
            # The capsule is deleted after the ownership
            # snapshot was taken and before the write
            # transaction re-reads it.
            _db("DELETE FROM capsule_deliveries WHERE capsule_id = ?", (capsule_id,))
            _db("DELETE FROM capsules WHERE id = ?", (capsule_id,))
        return row

    monkeypatch.setattr(main, "_own_capsule", own_capsule_then_delete)
    res = client.patch(f"/api/capsules/{capsule['id']}", json={"text": "Edited"},
                       headers=_h(a_tok))
    # The same 404 a missing capsule gets — not a crash on the
    # empty re-read.
    assert res.status_code == 404, res.text
    assert res.json()["detail"] == "Capsule not found"


# ----- 2. safe-word transitions retire live passes -----

def test_safe_word_rotation_and_removal_retire_live_passes(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)

    def passes():
        return _db("SELECT COUNT(*) AS n FROM conversation_passes WHERE clone_id = ?",
                   (clone["id"],))[0]["n"]

    def verify(word):
        return client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                           json={"safe_word": word}, headers=_h(b_tok))

    res = client.put(f"/api/clones/{clone['id']}/safe-word",
                     json={"safe_word": "purple mango", "current_password": PW},
                     headers=_h(a_tok))
    assert res.status_code == 200, res.text
    assert verify("purple mango").status_code == 200
    assert passes() == 1
    # Rotation is one transition: the word changes and the pass
    # earned under the old word is retired with it.
    res = client.put(f"/api/clones/{clone['id']}/safe-word",
                     json={"safe_word": "copper kettle", "current_password": PW},
                     headers=_h(a_tok))
    assert res.status_code == 200, res.text
    assert passes() == 0
    # A pass earned under the new word is retired the same way
    # when the word is removed.
    assert verify("copper kettle").status_code == 200
    assert passes() == 1
    res = client.post(f"/api/clones/{clone['id']}/safe-word/remove",
                      json={"current_password": PW}, headers=_h(a_tok))
    assert res.status_code == 200, res.text
    assert passes() == 0


# ----- 3. delete_capsule: a delivery cannot land mid-delete -----

def test_delete_capsule_delivery_cannot_land_between_check_and_delete(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    capsule = _capsule(client, a_tok, clone["id"], b_id)
    outcome = {}

    def attempt_delivery():
        # The inbox recording the first delivery, in the gap
        # between delete_capsule's delivered check and its
        # delete. Under the deferred opening this insert
        # committed in the gap and the delete then removed the
        # delivery record along with the capsule — a letter
        # already out the door, called back. Under the write
        # lock the delivery is turned away instead.
        _raw_attempt(
            "INSERT INTO capsule_deliveries (capsule_id, user_id) VALUES (?, ?)",
            (capsule["id"], b_id), outcome)

    with _hook_db_connect("SELECT 1 FROM capsule_deliveries", attempt_delivery):
        res = client.request("DELETE", f"/api/capsules/{capsule['id']}",
                             headers=_h(a_tok))
    assert res.status_code == 200, res.text
    assert outcome.get("blocked") is True
    assert "landed" not in outcome
    # The delete completed against a capsule that was never
    # delivered at any moment of it.
    assert _db("SELECT COUNT(*) AS n FROM capsules WHERE id = ?",
               (capsule["id"],))[0]["n"] == 0
    assert _db("SELECT COUNT(*) AS n FROM capsule_deliveries WHERE capsule_id = ?",
               (capsule["id"],))[0]["n"] == 0


# ----- 4. create_room: a removal cannot land mid-create -----

def test_create_room_removal_cannot_land_between_recheck_and_insert(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    r1 = client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                     json={"other_id": b_id}, headers=_h(a_tok))
    assert r1.status_code == 200, r1.text
    r2 = client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                     json={"other_id": a_id}, headers=_h(b_tok))
    assert r2.status_code == 200, r2.text
    outcome = {}

    def attempt_removal():
        # The circle link is removed in the gap between
        # create_room's re-verification (on its write
        # connection) and its insert. Under the deferred
        # opening the removal committed in the gap and the
        # room was still created, on a read that had stopped
        # being true. Under the write lock the removal is
        # turned away until the room exists.
        _raw_attempt(
            "DELETE FROM connections WHERE (requester_id = ? AND addressee_id = ?) "
            "OR (requester_id = ? AND addressee_id = ?)",
            (a_id, b_id, b_id, a_id), outcome)

    with _hook_db_connect(
            "SELECT owner_confirmed_at, guest_confirmed_at FROM room_confirms",
            attempt_removal):
        res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                          headers=_h(a_tok))
    assert res.status_code == 201, res.text
    assert outcome.get("blocked") is True
    assert "landed" not in outcome
    # The room stands, and so does the link it was gated on.
    assert _db("SELECT COUNT(*) AS n FROM rooms WHERE id = ?",
               (res.json()["id"],))[0]["n"] == 1
    assert _db("SELECT COUNT(*) AS n FROM connections WHERE status = 'accepted' "
               "AND ((requester_id = ? AND addressee_id = ?) "
               "OR (requester_id = ? AND addressee_id = ?))",
               (a_id, b_id, b_id, a_id))[0]["n"] == 1


# ----- 5. check-in caps: the label names the cap that binds -----

def _make_checkin(client, tok, clone_id, recipient_id):
    return client.post("/api/checkins", json={
        "clone_id": clone_id, "recipient_id": recipient_id, "weekday": 0,
        "local_time": "09:00", "template_text": "Thinking of you"},
        headers=_h(tok))


def test_checkin_cap_labels_stay_correct_with_inverted_caps(client, monkeypatch):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    # The caps configured inverted — the per-account cap BELOW
    # the per-clone cap. The account cap is the binding one
    # while this clone is still under its own, and the refusal
    # must say so.
    monkeypatch.setenv("TWINVISIT_MAX_CHECKINS_PER_CLONE", "3")
    monkeypatch.setenv("TWINVISIT_MAX_CHECKINS_PER_ACCOUNT", "2")
    assert _make_checkin(client, a_tok, clone["id"], b_id).status_code == 201
    assert _make_checkin(client, a_tok, clone["id"], b_id).status_code == 201
    res = _make_checkin(client, a_tok, clone["id"], b_id)
    assert res.status_code == 409, res.text
    assert "per account" in res.json()["detail"]
    # The ordinary direction still names the per-clone cap when
    # that is the one that binds.
    monkeypatch.setenv("TWINVISIT_MAX_CHECKINS_PER_CLONE", "2")
    monkeypatch.setenv("TWINVISIT_MAX_CHECKINS_PER_ACCOUNT", "50")
    res = _make_checkin(client, a_tok, clone["id"], b_id)
    assert res.status_code == 409, res.text
    assert "per clone" in res.json()["detail"]
