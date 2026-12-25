"""Hardening tests for TwinVisit: abuse controls, recorded-
attestation samples, content sniffing, session expiry, data rights,
and safe rendering. Run with the rest of the suite:
.venv/bin/python -m pytest -q"""
import io
import re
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
XSS = "<script>alert('xss')</script>"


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


def _register(client, email="sam@example.com", password="Str0ng!Pass-42", **extra):
    body = {"email": email, "password": password, "display_name": "Sam", "age_confirmed": True}
    body.update(extra)
    res = client.post("/api/auth/register", json=body)
    assert res.status_code == 201, res.text
    from app import mailer
    code = [m for m in mailer.outbox if m["to"] == email and m["purpose"] == "signup"][-1]["code"]
    done = client.post("/api/auth/register/verify", json={"pending_id": res.json()["pending_id"], "code": code})
    assert done.status_code == 201, done.text
    return done.json()["token"]


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _make_clone(client, token, name="My Clone"):
    res = client.post("/api/clones", json={"name": name, "look": "Ocean Glow"}, headers=_headers(token))
    assert res.status_code == 201, res.text
    return res.json()


def _upload(client, token, clone, data=WAV_BYTES, name="sample.wav", ctype="audio/wav",
            phrase=None, recorded="true"):
    files = {"file": (name, io.BytesIO(data), ctype)}
    form = {"phrase": clone["consent_phrase"] if phrase is None else phrase,
            "recorded_in_browser": recorded}
    return client.post(f"/api/clones/{clone['id']}/voice-sample", files=files, data=form,
                       headers=_headers(token))


# ----- age gate -----

def test_register_requires_age_confirmation(client):
    res = client.post("/api/auth/register", json={"email": "kid@example.com", "password": "Str0ng!Pass-42"})
    assert res.status_code == 422
    res = client.post("/api/auth/register", json={
        "email": "kid@example.com", "password": "Str0ng!Pass-42", "age_confirmed": False})
    assert res.status_code == 422


# ----- password + session hardening -----

def test_password_hash_uses_at_least_600k_rounds(client):
    _register(client)
    from app import db
    conn = db.connect()
    try:
        row = conn.execute("SELECT password_hash FROM users WHERE email = 'sam@example.com'").fetchone()
    finally:
        conn.close()
    rounds = int(row["password_hash"].split("$")[0])
    assert rounds >= 600_000


def test_session_has_expiry_in_future(client):
    _register(client)
    from app import db
    conn = db.connect()
    try:
        row = conn.execute("SELECT created_at, expires_at FROM sessions").fetchone()
    finally:
        conn.close()
    assert row["expires_at"] and row["expires_at"] > row["created_at"]


def test_expired_token_is_rejected(client):
    token = _register(client)
    from app import db
    conn = db.connect()
    try:
        conn.execute("UPDATE sessions SET expires_at = '2000-01-01 00:00:00'")
        conn.commit()
    finally:
        conn.close()
    assert client.get("/api/auth/me", headers=_headers(token)).status_code == 401


# ----- recorded-attestation voice sample -----

def test_sample_rejected_when_not_recorded_in_browser(client):
    token = _register(client)
    clone = _make_clone(client, token)
    res = _upload(client, token, clone, recorded="false")
    assert res.status_code == 422
    still = client.get(f"/api/clones/{clone['id']}", headers=_headers(token)).json()
    assert still["status"] == "draft" and still["has_voice_sample"] is False


def test_sample_with_wrong_phrase_rejected_and_stays_draft(client):
    token = _register(client)
    clone = _make_clone(client, token)
    res = _upload(client, token, clone, phrase="a completely different phrase")
    assert res.status_code == 400
    still = client.get(f"/api/clones/{clone['id']}", headers=_headers(token)).json()
    assert still["status"] == "draft" and still["has_voice_sample"] is False


def test_consent_phrase_sample_activates_clone(client):
    token = _register(client)
    clone = _make_clone(client, token)
    res = _upload(client, token, clone)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "active" and body["has_voice_sample"] is True
    assert body["consent_confirmed_at"]


# ----- content sniffing + streaming cap -----

def test_spoofed_mime_is_rejected(client):
    token = _register(client)
    clone = _make_clone(client, token)
    res = _upload(client, token, clone, data=b"this is plain text, not audio",
                  name="sample.mp3", ctype="audio/mpeg")
    assert res.status_code == 422


def test_sniffed_type_wins_over_client_filename(client, tmp_path):
    token = _register(client)
    clone = _make_clone(client, token)
    res = _upload(client, token, clone, name="sample.mp4", ctype="video/mp4")
    assert res.status_code == 200, res.text
    folder = tmp_path / "data" / "uploads" / "user_1" / f"clone_{clone['id']}"
    stored = list(folder.iterdir())
    assert len(stored) == 1 and stored[0].name == "sample.wav"  # server-generated, sniffed suffix
    got = client.get(f"/api/clones/{clone['id']}/voice-sample", headers=_headers(token))
    assert got.status_code == 200
    assert got.headers["content-disposition"].startswith("attachment")
    assert "sample.wav" in got.headers["content-disposition"]
    assert got.headers["x-content-type-options"] == "nosniff"


