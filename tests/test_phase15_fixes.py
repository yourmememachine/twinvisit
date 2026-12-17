"""Phase-15 fix round: what this file pins.

- the sign-in step-up's issuance check and its writes are one
  serial step under the write lock: two parallel issuances for
  one account cannot both pass the cooldown/cap check against
  the same pre-write counts and each send a code. The password
  reset request opens the same way, so its shape is the
  transaction's guarantee rather than an accident of the
  cleanup sweep happening to write first;
- a voice sample is stored against the clone as it stands at
  the store, not as it stood when the upload began streaming:
  a clone deleted in between is answered 404 and leaves no
  file behind, instead of an orphan sample and a foreign-key
  failure at the consent ledger;
- the capsule inbox records delivery under the write lock it
  read under: a capsule deleted in the gap cannot turn the
  whole inbox fetch into a conflict, and a capsule is only
  ever reported delivered with its delivery row recorded;
- the vault export reads one snapshot: a write landing while
  the export is being assembled does not appear half-in.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import sqlite3
import threading
import time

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
    racing request in these tests."""
    from app import db
    attempt = sqlite3.connect(str(db.db_path()), timeout=1)
    try:
        attempt.execute(sql, params)
        attempt.commit()
        outcome["landed"] = True
    except sqlite3.OperationalError:
        outcome["blocked"] = True
    finally:
        attempt.close()


class _CountingHookConn:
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
        db.connect = lambda: _CountingHookConn(real_connect(), needle, target, hook, shared)
        return self

    def __exit__(self, *exc):
        self._db.connect = self._real_connect
        return False


# ----- 1. auth issuance is one serial step -----

