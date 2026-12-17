"""Phase-8 fix round: what this file pins.

- the rate limiter's shared counters are mutated under one
  lock: a thread hammering of note/hits/allow ends with exact
  counts and no error, and a race of attempts against one bucket
  admits exactly the limit, never one more;
- when a code email fails to send, the rollback of the issuance
  event (password-reset and sign-in step-up alike) removes that
  issuance's own event row by id: a second issuance recorded for
  the same account at the very same timestamp keeps its event,
  where deleting by the clock took both;
- a write that loses a race with an account/clone deletion —
  its parent row checked, then deleted before its insert — is
  answered 409 (the foreign-key refusal translated), not 500,
  and patch_clone's empty re-read after such a deletion is the
  404 a missing clone gets;
- the room list reads its page and builds every view on one
  connection inside one transaction (one connection beyond the
  session lookup, however many rooms the page holds), with the
  circle filter unchanged;
- deleting a clone clears voice-note pointers at its sample:
  a note on a surviving clone no longer names the deleted
  clone's id in the memory list or the vault export.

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


def _login(client, email="a@example.com", password=PW):
    return client.post("/api/auth/login", json={"email": email, "password": password})


# ----- 1. the rate limiter under threads -----

def test_limiter_counts_stay_exact_under_a_thread_hammering():
    from app import ratelimit
    ratelimit.reset()
    errors = []

    def hammer(n):
        try:
            for _ in range(n):
                ratelimit.note("hammer", "k")
                ratelimit.hits("hammer", "k", 3600)
                ratelimit.allow("hammer_side", "k", 10 ** 9, 3600)
        except Exception as exc:  # collected, then asserted empty
            errors.append(exc)

    # 16 x 250 writes is 8,000 counter mutations — the write-path
    # sweep (every 128 writes) fires dozens of times while other
    # threads are still inserting, which is exactly the
    # interleaving the lock exists for.
    threads = [threading.Thread(target=hammer, args=(250,)) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    assert ratelimit.hits("hammer", "k", 3600) == 16 * 250


def test_limiter_admits_exactly_the_limit_under_a_race(monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_RACE_MAX", "40")
    from app import ratelimit
    ratelimit.reset()
    barrier = threading.Barrier(120)
    admitted = []

    def attempt():
        barrier.wait(timeout=30)
        if ratelimit.allow("race", "k", 40, 3600):
            admitted.append(1)

    threads = [threading.Thread(target=attempt) for _ in range(120)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    # Check-and-append is one locked step: 120 racers, a limit of
    # 40, and exactly 40 admissions — never 41.
    assert len(admitted) == 40


# ----- 2. code-send rollbacks name their own event row -----

FROZEN = 1_800_000_000.0


def test_reset_send_failure_rolls_back_only_its_own_event(client, monkeypatch):
    _tok, uid = _register(client, "a@example.com")
    from app import mailer
    monkeypatch.setattr(time, "time", lambda: FROZEN)
    # First issuance at the frozen instant: its event row stands.
    first = client.post("/api/auth/password-reset/request",
                        json={"email": "a@example.com"})
    assert first.status_code == 200, first.text
    assert len(_db("SELECT * FROM reset_events WHERE user_id = ? AND kind = 'issued'",
                   (uid,))) == 1
    # The owner used that code (the row is spent and gone), so a
    # second request at the SAME frozen instant issues again —
    # and this time the send fails, so the second issuance is
    # rolled back.
    _db("DELETE FROM password_resets WHERE email = ?", ("a@example.com",))

    def _fail(to, code, purpose):
        raise mailer.MailDeliveryError("simulated send failure")

    monkeypatch.setattr(mailer, "send_code", _fail)
    second = client.post("/api/auth/password-reset/request",
                         json={"email": "a@example.com"})
    assert second.status_code == 200, second.text
    # The failed issuance's own reset row is gone (by id, as
    # before) — and its event row is gone too, while the FIRST
    # issuance's event, recorded at the identical timestamp,
    # survives. Deleting by the clock took both.
    assert _db("SELECT * FROM password_resets WHERE email = ?",
               ("a@example.com",)) == []
    events = _db("SELECT * FROM reset_events WHERE user_id = ? AND kind = 'issued'",
                 (uid,))
    assert len(events) == 1


def test_challenge_send_failure_rolls_back_only_its_own_event(client, monkeypatch):
    _tok, uid = _register(client, "a@example.com")
    from app import mailer, otp
    # Arm the step-up from the database table, at the frozen
    # instant, and switch the resend cooldown off so a second
    # challenge can be issued at that same instant.
    for i in range(25):
        _db("INSERT INTO login_failure_events (email, created_at) VALUES (?, ?)",
            ("a@example.com", FROZEN - i))
    monkeypatch.setattr(otp, "resend_cooldown_seconds", lambda: 0)
    monkeypatch.setattr(time, "time", lambda: FROZEN)
    first = _login(client)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "step_up_required"
    assert len(_db("SELECT * FROM login_challenge_events "
                   "WHERE user_id = ? AND kind = 'issued'", (uid,))) == 1

    def _fail(to, code, purpose):
        raise mailer.MailDeliveryError("simulated send failure")

    monkeypatch.setattr(mailer, "send_code", _fail)
    second = _login(client)
    assert second.status_code == 502, second.text
    # The failed challenge is rolled back — its row and its event
    # — and the FIRST challenge's event, recorded at the identical
    # timestamp, survives.
    assert _db("SELECT * FROM login_challenges WHERE user_id = ?", (uid,)) == []
    events = _db("SELECT * FROM login_challenge_events "
                 "WHERE user_id = ? AND kind = 'issued'", (uid,))
    assert len(events) == 1


# ----- 3. writes that lose a race with a deletion -----

def _delete_clone_rows_out_from_under(clone_id):
    """Remove a clone at the database level, the way a teardown
    committing mid-request would leave the world: children first
    (the foreign keys), then the clone row itself."""
    _db("DELETE FROM consent_events WHERE clone_id = ?", (clone_id,))
    _db("DELETE FROM clones WHERE id = ?", (clone_id,))


def test_talk_insert_racing_a_clone_deletion_answers_409(client, monkeypatch):
    tok, _uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    from app import main
    real_own_clone = main._own_clone

    def _vanishing_own_clone(clone_id, user):
        row = real_own_clone(clone_id, user)
        _delete_clone_rows_out_from_under(clone_id)
        return row

    monkeypatch.setattr(main, "_own_clone", _vanishing_own_clone)
    res = client.post(f"/api/clones/{clone['id']}/talks",
                      json={"text": "hello there"}, headers=_h(tok))
    # The clone stood at the check and was gone by the insert:
    # a clean conflict, not a server error.
    assert res.status_code == 409, res.text


def test_patch_clone_racing_a_clone_deletion_answers_404(client, monkeypatch):
    tok, _uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    from app import main
    real_own_clone = main._own_clone

    def _vanishing_own_clone(clone_id, user):
        row = real_own_clone(clone_id, user)
        _delete_clone_rows_out_from_under(clone_id)
        return row

    monkeypatch.setattr(main, "_own_clone", _vanishing_own_clone)
    res = client.patch(f"/api/clones/{clone['id']}",
                       json={"name": "Renamed"}, headers=_h(tok))
    assert res.status_code == 404, res.text


# ----- 4. the room list reads on one connection -----

def test_room_list_builds_its_page_on_one_connection(client, monkeypatch):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    clone = _active_clone(client, a_tok)
    cid = _connect(client, a_tok, "b@example.com", b_tok)
    for who_tok, other in ((a_tok, b_id), (b_tok, a_id)):
        conf = client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                           json={"other_id": other}, headers=_h(who_tok))
        assert conf.status_code == 200, conf.text
    for _ in range(3):
        made = client.post("/api/rooms",
                           json={"clone_id": clone["id"], "guest_id": b_id},
                           headers=_h(a_tok))
        assert made.status_code == 201, made.text

    from app import db
    real_connect = db.connect
    opened = []

    def _counting_connect(*args, **kwargs):
        opened.append(1)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(db, "connect", _counting_connect)
    res = client.get("/api/rooms", headers=_h(a_tok))
    assert res.status_code == 200, res.text
    rooms = res.json()["rooms"]
    assert len(rooms) == 3
    assert rooms[0]["clone_name"] == clone["name"]
    assert rooms[0]["owner"]["id"] == a_id
    assert rooms[0]["guest"]["id"] == b_id
    # One connection resolves the session; exactly ONE more reads
    # the page and builds all three views. Before, each view
    # opened a connection of its own: 2 + 3.
    assert len(opened) == 2

    # The circle filter is unchanged: once the connection is
    # removed, the guest's list empties while the owner's stands.
    monkeypatch.setattr(db, "connect", real_connect)
    gone = client.request("DELETE", f"/api/connections/{cid}", headers=_h(a_tok))
    assert gone.status_code == 200, gone.text
    assert client.get("/api/rooms", headers=_h(b_tok)).json()["rooms"] == []
    assert len(client.get("/api/rooms", headers=_h(a_tok)).json()["rooms"]) == 3


# ----- 5. voice-note pointers do not outlive the pointed-at clone -----

def test_deleting_a_clone_clears_voice_note_pointers_at_it(client):
    tok, _uid = _register(client, "a@example.com")
    clone_a = _active_clone(client, tok, "Clone A")
    clone_b = _active_clone(client, tok, "Clone B")
    note = client.post(
        f"/api/clones/{clone_a['id']}/memories",
        json={"kind": "voice_note", "voice_sample_clone_id": clone_b["id"]},
        headers=_h(tok),
    )
    assert note.status_code == 201, note.text
    assert note.json()["voice_sample_clone_id"] == clone_b["id"]

    gone = client.request("DELETE", f"/api/clones/{clone_b['id']}",
                          json={"password": PW}, headers=_h(tok))
    assert gone.status_code == 200, gone.text

    memories = client.get(f"/api/clones/{clone_a['id']}/memories",
                          headers=_h(tok)).json()["memories"]
    assert len(memories) == 1
    assert memories[0]["voice_sample_clone_id"] is None

    export = client.post("/api/vault/export", json={"password": PW},
                         headers=_h(tok))
    assert export.status_code == 200, export.text
    payload = export.json()
    assert [c["id"] for c in payload["clones"]] == [clone_a["id"]]
    exported = [m for m in payload["memories"] if m["id"] == note.json()["id"]]
    assert len(exported) == 1
    assert exported[0]["voice_sample_clone_id"] is None
