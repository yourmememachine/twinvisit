"""Phase-5 fix round: what this file pins.

- password-reset failures are counted in the database and gate
  the ISSUANCE of new reset codes (a correct code already issued
  always completes; the request answer stays the generic one);
  a completed reset emails the owner a notice;
- the sign-in step-up refuses to issue a new challenge once the
  account's failed-code count reaches its cap;
- the platform-wide "global" caps on the code-verify routes are
  gone: garbage traffic aimed at them cannot freeze every
  account's sign-up, resend, reset or upload;
- a voice sample must be at least 512 bytes, and a WAV must
  carry at least ~0.4 seconds of audio by its own headers — a
  bare container header no longer activates a clone;
- reading a rate-limit counter never creates a bucket, and
  buckets that prune to empty are dropped;
- security notices also cover a safe-word being set or removed,
  a clone's first activation, and a successful password sign-in;
- the password-confirm throttle reserves its slot atomically,
  so parallel guesses cannot slip past the cap before the first
  failure lands;
- two connection requests crossing in flight get the same 409
  the sequential path gives, never a 500;
- the shared-memory read bound follows the per-clone quota;
- clone deletion tolerates a file cleanup that fails;
- the vault export redacts capsule/check-in recipients who have
  left the circle, and the summary list redacts ended_by the
  same way the export does;
- due check-ins hide recipients who left the circle and clones
  that are no longer active;
- turning share_memory off retires the clone's conversation
  passes;
- check-ins have a per-clone stored-row quota like talks and
  memories do.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import threading
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

PW = "Str0ng!Pass-42"


def _wav_bytes(seconds=1.0, rate=8000):
    """A real PCM WAV: proper fmt/data chunks, `seconds` of
    silence at 16-bit mono. The header-only byte strings the
    older fixtures used are exactly what the minimum-plausibility
    check now refuses, so the fixture builds a genuine file."""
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


def _wrong_code(real):
    return "000000" if real != "000000" else "111111"


# ----- 5. rate-limiter buckets are not created by reads -----

def test_ratelimit_read_of_unknown_key_creates_no_bucket():
    from app import ratelimit
    ratelimit.reset()
    for i in range(50):
        assert ratelimit.hits("probe", f"key-{i}", 60) == 0
    assert ratelimit._hits == {}


def test_ratelimit_bucket_pruned_once_empty():
    from app import ratelimit
    ratelimit.reset()
    ratelimit.note("probe", "k")
    assert ratelimit.hits("probe", "k", 60) == 1
    # A zero-length window puts every recorded hit at or before
    # the cutoff: the bucket prunes to empty and is dropped, so
    # expired counters cannot pile up in the dict forever.
    assert ratelimit.hits("probe", "k", 0) == 0
    assert ("probe", "k") not in ratelimit._hits
    # And the scope still works afterwards.
    assert ratelimit.allow("probe", "k", 2, 60) is True
    assert ratelimit.hits("probe", "k", 60) == 1
