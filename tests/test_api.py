"""Backend API tests for TwinVisit. Run: .venv/bin/python -m pytest -q"""
import io
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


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


def _register(client, email="sam@example.com", password="Str0ng!Pass-42"):
    res = client.post("/api/auth/register", json={"email": email, "password": password, "display_name": "Sam", "age_confirmed": True})
    assert res.status_code == 201, res.text
    from app import mailer
    code = [m for m in mailer.outbox if m["to"] == email and m["purpose"] == "signup"][-1]["code"]
    done = client.post("/api/auth/register/verify", json={"pending_id": res.json()["pending_id"], "code": code})
    assert done.status_code == 201, done.text
    return done.json()["token"]


# A minimal WAV header: enough for the server's byte sniffing to
# recognise real audio content.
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


def _sample_files(data=WAV_BYTES, name="sample.wav", content_type="audio/wav"):
    return {"file": (name, io.BytesIO(data), content_type)}


def _sample_data(clone):
    return {"phrase": clone["consent_phrase"], "recorded_in_browser": "true"}


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _make_clone(client, token, name="My Clone"):
    res = client.post("/api/clones", json={"name": name, "look": "Ocean Glow"}, headers=_headers(token))
    assert res.status_code == 201, res.text
    return res.json()


def _activate(client, token, clone):
    """Activation happens ONLY through the recorded voice sample:
    the owner reads the clone's consent phrase into the browser
    recorder and uploads it. There is no text-only path."""
    res = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        files=_sample_files(),
        data=_sample_data(clone),
        headers=_headers(token),
    )
    assert res.status_code == 200, res.text
    return res.json()


# ----- auth -----

def test_register_and_me(client):
    token = _register(client)
    res = client.get("/api/auth/me", headers=_headers(token))
    assert res.status_code == 200
    assert res.json()["user"]["email"] == "sam@example.com"


def test_register_duplicate_email_rejected(client):
    _register(client)
    res = client.post("/api/auth/register", json={"email": "sam@example.com", "password": "Str0ng!Pass-42", "age_confirmed": True})
    assert res.status_code == 409


def test_register_short_password_rejected(client):
    res = client.post("/api/auth/register", json={"email": "a@b.com", "password": "short", "age_confirmed": True})
    assert res.status_code == 422


def test_login_wrong_password_rejected(client):
    _register(client)
    res = client.post("/api/auth/login", json={"email": "sam@example.com", "password": "wrongwrong"})
    assert res.status_code == 401


def test_login_ok(client):
    _register(client)
    res = client.post("/api/auth/login", json={"email": "sam@example.com", "password": "Str0ng!Pass-42"})
    assert res.status_code == 200 and res.json()["token"]


def test_unauthenticated_clones_rejected(client):
    assert client.get("/api/clones").status_code == 401


def test_logout_invalidates_token(client):
    token = _register(client)
    assert client.post("/api/auth/logout", headers=_headers(token)).status_code == 200
    assert client.get("/api/clones", headers=_headers(token)).status_code == 401


# ----- clones + consent -----

def test_clone_starts_as_draft_with_consent_phrase(client):
    token = _register(client)
    clone = _make_clone(client, token)
    assert clone["status"] == "draft"
    assert len(clone["consent_phrase"].split()) == 5
    assert clone["has_voice_sample"] is False


def test_consent_text_only_path_does_not_exist(client):
    """Regression: activation used to be possible by POSTing the
    phrase as text — and the phrase is handed to the owner to read
    aloud, so that proved nothing. The endpoint is gone; even the
    exact phrase, submitted as text, leaves the clone a draft."""
    token = _register(client)
    clone = _make_clone(client, token)
    res = client.post(f"/api/clones/{clone['id']}/consent", json={"phrase": clone["consent_phrase"]}, headers=_headers(token))
    assert res.status_code in (404, 405)  # no such route any more
    still = client.get(f"/api/clones/{clone['id']}", headers=_headers(token)).json()
    assert still["status"] == "draft"


def test_consent_sample_wrong_phrase_rejected(client):
    token = _register(client)
    clone = _make_clone(client, token)
    data = {"phrase": "not the phrase at all", "recorded_in_browser": "true"}
    res = client.post(f"/api/clones/{clone['id']}/voice-sample", files=_sample_files(), data=data, headers=_headers(token))
    assert res.status_code == 400
    still = client.get(f"/api/clones/{clone['id']}", headers=_headers(token)).json()
    assert still["status"] == "draft"


def test_consent_sample_activates_case_insensitive(client):
    token = _register(client)
    clone = _make_clone(client, token)
    out = _activate(client, token, {**clone, "consent_phrase": clone["consent_phrase"].upper()})
    assert out["status"] == "active"
    assert out["consent_confirmed_at"]


def test_clone_patch_settings(client):
    token = _register(client)
    clone = _make_clone(client, token)
    res = client.patch(f"/api/clones/{clone['id']}", json={"pitch": 1.4, "speed": 0.8, "look": "Rose Spotlight"}, headers=_headers(token))
    assert res.status_code == 200
    body = res.json()
    assert body["pitch"] == 1.4 and body["speed"] == 0.8 and body["look"] == "Rose Spotlight"


