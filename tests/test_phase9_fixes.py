"""Phase-9 fix round: what this file pins.

- the read-check-and-write paths open their write transaction
  with BEGIN IMMEDIATE, so the check and the write are one
  serial step: a capsule delivery that tries to land between
  patch_capsule's delivered check and its update is turned
  away by the write lock (and the patch then completes against
  a capsule that was never delivered), where the deferred
  opening let the delivery commit in the gap and the patch
  edited a letter that had already gone out;
- patch_clone judges the share-off transition on the row as it
  stands inside its write transaction, not on the snapshot the
  ownership check read earlier: sharing switched on (and a pass
  minted) after that snapshot can no longer leave a live pass
  standing when the patch switches sharing back off;
- two callers ending the same room at the same moment produce
  exactly one ending event and one summary, and both callers
  are answered with that same summary;
- account deletion reuses ONE shared "Deleted account"
  placeholder: two deletions point their anonymised references
  at the same placeholder row instead of adding a row each.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import sqlite3
import threading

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


# ----- 1. patch_capsule: a delivery cannot land mid-patch -----

def test_patch_capsule_delivery_cannot_land_between_check_and_update(client, monkeypatch):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    capsule = _capsule(client, a_tok, clone["id"], b_id)
    from app import db, main

    outcome = {}
    real_parse = main._parse_deliver_at

    def parse_with_delivery_attempt(raw, offset, zone, **kwargs):
        # patch_capsule has run its delivered/due checks and is
        # computing the update when a delivery lands (the inbox
        # recording one). Under the deferred opening this insert
        # committed in the gap; under BEGIN IMMEDIATE it is
        # turned away by the write lock the patch already holds.
        attempt = sqlite3.connect(str(db.db_path()), timeout=3)
        try:
            attempt.execute(
                "INSERT INTO capsule_deliveries (capsule_id, user_id) VALUES (?, ?)",
                (capsule["id"], b_id),
            )
            attempt.commit()
            outcome["delivered"] = True
        except sqlite3.OperationalError:
            outcome["blocked"] = True
        finally:
            attempt.close()
        return real_parse(raw, offset, zone, **kwargs)

    monkeypatch.setattr(main, "_parse_deliver_at", parse_with_delivery_attempt)
    res = client.patch(f"/api/capsules/{capsule['id']}", json={
        "text": "Edited after all", "deliver_at": "2031-01-01T09:00",
    }, headers=_h(a_tok))
    assert res.status_code == 200, res.text
    # The delivery never landed: it was refused by the lock, not
    # recorded and then edited over.
    assert outcome.get("blocked") is True
    assert "delivered" not in outcome
    assert _db("SELECT COUNT(*) AS n FROM capsule_deliveries WHERE capsule_id = ?",
               (capsule["id"],))[0]["n"] == 0
    # And the patch itself applied, against a capsule that was
    # undelivered at every moment of it.
    row = _db("SELECT text, deliver_at_utc FROM capsules WHERE id = ?",
              (capsule["id"],))[0]
    assert row["text"] == "Edited after all"
    assert row["deliver_at_utc"].startswith("2031-01-01")


# ----- 2. patch_clone: the share-off decision reads the fresh row -----

def test_patch_clone_share_off_retires_passes_minted_after_the_ownership_read(client, monkeypatch):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    from app import main

    real_own_clone = main._own_clone
    state = {"armed": False, "fired": False}

    def own_clone_with_a_race(clone_id, user):
        row = real_own_clone(clone_id, user)
        if state["armed"] and not state["fired"] and clone_id == clone["id"]:
            state["fired"] = True
            # After the snapshot this patch will judge on was
            # taken (sharing off), sharing is switched back on
            # and a guest earns a conversation pass under it.
            _db("UPDATE clones SET share_memory = 1 WHERE id = ?", (clone_id,))
            _db(
                "INSERT INTO conversation_passes "
                "(token_hash, user_id, clone_id, expires_at) VALUES (?, ?, ?, ?)",
                ("phase9-pass", b_id, clone_id, "2999-01-01 00:00:00"),
            )
        return row

    monkeypatch.setattr(main, "_own_clone", own_clone_with_a_race)
    state["armed"] = True
    res = client.patch(f"/api/clones/{clone['id']}", json={"share_memory": False},
                       headers=_h(a_tok))
    assert res.status_code == 200, res.text
    assert state["fired"] is True
    # Sharing is off — and the pass minted while it was (freshly)
    # on did not survive the switch: the transition was judged
    # on the row inside the write transaction, where sharing
    # stood at on, not on the stale snapshot, where it stood
    # at off and no retirement seemed needed.
    assert res.json()["share_memory"] in (0, False)
    assert _db("SELECT COUNT(*) AS n FROM conversation_passes WHERE clone_id = ?",
               (clone["id"],))[0]["n"] == 0


# ----- 3. end_room: two callers, one ending -----

def test_concurrent_room_ends_write_one_summary_and_one_ending_event(client):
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

    from app.main import app
    barrier = threading.Barrier(2)
    results = []

    def end(token):
        with TestClient(app) as c:
            barrier.wait(timeout=30)
            r = c.post(f"/api/rooms/{room['id']}/end", headers=_h(token))
            results.append((r.status_code, r.json()))

    threads = [threading.Thread(target=end, args=(t,)) for t in (a_tok, b_tok)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    # Both callers are answered with the one summary...
    assert sorted(code for code, _ in results) == [200, 200]
    assert results[0][1]["id"] == results[1][1]["id"]
    # ...and the room's record holds exactly one ending: one
    # summary row, one ending event.
    assert _db("SELECT COUNT(*) AS n FROM room_summaries WHERE room_id = ?",
               (room["id"],))[0]["n"] == 1
    assert _db("SELECT COUNT(*) AS n FROM room_events WHERE room_id = ? "
               "AND kind = 'system' AND text = 'The room ended.'",
               (room["id"],))[0]["n"] == 1


# ----- 4. account deletion: one shared placeholder -----

def test_two_account_deletions_share_one_placeholder(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    c_tok, c_id = _register(client, "c@example.com")
    _connect(client, b_tok, "c@example.com", c_tok)
    # B writes a capsule to A, and later one to C — each with
    # B's own clone. Each deletion anonymises its capsule's
    # recipient to the placeholder.
    b_clone = _active_clone(client, b_tok, name="B Clone")
    cap_a = _capsule(client, b_tok, b_clone["id"], a_id)
    cap_c = _capsule(client, b_tok, b_clone["id"], c_id)

    gone_a = client.request("DELETE", "/api/auth/me",
                            json={"password": PW}, headers=_h(a_tok))
    assert gone_a.status_code == 200, gone_a.text
    gone_c = client.request("DELETE", "/api/auth/me",
                            json={"password": PW}, headers=_h(c_tok))
    assert gone_c.status_code == 200, gone_c.text

    placeholders = _db("SELECT id FROM users WHERE email LIKE 'deleted-%@deleted.invalid'")
    # Two deletions, ONE placeholder row between them...
    assert len(placeholders) == 1
    placeholder_id = placeholders[0]["id"]
    # ...and both capsules now point at that same row.
    rows = _db("SELECT recipient_id FROM capsules WHERE id IN (?, ?) ORDER BY id",
               (cap_a["id"], cap_c["id"]))
    assert [r["recipient_id"] for r in rows] == [placeholder_id, placeholder_id]
