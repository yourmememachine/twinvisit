"""Clone video + cloned voice: owner-only storage, honest
unavailable state, mocked instant providers, cache."""
import io
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PW = "Str0ng!Pass-42"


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


def _register(client, email):
    from app import mailer
    res = client.post("/api/auth/register", json={
        "email": email, "password": PW,
        "display_name": "Alex", "age_confirmed": True})
    code = [m for m in mailer.outbox if m["to"] == email][-1]["code"]
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": code})
    return {"Authorization": f"Bearer {done.json()['token']}"}


@pytest.fixture()
def auth(client):
    return _register(client, "owner@example.com")


@pytest.fixture()
def make_user(client):
    return lambda email: _register(client, email)


from app import voice


def _clone(client, auth):
    r = client.post("/api/clones", json={"name": "Me"}, headers=auth)
    assert r.status_code in (200, 201), r.text
    return r.json()


def test_clone_video_round_trip_and_owner_only(client, auth, make_user):
    clone = _clone(client, auth)
    # Real video bytes: server watermark burn is fail-closed (v131),
    # so fake containers are rightly refused.
    import subprocess, tempfile, os
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "v.mp4")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                        "-i", "color=c=teal:s=320x240:r=10:d=2",
                        "-f", "lavfi", "-i", "sine=frequency=220:d=2",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest", path],
                       check=True, timeout=60)
        webm = open(path, "rb").read()
    r = client.post(
        f"/api/clones/{clone['id']}/clone-video",
        files={"file": ("video.mp4", io.BytesIO(webm), "video/mp4")},
        data={"recorded_in_browser": "true"}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["has_clone_video"] is True
    assert "clone_video_path" not in r.json()
    got = client.get(f"/api/clones/{clone['id']}/clone-video", headers=auth)
    assert got.status_code == 200 and got.content != webm  # watermarked
    other = make_user("other@example.com")
    denied = client.get(f"/api/clones/{clone['id']}/clone-video",
                        headers=other)
    assert denied.status_code in (403, 404)


def test_clone_video_rejects_file_upload_and_junk(client, auth):
    clone = _clone(client, auth)
    webm = b"\x1a\x45\xdf\xa3" + b"\x00" * 20000
    r = client.post(
        f"/api/clones/{clone['id']}/clone-video",
        files={"file": ("video.webm", io.BytesIO(webm), "video/webm")},
        data={"recorded_in_browser": "false"}, headers=auth)
    assert r.status_code == 422
    r = client.post(
        f"/api/clones/{clone['id']}/clone-video",
        files={"file": ("video.webm", io.BytesIO(b"junk" * 5000),
                        "video/webm")},
        data={"recorded_in_browser": "true"}, headers=auth)
    assert r.status_code == 422


def test_voice_reply_unavailable_without_provider(client, auth, monkeypatch):
    monkeypatch.setenv("TWINVISIT_CLONE_FAST", "0")
    for var in ("ELEVENLABS_API_KEY", "TWINVISIT_ELEVENLABS_VOICE_ID",
                "CARTESIA_API_KEY", "TWINVISIT_CARTESIA_VOICE_ID",
                "TWINVISIT_F5_TTS"):
        monkeypatch.delenv(var, raising=False)
    clone = _clone(client, auth)
    r = client.post(f"/api/clones/{clone['id']}/voice-reply",
                    json={"text": "Hello there."}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "unavailable"


def test_voice_reply_mocked_instant_provider_caches(client, auth, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-key")
    monkeypatch.setenv("TWINVISIT_ELEVENLABS_VOICE_ID", "voice123")
    calls = []
    monkeypatch.setattr(voice, "_synth_elevenlabs",
                        lambda text: calls.append(text) or b"MP3DATA")
    clone = _clone(client, auth)
    r = client.post(f"/api/clones/{clone['id']}/voice-reply",
                    json={"text": "Hello there."}, headers=auth)
    assert r.json()["status"] in ("pending", "ready")
    key = r.json()["key"]
    for _ in range(50):
        got = client.get(
            f"/api/clones/{clone['id']}/voice-audio/{key}", headers=auth)
        if got.status_code == 200:
            break
    assert got.status_code == 200 and got.content == b"MP3DATA"
    again = client.post(f"/api/clones/{clone['id']}/voice-reply",
                        json={"text": "Hello there."}, headers=auth)
    assert again.json()["status"] == "ready"
    assert len(calls) == 1  # cache hit, no second synthesis


def test_voice_audio_key_validation(client, auth):
    clone = _clone(client, auth)
    r = client.get(f"/api/clones/{clone['id']}/voice-audio/../../etc",
                   headers=auth)
    assert r.status_code in (404, 422)


def test_memory_match_abstains_on_tie():
    from app.main import _match_qa
    entries = [
        {"id": 1, "question": "family rule", "answer": "Family first always"},
        {"id": 2, "question": "family rule", "answer": "Work first always"},
    ]
    assert _match_qa(entries, "what is the family rule") is None
    entries[1]["answer"] = "Family first always"
    assert _match_qa(entries, "what is the family rule")["id"] == 1


def test_long_talk_120_turns_summary_and_recall(client, auth, monkeypatch):
    from app import brain
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    seen = {}

    def fake_gemini(system, question, **kw):
        seen["system"] = system
        return "I remember. Tell me more."

    monkeypatch.setattr(brain, "_ask_gemini", fake_gemini)
    clone = _clone(client, auth)
    session_id = None
    for i in range(120):
        q = ("My dog is called Biscuit." if i == 0
             else f"Turn {i}: the weather is fine today.")
        body = {"question": q}
        if session_id:
            body["session_id"] = session_id
        r = client.post(f"/api/clones/{clone['id']}/chat",
                        json=body, headers=auth)
        assert r.status_code == 200, r.text
        session_id = r.json()["session_id"]
    r = client.post(f"/api/clones/{clone['id']}/chat",
                    json={"question": "What is my dog called?",
                          "session_id": session_id}, headers=auth)
    assert r.status_code == 200
    # Day-old context: the summary carries turn 0 into the prompt.
    assert "Biscuit" in seen["system"]
    assert "Recent conversation" in seen["system"]


def test_brain_rotates_providers_at_cap(monkeypatch):
    from app import brain
    monkeypatch.setenv("GEMINI_API_KEY", "k1")
    monkeypatch.setenv("GROQ_API_KEY", "k2")
    monkeypatch.setattr(brain, "_ask_gemini",
                        lambda s, q: (_ for _ in ()).throw(RuntimeError("429")))
    monkeypatch.setattr(brain, "_ask_groq", lambda s, q: "Groq answer.")
    assert brain.answer("Me", [], "Why is the sky blue?") == "Groq answer."


def test_voice_audio_range_request(client, auth, monkeypatch):
    """iOS Safari probes media with Range; route must answer 206
    with Content-Range/Accept-Ranges (FileResponse range support)."""
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-key")
    monkeypatch.setenv("TWINVISIT_ELEVENLABS_VOICE_ID", "voice123")
    monkeypatch.setattr(voice, "_synth_elevenlabs", lambda text: b"MP3DATA")
    clone = _clone(client, auth)
    r = client.post(f"/api/clones/{clone['id']}/voice-reply",
                    json={"text": "Range check."}, headers=auth)
    key = r.json()["key"]
    for _ in range(50):
        got = client.get(
            f"/api/clones/{clone['id']}/voice-audio/{key}", headers=auth)
        if got.status_code == 200:
            break
    assert got.status_code == 200
    assert got.headers.get("accept-ranges") == "bytes"
    part = client.get(
        f"/api/clones/{clone['id']}/voice-audio/{key}",
        headers={**auth, "Range": "bytes=0-3"})
    assert part.status_code == 206, part.text
    assert part.content == b"MP3D"
    assert part.headers["content-range"] == "bytes 0-3/7"
