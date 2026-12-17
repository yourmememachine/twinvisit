"""Phase-12 fix round: what this file pins.

- the summary redaction follows the person a field names, not
  the row it sits on: when a summary's guest has left the
  circle, the guest's id is redacted — and so is ended_by when
  the guest is who ended the call (already pinned in Phase-5) —
  but when the OWNER ended the call, ended_by is the viewer's
  own id and stays, in the summary list and in the vault
  export alike. Erasing it falsified the owner's own record
  ("you ended this call") to hide someone that field never
  identified;
- create_room and create_checkin re-read the clone inside
  their write transaction and judge it there: a clone deleted
  after the pre-check is answered 404 (the pre-check's own
  answer) instead of surfacing as a foreign-key conflict at
  the insert, and one switched off after the pre-check is
  answered with the active gate's 409 instead of the room or
  plan being created for a clone that is no longer active.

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


def _register(client, email, password=None):
    if password is None:
        password = PW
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


def _drop_connection(client, tok):
    circle = client.get("/api/connections", headers=_h(tok)).json()["circle"]
    assert len(circle) == 1
    res = client.delete(f"/api/connections/{circle[0]['id']}", headers=_h(tok))
    assert res.status_code == 200, res.text


def _confirm_lobby(client, a_tok, a_id, b_tok, b_id, clone_id):
    r1 = client.post(f"/api/clones/{clone_id}/lobby-confirm",
                     json={"other_id": b_id}, headers=_h(a_tok))
    assert r1.status_code == 200, r1.text
    r2 = client.post(f"/api/clones/{clone_id}/lobby-confirm",
                     json={"other_id": a_id}, headers=_h(b_tok))
    assert r2.status_code == 200, r2.text


def _raw_delete_clone(clone_id):
    """Delete the clone row from a raw connection — the racing
    teardown in these tests. A raw connection does not enforce
    foreign keys (the app's connections do), so the row goes
    while its child rows are still standing, exactly the state
    the endpoint's insert would have met."""
    from app import db
    raw = sqlite3.connect(str(db.db_path()), timeout=3)
    try:
        raw.execute("DELETE FROM clones WHERE id = ?", (clone_id,))
        raw.commit()
    finally:
        raw.close()


# ----- 1. ended_by redaction follows the person it names -----

def test_summary_redaction_keeps_the_owners_own_ended_by(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    # A call the OWNER ended: ended_by is the owner's own id.
    _db("INSERT INTO rooms (owner_id, guest_id, clone_id, status) VALUES (?, ?, ?, 'ended')",
        (a_id, b_id, clone["id"]))
    room_id = _db("SELECT id FROM rooms")[0]["id"]
    _db("INSERT INTO room_summaries (room_id, owner_id, guest_id, clone_id, ended_by) "
        "VALUES (?, ?, ?, ?, ?)", (room_id, a_id, b_id, clone["id"], a_id))

    def _summary():
        out = client.get("/api/room-summaries", headers=_h(a_tok))
        assert out.status_code == 200, out.text
        return out.json()["summaries"][0]

    # Still in the circle: nothing is redacted.
    item = _summary()
    assert item["guest_id"] == b_id and item["ended_by"] == a_id
    # The guest leaves the circle: THEIR id is redacted from
    # every field that carried it — but ended_by names the
    # owner, not the guest, and the owner's own attribution
    # ("you ended this call") stays in their own record.
    _drop_connection(client, a_tok)
    item = _summary()
    assert item["guest_id"] is None
    assert item["guest_name"] == "Former connection"
    assert item["ended_by"] == a_id
    # The vault export applies the same rule to its copy.
    res = client.post("/api/vault/export", json={"password": PW}, headers=_h(a_tok))
    assert res.status_code == 200, res.text
    exported = res.json()["room_summaries"][0]
    assert exported["guest_id"] is None
    assert exported["ended_by"] == a_id
    # And the stored row was never touched by either redaction.
    row = _db("SELECT guest_id, ended_by FROM room_summaries WHERE id = ?",
              (item["id"],))[0]
    assert row["guest_id"] == b_id and row["ended_by"] == a_id


# ----- 2. create_room: the clone is judged inside the write -----

def test_create_room_clone_switched_off_after_the_precheck(client, monkeypatch):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    _confirm_lobby(client, a_tok, a_id, b_tok, b_id, clone["id"])
    from app import main

    real_own_clone = main._own_clone

    def own_clone_then_switch_off(clone_id, user):
        row = real_own_clone(clone_id, user)
        if clone_id == clone["id"]:
            # The clone is switched off after the ownership
            # snapshot was taken and before the write
            # transaction re-reads it: the pre-check judged a
            # clone that was active a moment ago.
            _db("UPDATE clones SET status = 'draft' WHERE id = ?", (clone_id,))
        return row

    monkeypatch.setattr(main, "_own_clone", own_clone_then_switch_off)
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    # The active gate's own answer, from the re-read — not a
    # room opened for a clone that is no longer active.
    assert res.status_code == 409, res.text
    assert res.json()["detail"] == "Activate this clone with its consent phrase first"
    assert _db("SELECT COUNT(*) AS n FROM rooms")[0]["n"] == 0


def test_create_room_clone_deleted_after_the_precheck(client, monkeypatch):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    _confirm_lobby(client, a_tok, a_id, b_tok, b_id, clone["id"])
    from app import main

    real_own_clone = main._own_clone

    def own_clone_then_delete(clone_id, user):
        row = real_own_clone(clone_id, user)
        if clone_id == clone["id"]:
            # The clone is deleted after the ownership snapshot
            # was taken and before the write transaction
            # re-reads it.
            _raw_delete_clone(clone_id)
        return row

    monkeypatch.setattr(main, "_own_clone", own_clone_then_delete)
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    # The pre-check's own 404 for a missing clone — not the
    # foreign-key conflict the room insert used to surface.
    assert res.status_code == 404, res.text
    assert res.json()["detail"] == "Clone not found"
    assert _db("SELECT COUNT(*) AS n FROM rooms")[0]["n"] == 0


# ----- 3. create_checkin: the clone is judged inside the write -----

def _make_checkin(client, tok, clone_id, recipient_id):
    return client.post("/api/checkins", json={
        "clone_id": clone_id, "recipient_id": recipient_id, "weekday": 0,
        "local_time": "09:00", "template_text": "Thinking of you"},
        headers=_h(tok))


def test_create_checkin_clone_switched_off_after_the_precheck(client, monkeypatch):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    from app import main

    real_own_clone = main._own_clone

    def own_clone_then_switch_off(clone_id, user):
        row = real_own_clone(clone_id, user)
        if clone_id == clone["id"]:
            _db("UPDATE clones SET status = 'draft' WHERE id = ?", (clone_id,))
        return row

    monkeypatch.setattr(main, "_own_clone", own_clone_then_switch_off)
    res = _make_checkin(client, a_tok, clone["id"], b_id)
    assert res.status_code == 409, res.text
    assert res.json()["detail"] == "Activate this clone with its consent phrase first"
    assert _db("SELECT COUNT(*) AS n FROM checkins")[0]["n"] == 0


def test_create_checkin_clone_deleted_after_the_precheck(client, monkeypatch):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    from app import main

    real_own_clone = main._own_clone

    def own_clone_then_delete(clone_id, user):
        row = real_own_clone(clone_id, user)
        if clone_id == clone["id"]:
            _raw_delete_clone(clone_id)
        return row

    monkeypatch.setattr(main, "_own_clone", own_clone_then_delete)
    res = _make_checkin(client, a_tok, clone["id"], b_id)
    # The pre-check's own 404 for a missing clone — not the
    # foreign-key conflict the conditional insert used to
    # surface.
    assert res.status_code == 404, res.text
    assert res.json()["detail"] == "Clone not found"
    assert _db("SELECT COUNT(*) AS n FROM checkins")[0]["n"] == 0
