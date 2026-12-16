"""Minor-fix round checks: honest consent wording, secure deletion
with WAL checkpointing, the one-worker startup guard, and the
documented registration/login security trade-offs.
Run with the rest of the suite: .venv/bin/python -m pytest -q"""
import io
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
def _real_wav(seconds=0.5, rate=8000):
    """A real, minimal PCM WAV (silence) — uploads now enforce a
    minimum size and, for WAV, a minimum duration, so the old
    header-only stub bytes no longer pass as a voice sample."""
    import struct
    data = b"\x00\x00" * int(seconds * rate)
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
            + b"fmt " + struct.pack("<I", 16) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)


WAV_BYTES = _real_wav()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("UVICORN_WORKERS", raising=False)
    from app import db, mailer, ratelimit
    ratelimit.reset()
    mailer.outbox.clear()
    db.init_db()
    from app.main import app
    with TestClient(app) as c:
        yield c


def _register(client, email="sam@example.com", password="Str0ng!Pass-42"):
    res = client.post("/api/auth/register", json={
        "email": email, "password": password, "display_name": "Sam", "age_confirmed": True})
    assert res.status_code == 201, res.text
    from app import mailer
    code = [m for m in mailer.outbox if m["to"] == email and m["purpose"] == "signup"][-1]["code"]
    done = client.post("/api/auth/register/verify", json={"pending_id": res.json()["pending_id"], "code": code})
    assert done.status_code == 201, done.text
    return done.json()["token"]


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _make_active_clone_with_talk(client, token, name, talk_text):
    res = client.post("/api/clones", json={"name": name, "look": "Ocean Glow"},
                      headers=_headers(token))
    assert res.status_code == 201, res.text
    clone = res.json()
    files = {"file": ("sample.wav", io.BytesIO(WAV_BYTES), "audio/wav")}
    form = {"phrase": clone["consent_phrase"], "recorded_in_browser": "true"}
    res = client.post(f"/api/clones/{clone['id']}/voice-sample", files=files, data=form,
                      headers=_headers(token))
    assert res.status_code == 200, res.text
    res = client.post(f"/api/clones/{clone['id']}/talks", json={"text": talk_text},
                      headers=_headers(token))
    assert res.status_code == 201, res.text
    return clone


def _raw_db_bytes(tmp_path):
    data = tmp_path / "data"
    blob = b""
    for suffix in ("clonemelive.db", "clonemelive.db-wal"):
        path = data / suffix
        if path.exists():
            blob += path.read_bytes()
    return blob


# ----- item 2: secure_delete + WAL checkpoint after deletion -----

def test_secure_delete_pragma_is_on():
    from app import db
    conn = db.connect()
    try:
        value = conn.execute("PRAGMA secure_delete").fetchone()[0]
    finally:
        conn.close()
    assert value == 1


def test_deleted_account_data_not_in_db_or_wal(client, tmp_path):
    token = _register(client, email="gone-marker@example.com")
    _make_active_clone_with_talk(client, token, "GoneMarkerClone", "gone marker talk line")
    # The markers really are in the database before deletion.
    before = _raw_db_bytes(tmp_path)
    assert b"gone-marker@example.com" in before
    assert b"GoneMarkerClone" in before

    res = client.request("DELETE", "/api/auth/me", json={"password": "Str0ng!Pass-42"}, headers=_headers(token))
    assert res.status_code == 200

    after = _raw_db_bytes(tmp_path)
    assert b"gone-marker@example.com" not in after
    assert b"GoneMarkerClone" not in after
    assert b"gone marker talk line" not in after
    wal = tmp_path / "data" / "clonemelive.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0  # checkpoint truncated it


def test_deleted_clone_data_not_in_db_or_wal(client, tmp_path):
    token = _register(client)
    clone = _make_active_clone_with_talk(client, token, "VanishCloneName", "vanish talk text")
    assert b"VanishCloneName" in _raw_db_bytes(tmp_path)

    res = client.request("DELETE", f"/api/clones/{clone['id']}", json={"password": "Str0ng!Pass-42"}, headers=_headers(token))
    assert res.status_code == 200

    after = _raw_db_bytes(tmp_path)
    assert b"VanishCloneName" not in after
    assert b"vanish talk text" not in after
    # The account itself survives a clone deletion.
    assert client.get("/api/auth/me", headers=_headers(token)).status_code == 200


# ----- item 3: one-worker startup guard -----

def test_one_worker_guard_states_assumption(caplog):
    from app import main
    with caplog.at_level("WARNING", logger="twinvisit"):
        main._assert_one_worker()
    assert "ONE-WORKER" in caplog.text and "one server worker" in main.ONE_WORKER_NOTICE


def test_one_worker_guard_refuses_multi_worker(monkeypatch):
    from app import main
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    with pytest.raises(RuntimeError, match="ONE-WORKER"):
        main._assert_one_worker()
    monkeypatch.delenv("WEB_CONCURRENCY")
    monkeypatch.setenv("UVICORN_WORKERS", "4")
    with pytest.raises(RuntimeError, match="ONE-WORKER"):
        main._assert_one_worker()
    monkeypatch.setenv("UVICORN_WORKERS", "1")
    main._assert_one_worker()  # exactly one is fine


# ----- items 1, 4, 5: wording pinned in the shipped docs and UI -----

def _read(rel):
    return (ROOT / rel).read_text()


def _flat(rel):
    """Doc text with line wraps and markdown emphasis collapsed, so
    wording checks match the words, not the wrapping."""
    import re
    return re.sub(r"\s+", " ", _read(rel).replace("*", ""))


def test_consent_wording_is_recorded_attestation_not_verification():
    for rel in ("PRIVACY.md", "README.md", "static/index.html"):
        text = _flat(rel)
        assert "recorded attestation" in text, rel
        assert "not a voice verification" in text, rel
    # The carried-forward hard gate is written down where samples live.
    for rel in ("PRIVACY.md", "README.md", "static/index.html"):
        text = _flat(rel)
        assert "voice verification" in text and "hard gate" in text, rel
        assert "before" in text, rel
    # No shipped surface may claim the server verifies the voice.
    for rel in ("PRIVACY.md", "README.md", "DEPLOY.md", "static/index.html",
                "static/app.js", "app/main.py"):
        text = _flat(rel)
        for banned_claim in ("bound to the voice", "consent-bound",
                             "is you reading that clone's exact",
                             "can only clone themselves",
                             "Only you can clone you"):
            assert banned_claim not in text, (rel, banned_claim)


def test_registration_enumeration_tradeoff_documented():
    for rel in ("README.md", "PRIVACY.md"):
        text = _flat(rel)
        assert "409" in text, rel
        assert "enumeration" in text.lower(), rel
        assert "accepted" in text.lower(), rel
    readme = _flat("README.md")
    assert "generic" in readme and "timing" in readme  # login side of the trade-off


def test_login_cpu_backstop_documented():
    readme = _flat("README.md")
    assert "3,000 login attempts per 15 minutes" in readme
    assert "600,000 rounds" in readme
    deploy = _flat("DEPLOY.md")
    assert "3,000" in deploy and "CPU" in deploy