def test_clone_patch_out_of_range_rejected(client):
    token = _register(client)
    clone = _make_clone(client, token)
    res = client.patch(f"/api/clones/{clone['id']}", json={"pitch": 9.0}, headers=_headers(token))
    assert res.status_code == 422


# ----- isolation -----

def test_users_cannot_see_each_others_clones(client):
    t1 = _register(client, "one@example.com")
    t2 = _register(client, "two@example.com")
    clone = _make_clone(client, t1)
    assert client.get("/api/clones", headers=_headers(t2)).json()["clones"] == []
    assert client.get(f"/api/clones/{clone['id']}", headers=_headers(t2)).status_code == 404
    assert client.delete(f"/api/clones/{clone['id']}", headers=_headers(t2)).status_code == 404
    assert client.post(f"/api/clones/{clone['id']}/voice-sample", files=_sample_files(), data=_sample_data(clone), headers=_headers(t2)).status_code == 404


def test_missing_clone_is_404(client):
    token = _register(client)
    assert client.get("/api/clones/9999", headers=_headers(token)).status_code == 404


# ----- voice sample (small, server-stored) -----

def test_voice_sample_upload_and_download(client, tmp_path):
    token = _register(client)
    clone = _make_clone(client, token)
    res = client.post(f"/api/clones/{clone['id']}/voice-sample", files=_sample_files(), data=_sample_data(clone), headers=_headers(token))
    assert res.status_code == 200, res.text
    assert res.json()["has_voice_sample"] is True
    got = client.get(f"/api/clones/{clone['id']}/voice-sample", headers=_headers(token))
    assert got.status_code == 200 and got.content == WAV_BYTES


def test_voice_sample_rejects_non_audio(client):
    token = _register(client)
    clone = _make_clone(client, token)
    files = {"file": ("clip.mp4", io.BytesIO(b"video-bytes"), "video/mp4")}
    res = client.post(f"/api/clones/{clone['id']}/voice-sample", files=files, data=_sample_data(clone), headers=_headers(token))
    assert res.status_code == 422


def test_delete_clone_removes_its_files(client, tmp_path):
    token = _register(client)
    clone = _make_clone(client, token)
    client.post(f"/api/clones/{clone['id']}/voice-sample", files=_sample_files(), data=_sample_data(clone), headers=_headers(token))
    folder = tmp_path / "data" / "uploads" / "user_1" / f"clone_{clone['id']}"
    assert folder.exists() and any(folder.iterdir())
    assert client.request("DELETE", f"/api/clones/{clone['id']}", json={"password": "Str0ng!Pass-42"}, headers=_headers(token)).status_code == 200
    assert not folder.exists()
    assert client.get(f"/api/clones/{clone['id']}", headers=_headers(token)).status_code == 404


# ----- talk lines -----

def test_talk_requires_active_clone(client):
    token = _register(client)
    clone = _make_clone(client, token)
    res = client.post(f"/api/clones/{clone['id']}/talks", json={"text": "hello"}, headers=_headers(token))
    assert res.status_code == 409


def test_talk_create_list_export_delete(client):
    token = _register(client)
    clone = _activate(client, token, _make_clone(client, token))
    r1 = client.post(f"/api/clones/{clone['id']}/talks", json={"text": "Hello from my clone"}, headers=_headers(token))
    assert r1.status_code == 201
    client.post(f"/api/clones/{clone['id']}/talks", json={"text": "Second line"}, headers=_headers(token))
    talks = client.get(f"/api/clones/{clone['id']}/talks", headers=_headers(token)).json()["talks"]
    assert [t["text"] for t in talks] == ["Hello from my clone", "Second line"]
    export = client.get(f"/api/clones/{clone['id']}/talks/export", headers=_headers(token))
    assert export.status_code == 200
    assert "Hello from my clone" in export.text and "Second line" in export.text
    assert "attachment" in export.headers.get("content-disposition", "")
    talk_id = talks[0]["id"]
    assert client.delete(f"/api/talks/{talk_id}", headers=_headers(token)).status_code == 200
    talks = client.get(f"/api/clones/{clone['id']}/talks", headers=_headers(token)).json()["talks"]
    assert [t["text"] for t in talks] == ["Second line"]


def test_talk_isolation(client):
    t1 = _register(client, "one@example.com")
    t2 = _register(client, "two@example.com")
    clone = _activate(client, t1, _make_clone(client, t1))
    talk = client.post(f"/api/clones/{clone['id']}/talks", json={"text": "mine"}, headers=_headers(t1)).json()
    assert client.get(f"/api/clones/{clone['id']}/talks", headers=_headers(t2)).status_code == 404
    assert client.delete(f"/api/talks/{talk['id']}", headers=_headers(t2)).status_code == 404


# ----- frontend smoke -----

def test_frontend_routes_return_200(client):
    for path in ["/", "/index.html", "/app.js", "/style.css", "/health"]:
        res = client.get(path)
        assert res.status_code == 200, path
    home = client.get("/").text
    assert "TwinVisit" in home
    js = client.get("/app.js").text
    for needle in ["getUserMedia", "MediaRecorder", "speechSynthesis", "Pose"]:
        assert needle in js, needle
