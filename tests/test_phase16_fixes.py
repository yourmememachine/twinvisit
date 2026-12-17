"""Phase-16 fix round: what this file pins.

- a timezone-only capsule patch carries the fall-back fold with
  the wall time it re-reads: a capsule set for the SECOND
  occurrence of a repeated local hour keeps its exact UTC
  instant when only the zone changes, instead of sliding an
  hour earlier to the first occurrence;
- the one-worker startup guard also sees a --workers flag on
  the server command line, not only the environment variables:
  launching with more than one worker refuses to start either
  way, while one worker (or no flag) starts as before.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io

import pytest
from fastapi.testclient import TestClient

PW = "Str0ng!Pass-42"


def _real_wav(seconds=0.5, rate=8000):
    import struct
    data = b"\x00\x00" * int(seconds * rate)
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
            + b"fmt " + struct.pack("<I", 16) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)


WAV = _real_wav()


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


def _pair(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    res = client.post("/api/clones", json={"name": "My Clone"}, headers=_h(a_tok))
    assert res.status_code == 201, res.text
    clone = res.json()
    up = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        files={"file": ("sample.wav", io.BytesIO(WAV), "audio/wav")},
        data={"phrase": clone["consent_phrase"], "recorded_in_browser": "true"},
        headers=_h(a_tok),
    )
    assert up.status_code == 200, up.text
    res = client.post("/api/connections", json={"email": "b@example.com"}, headers=_h(a_tok))
    assert res.status_code == 201, res.text
    done = client.post(f"/api/connections/{res.json()['id']}/accept", headers=_h(b_tok))
    assert done.status_code == 200, done.text
    return a_tok, b_id, clone


# ----- 1. timezone-only patch keeps the fall-back fold -----

def test_zone_only_patch_keeps_second_occurrence_of_repeated_hour(client):
    a_tok, b_id, clone = _pair(client)
    # 01:30 on 2027-11-07 in America/New_York happens twice.
    # The explicit -05:00 offset picks the SECOND occurrence
    # (standard time), 06:30 UTC; the first would be 05:30 UTC.
    res = client.post(f"/api/clones/{clone['id']}/capsules", json={
        "recipient_id": b_id, "text": "For later.",
        "deliver_at": "2027-11-07T01:30:00-05:00",
        "tz_name": "America/New_York",
    }, headers=_h(a_tok))
    assert res.status_code == 201, res.text
    cap = res.json()
    assert cap["deliver_at_utc"] == "2027-11-07 06:30:00"
    # A zone-only patch to an equivalent zone (same offsets, same
    # transition) re-reads the same wall time: the instant must
    # not move. Dropping the fold would slide it to the first
    # occurrence, 05:30 UTC.
    patched = client.patch(f"/api/capsules/{cap['id']}",
                           json={"tz_name": "America/Toronto"}, headers=_h(a_tok))
    assert patched.status_code == 200, patched.text
    assert patched.json()["tz_name"] == "America/Toronto"
    assert patched.json()["deliver_at_utc"] == "2027-11-07 06:30:00"
    # And back again, same zone semantics, still unmoved.
    back = client.patch(f"/api/capsules/{cap['id']}",
                        json={"tz_name": "America/New_York"}, headers=_h(a_tok))
    assert back.status_code == 200, back.text
    assert back.json()["deliver_at_utc"] == "2027-11-07 06:30:00"


# ----- 3. one-worker guard sees the command-line flag -----

def test_one_worker_guard_refuses_workers_flag(monkeypatch):
    from app import main
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("UVICORN_WORKERS", raising=False)
    for argv in (
        ["uvicorn", "app.main:app", "--workers", "2"],
        ["uvicorn", "app.main:app", "--workers=2"],
        ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--workers", "4"],
    ):
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(RuntimeError, match="ONE-WORKER"):
            main._assert_one_worker()


def test_one_worker_guard_allows_one_worker_and_no_flag(monkeypatch):
    from app import main
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("UVICORN_WORKERS", raising=False)
    for argv in (
        ["uvicorn", "app.main:app"],
        ["uvicorn", "app.main:app", "--workers", "1"],
        ["uvicorn", "app.main:app", "--workers=1"],
        # A test runner's own arguments carry no such flag and
        # must never trip the guard.
        ["pytest", "-q", "tests/test_phase16_fixes.py"],
    ):
        monkeypatch.setattr("sys.argv", argv)
        main._assert_one_worker()  # must not raise