def test_login_challenge_parallel_issuance_sends_one_code(client, monkeypatch):
    _tok, uid = _register(client, "a@example.com")
    from app import main, mailer
    real_counts = main._login_challenge_counts

    def slow_counts(conn, user_id, now):
        # Widen the gap between the check and the writes: on
        # the deferred opening both issuances read the same
        # empty counts here and both go on to send a code.
        counts = real_counts(conn, user_id, now)
        time.sleep(0.3)
        return counts

    monkeypatch.setattr(main, "_login_challenge_counts", slow_counts)
    start = threading.Barrier(2)
    results = []

    def issue():
        start.wait(timeout=15)
        try:
            out = main._start_login_challenge({"id": uid}, "a@example.com", time.time())
            results.append(("issued", out["status"]))
        except Exception as exc:  # HTTPException carries the status
            results.append(("refused", getattr(exc, "status_code", repr(exc))))

    threads = [threading.Thread(target=issue) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # One issuance wins; the other meets the cooldown the
    # winner just recorded — the same answer two sequential
    # requests would get, never two codes.
    assert sorted(results) == [("issued", "step_up_required"), ("refused", 429)], results
    rows = _db("SELECT * FROM login_challenge_events WHERE kind = 'issued'")
    assert len(rows) == 1
    codes = [m for m in mailer.outbox if m["purpose"] == "login"]
    assert len(codes) == 1
    assert len(_db("SELECT * FROM login_challenges")) == 1


def test_password_reset_parallel_requests_issue_one_code(client):
    _register(client, "a@example.com")
    from app import main, mailer
    start = threading.Barrier(2)
    results = []

    def ask():
        start.wait(timeout=15)
        with TestClient(main.app, raise_server_exceptions=False) as c:
            res = c.post("/api/auth/password-reset/request",
                         json={"email": "a@example.com"})
            results.append(res.status_code)

    threads = [threading.Thread(target=ask) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # The generic answer either way — and exactly one code
    # issued: the second request meets the first's cooldown.
    assert results == [200, 200], results
    rows = _db("SELECT * FROM reset_events WHERE kind = 'issued'")
    assert len(rows) == 1
    codes = [m for m in mailer.outbox if m["purpose"] == "reset"]
    assert len(codes) == 1
    assert len(_db("SELECT * FROM password_resets")) == 1


# ----- 2. the sample store judges the clone as it stands -----

def test_store_voice_sample_refuses_a_clone_deleted_mid_upload(client):
    tok, uid = _register(client, "a@example.com")
    clone = _clone(client, tok)
    from app import db, main
    from fastapi import HTTPException
    # The snapshot the endpoint took before streaming began.
    stale = main._own_clone(clone["id"], {"id": uid})
    # The clone is deleted while the upload streams.
    res = client.request("DELETE", f"/api/clones/{clone['id']}",
                         json={"password": PW}, headers=_h(tok))
    assert res.status_code == 200, res.text
    folder = db.data_dir() / "uploads" / f"user_{uid}" / f"clone_{clone['id']}"
    with pytest.raises(HTTPException) as caught:
        main._store_voice_sample(stale, {"id": uid}, "test", WAV, ".wav")
    # The missing clone's own answer — not a foreign-key
    # failure at the consent ledger — and nothing left behind:
    # no recreated folder, no orphan sample, no ledger row.
    assert caught.value.status_code == 404
    assert not folder.exists()
    assert _db("SELECT * FROM consent_events WHERE clone_id = ?",
               (clone["id"],)) == []


# ----- 3. inbox delivery cannot race a deletion -----

def test_capsule_inbox_delivery_cannot_race_a_deletion(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    res = client.post(f"/api/clones/{clone['id']}/capsules", json={
        "recipient_id": b_id, "text": "For later.",
        "deliver_at": "2030-06-15T09:00", "tz_offset_minutes": 0},
        headers=_h(a_tok))
    assert res.status_code == 201, res.text
    capsule_id = res.json()["id"]
    # Its time has arrived (backdated: creation rightly
    # refuses a delivery time in the past).
    _db("UPDATE capsules SET deliver_at_utc = '2000-01-01 00:00:00' WHERE id = ?",
        (capsule_id,))
    outcome = {}

    def attempt_delete():
        # The owner deletes the capsule in the gap between the
        # inbox's read and its delivery insert.
        _raw_attempt("DELETE FROM capsules WHERE id = ?", (capsule_id,), outcome)

    with _hook_db_connect_nth("FROM capsules c", 1, attempt_delete):
        inbox = client.get("/api/capsules/inbox", headers=_h(b_tok))
    # The deletion is turned away until the delivery is
    # recorded; the fetch answers normally and the capsule it
    # reports delivered has its delivery row.
    assert inbox.status_code == 200, inbox.text
    assert outcome.get("blocked") is True
    assert "landed" not in outcome
    items = inbox.json()["capsules"]
    assert [i["id"] for i in items] == [capsule_id]
    assert items[0]["delivered"] is True
    rows = _db("SELECT * FROM capsule_deliveries WHERE capsule_id = ? AND user_id = ?",
               (capsule_id, b_id))
    assert len(rows) == 1
    assert len(_db("SELECT * FROM capsules WHERE id = ?", (capsule_id,))) == 1


# ----- 4. the vault export is one snapshot -----

def test_vault_export_does_not_tear_under_a_concurrent_write(client):
    tok, uid = _register(client, "a@example.com")
    clone = _active_clone(client, tok)
    outcome = {}

    def write_mid_export():
        # A talk line lands after the export has read the
        # clones but before it reads the talks.
        _raw_attempt(
            "INSERT INTO talks (clone_id, user_id, text) VALUES (?, ?, ?)",
            (clone["id"], uid, "landed mid-export"), outcome)

    with _hook_db_connect_nth("FROM clones WHERE user_id", 1, write_mid_export):
        res = client.post("/api/vault/export", json={"password": PW}, headers=_h(tok))
    assert res.status_code == 200, res.text
    # The write itself was never blocked — WAL readers do not
    # stop writers — but the export is one moment: the line
    # that landed mid-export is not half-in it.
    assert outcome.get("landed") is True
    payload = res.json()
    assert [t["text"] for t in payload["talks"]] == []
    assert len(_db("SELECT * FROM talks WHERE text = 'landed mid-export'")) == 1
