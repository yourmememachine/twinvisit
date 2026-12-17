"""Phase-14 fix round: what this file pins.

- session revocation's reference guard states the contract it
  enforces: exactly the 12 characters the session list shows.
  It refused only shorter strings before; a longer one could
  never match (the stored hash's first 12 are compared for
  equality, so it fell through to the same 404), but the guard
  now says what the docstring always promised. The client is
  unaffected — the list only ever hands out 12 characters, and
  the built-in frontend never calls this endpoint at all;
- an expired password-reset row is spent on read. The sign-up
  and sign-in verify flows delete their row once its lifetime
  has passed; the reset row's only lifetime is its code's (a
  fresh request replaces the row wholesale), yet verify left
  an expired row standing for the next request's sweep. The
  user-visible answer for an expired code is unchanged — the
  same generic failure — and the code's life (10 minutes)
  always outlasts the resend cooldown (1 minute), so removing
  the row cannot reopen a window the cooldown held shut;
- a summary whose guest was redacted says so. Capsules and
  check-ins in the vault export carry recipient_redacted when
  their recipient was stripped, so a redacted copy can be told
  apart from one that never named anyone; summaries got the
  same stripping with no marker, in the export and in the
  in-app list. They now carry guest_redacted — present only
  when the redaction actually happened, the capsules'
  precedent exactly.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io

import pytest
from fastapi.testclient import TestClient

PW = "Str0ng!Pass-42"
PW2 = "newpassword456"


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


# ----- 1. revocation wants exactly the listed reference -----

def test_revoke_session_overlong_reference_does_not_revoke(client):
    tok, _uid = _register(client, "a@example.com")
    other = client.post("/api/auth/login", json={
        "email": "a@example.com", "password": PW})
    assert other.status_code == 200, other.text
    sessions = client.get("/api/auth/sessions", headers=_h(tok)).json()["sessions"]
    assert len(sessions) == 2
    target = [s for s in sessions if not s["current"]][0]
    full = target["id"]
    assert len(full) == 12
    # The full reference plus one more character — it shares
    # the listed 12, but it is not the reference the list
    # showed: refused, and the session survives.
    res = client.delete(f"/api/auth/sessions/{full}x", headers=_h(tok))
    assert res.status_code == 404, res.text
    assert len(client.get("/api/auth/sessions", headers=_h(tok)).json()["sessions"]) == 2
    # A short prefix is still refused (also pinned in Phase-6).
    res = client.delete(f"/api/auth/sessions/{full[:8]}", headers=_h(tok))
    assert res.status_code == 404, res.text
    assert len(client.get("/api/auth/sessions", headers=_h(tok)).json()["sessions"]) == 2
    # The exact 12 characters still revoke.
    res = client.delete(f"/api/auth/sessions/{full}", headers=_h(tok))
    assert res.status_code == 200, res.text
    remaining = client.get("/api/auth/sessions", headers=_h(tok)).json()["sessions"]
    assert [s["id"] for s in remaining] == [s["id"] for s in sessions if s["current"]]


# ----- 2. an expired reset row is spent on read -----

def test_expired_reset_code_answers_the_same_and_spends_the_row(client):
    _register(client, "sam@example.com")
    res = client.post("/api/auth/password-reset/request", json={"email": "sam@example.com"})
    assert res.status_code == 200, res.text
    real = _code_for("sam@example.com", "reset")
    assert len(_db("SELECT * FROM password_resets WHERE email = ?",
                   ("sam@example.com",))) == 1
    _db("UPDATE password_resets SET code_expires_at = 0 WHERE email = ?",
        ("sam@example.com",))
    out = client.post("/api/auth/password-reset/verify", json={
        "email": "sam@example.com", "code": real, "new_password": PW2})
    # The answer is exactly what an expired code always got.
    assert out.status_code == 400, out.text
    assert out.json() == {"detail": "That code is wrong or has expired."}
    # And the dead row is gone — spent by the read, not left
    # standing for the next request's sweep.
    assert _db("SELECT * FROM password_resets WHERE email = ?",
               ("sam@example.com",)) == []
    # The password was not touched by the failed attempt.
    assert client.post("/api/auth/login", json={
        "email": "sam@example.com", "password": PW}).status_code == 200


def test_wrong_code_on_a_live_reset_row_keeps_the_row(client):
    _register(client, "sam@example.com")
    client.post("/api/auth/password-reset/request", json={"email": "sam@example.com"})
    real = _code_for("sam@example.com", "reset")
    wrong = "000000" if real != "000000" else "111111"
    out = client.post("/api/auth/password-reset/verify", json={
        "email": "sam@example.com", "code": wrong, "new_password": PW2})
    assert out.status_code == 400, out.text
    # Only an EXPIRED row is spent on read: a live row survives
    # a wrong try (its remaining tries are the owner's to use),
    # exactly as before.
    assert len(_db("SELECT * FROM password_resets WHERE email = ?",
                   ("sam@example.com",))) == 1


# ----- 3. a redacted summary is marked as redacted -----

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


def _pair_with_summary(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    clone = _active_clone(client, a_tok)
    _connect(client, a_tok, "b@example.com", b_tok)
    # A finished call between the owner and the guest, ended
    # by the guest — so guest_id and ended_by both name them.
    _db("INSERT INTO rooms (owner_id, guest_id, clone_id, status) VALUES (?, ?, ?, 'ended')",
        (a_id, b_id, clone["id"]))
    room_id = _db("SELECT id FROM rooms")[0]["id"]
    _db("INSERT INTO room_summaries (room_id, owner_id, guest_id, clone_id, ended_by) "
        "VALUES (?, ?, ?, ?, ?)", (room_id, a_id, b_id, clone["id"], b_id))
    return a_tok, a_id, b_id


def _drop_connection(client, tok):
    circle = client.get("/api/connections", headers=_h(tok)).json()["circle"]
    assert len(circle) == 1
    res = client.delete(f"/api/connections/{circle[0]['id']}", headers=_h(tok))
    assert res.status_code == 200, res.text


def test_summary_list_marks_a_redacted_guest(client):
    a_tok, a_id, b_id = _pair_with_summary(client)

    def _summary():
        out = client.get("/api/room-summaries", headers=_h(a_tok))
        assert out.status_code == 200, out.text
        return out.json()["summaries"][0]

    # Still in the circle: nothing redacted, and no marker —
    # the field is present only when the redaction happened,
    # the capsules' precedent.
    item = _summary()
    assert item["guest_id"] == b_id and item["ended_by"] == b_id
    assert "guest_redacted" not in item
    # The guest leaves: their id is stripped from every field
    # that carried it, and the entry now says it was redacted.
    _drop_connection(client, a_tok)
    item = _summary()
    assert item["guest_id"] is None
    assert item["guest_name"] == "Former connection"
    assert item["ended_by"] is None
    assert item["guest_redacted"] is True


def test_vault_export_marks_a_redacted_summary(client):
    a_tok, a_id, b_id = _pair_with_summary(client)

    def _exported():
        res = client.post("/api/vault/export", json={"password": PW}, headers=_h(a_tok))
        assert res.status_code == 200, res.text
        return res.json()["room_summaries"][0]

    # Still in the circle: the exported copy is whole, unmarked.
    exported = _exported()
    assert exported["guest_id"] == b_id and exported["ended_by"] == b_id
    assert "guest_redacted" not in exported
    # The guest leaves: the exported copy is redacted AND
    # marked, like the export's capsules and check-ins.
    _drop_connection(client, a_tok)
    exported = _exported()
    assert exported["guest_id"] is None
    assert exported["ended_by"] is None
    assert exported["guest_redacted"] is True
    # The stored row was never touched by either redaction.
    row = _db("SELECT guest_id, ended_by FROM room_summaries")[0]
    assert row["guest_id"] == b_id and row["ended_by"] == b_id