def test_oversize_sample_rejected(client):
    token = _register(client)
    clone = _make_clone(client, token)
    big = WAV_BYTES + b"\x00" * (5 * 1024 * 1024)
    res = _upload(client, token, clone, data=big)
    assert res.status_code == 413


# ----- rate limits + quotas -----

def test_register_rate_limit_hits(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_REGISTER_MAX", "3")
    for i in range(3):
        _register(client, f"user{i}@example.com")
    res = client.post("/api/auth/register", json={
        "email": "user3@example.com", "password": "Str0ng!Pass-42", "age_confirmed": True})
    assert res.status_code == 429


def test_login_rate_limit_per_account_hits(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_LOGIN_ACCOUNT_MAX", "3")
    _register(client)
    for _ in range(3):
        res = client.post("/api/auth/login", json={"email": "sam@example.com", "password": "wrongwrong"})
        assert res.status_code == 401
    res = client.post("/api/auth/login", json={"email": "sam@example.com", "password": "wrongwrong"})
    assert res.status_code == 429


def test_clone_count_quota(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_MAX_CLONES_PER_USER", "2")
    token = _register(client)
    _make_clone(client, token, "One")
    _make_clone(client, token, "Two")
    res = client.post("/api/clones", json={"name": "Three"}, headers=_headers(token))
    assert res.status_code == 409


def test_sample_bytes_quota(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_MAX_SAMPLE_BYTES_PER_USER", "10")
    token = _register(client)
    clone = _make_clone(client, token)
    res = _upload(client, token, clone)
    assert res.status_code == 413


# ----- data rights: account deletion -----

def test_account_deletion_removes_rows_and_files(client, tmp_path):
    token = _register(client)
    clone = _make_clone(client, token)
    assert _upload(client, token, clone).status_code == 200
    folder = tmp_path / "data" / "uploads" / "user_1"
    assert folder.exists() and any(folder.rglob("*"))
    res = client.request("DELETE", "/api/auth/me", json={"password": "Str0ng!Pass-42"}, headers=_headers(token))
    assert res.status_code == 200
    assert not folder.exists()
    assert client.get("/api/auth/me", headers=_headers(token)).status_code == 401
    res = client.post("/api/auth/login", json={"email": "sam@example.com", "password": "Str0ng!Pass-42"})
    assert res.status_code == 401


# ----- safe rendering of user text -----

def test_xss_payload_stored_and_returned_as_plain_data(client):
    token = _register(client)
    clone = _make_clone(client, token, name=XSS)
    assert clone["name"] == XSS  # stored verbatim; safety comes from rendering, not mangling
    assert _upload(client, token, clone).status_code == 200
    talk = client.post(f"/api/clones/{clone['id']}/talks", json={"text": XSS}, headers=_headers(token))
    assert talk.status_code == 201 and talk.json()["text"] == XSS
    export = client.get(f"/api/clones/{clone['id']}/talks/export", headers=_headers(token))
    assert export.status_code == 200
    # The filename is built from the numeric id only: no payload, no
    # quotes or CR/LF can reach the header.
    disposition = export.headers["content-disposition"]
    assert disposition == f'attachment; filename="clone-{clone["id"]}-talks.txt"'
    assert "\r" not in disposition and "\n" not in disposition and "script" not in disposition


def test_frontend_renders_user_text_with_textcontent_only():
    js = (Path(__file__).parent.parent / "static" / "app.js").read_text(encoding="utf8")
    assert "textContent" in js
    literal = r"""\s*(?:(?:'[^'\n]*'|"[^"\n]*")\s*\+?\s*)+;"""
    for match in re.finditer(r"innerHTML\s*\+?=", js):
        assert re.match(literal, js[match.end():]), js[match.start():match.start() + 120]
    assert "insertAdjacentHTML" not in js and "outerHTML" not in js
    assert not re.search(r"innerHTML\s*\+?=\s*`", js)  # no interpolated markup
    # the Safari camera help overlay is the only markup writer
    assert len(re.findall(r"innerHTML\s*\+?=\s*[^\s;\"']|innerHTML\s*\+?=\s*['\"][^'\"]", js)) == 1


# ----- headers, pinned library, honest copy -----

def test_security_headers_present(client):
    res = client.get("/")
    assert res.status_code == 200
    assert res.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'self'" in res.headers["content-security-policy"]
    # The pose library is vendored and self-hosted: no third-party
    # host appears anywhere in the policy.
    assert "cdn.jsdelivr.net" not in res.headers["content-security-policy"]
    assert "https://" not in res.headers["content-security-policy"]
    assert res.headers["strict-transport-security"].startswith("max-age=")


def test_frontend_real_device_and_privacy_features(client):
    home = client.get("/").text
    assert "/vendor/mediapipe-pose/pose.js" in home  # vendored, self-hosted
    assert "cdn.jsdelivr.net" not in home  # no third-party script host
    assert 'integrity="sha384-' in home  # with SRI
    assert 'id="auth-age"' in home  # age gate control
    assert 'id="voice-file"' not in home  # no arbitrary file upload path
    assert "Privacy notice" in home
    assert "not your own cloned voice" in home  # honest device-voice copy
    js = client.get("/app.js").text
    for needle in ["isTypeSupported", "voiceschanged", "captureStream", "recorded_in_browser"]:
        assert needle in js, needle
