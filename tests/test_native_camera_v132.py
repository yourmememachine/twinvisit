"""v132: iPhone InvalidStateError — sync plain first attempt +
native Camera capture fallback into the same clone flow."""
import io
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
JS = (ROOT / "static/app.js").read_text()
HTML = (ROOT / "static/index.html").read_text()
PW = "Str0ng!Pass-42"


def test_plain_attempt_synchronous_in_tap_before_audiocontext():
    handler = JS.split('$("consent-rec-btn").addEventListener')[1]
    plain = handler.index(
        "plainMediaPromise({ video: true, audio: true })")
    # No await / AudioContext / delay before the plain attempt.
    before = re.sub(r"/\*.*?\*/", "", handler[:plain], flags=re.S)
    before = before.replace('("click", async () => {', "")
    assert "await" not in before
    assert "AudioContext" not in before
    assert "setTimeout" not in before
    # Audio session setup happens only after camera acquired.
    assert handler.index("window.AudioContext") > plain
    # Recovery retries only after plain failure.
    assert handler.index("forceReleaseAndAcquire") > plain
    assert "plain-first" in JS  # logged in acquireMedia (v134)


def test_native_fallback_ui():
    assert 'id="native-camera-btn"' in HTML
    assert "Use iPhone Camera instead" in HTML
    assert 'accept="video/*" capture="user"' in HTML
    assert 'accept="audio/*" capture' in HTML
    assert "showNativeCaptureFallback()" in JS
    assert "acceptNativeCapture" in JS
    assert "primeSpeechUnlessRecording" in JS
    assert "#consent-rec-btn, #create-finish" in JS
    assert '"stored_clone_video"' in JS


def test_shell_132():
    assert "SHELL_VERSION = 135" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 135" in JS
    assert "twinvisit-shell-v135" in (ROOT / "static/sw.js").read_text()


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


def _auth(client):
    from app import mailer
    email = "native@example.com"
    res = client.post("/api/auth/register", json={
        "email": email, "password": PW,
        "display_name": "Alex", "age_confirmed": True})
    code = [m for m in mailer.outbox if m["to"] == email][-1]["code"]
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": code})
    return {"Authorization": f"Bearer {done.json()['token']}"}


def _native_mov(tmp_path):
    """Real iPhone-style MOV: colour video + loud sine voice."""
    out = tmp_path / "native.mov"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", "color=c=teal:s=360x640:r=15:d=10",
         "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=44100:d=10",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-shortest", str(out)], check=True, timeout=60)
    data = out.read_bytes()
    assert data[8:12] == b"qt  ", data[8:12]
    return data


def test_native_camera_clone_creation_flow(client, tmp_path):
    auth = _auth(client)
    clone = client.post("/api/clones", json={"name": "Me"},
                        headers=auth).json()
    mov = _native_mov(tmp_path)
    # 1) Native video up once: watermarked + face bank path.
    r = client.post(
        f"/api/clones/{clone['id']}/clone-video",
        files={"file": ("video.mov", io.BytesIO(mov), "video/quicktime")},
        data={"recorded_in_browser": "false",
              "capture_source": "native_camera"}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["has_clone_video"] is True
    got = client.get(f"/api/clones/{clone['id']}/clone-video", headers=auth)
    assert got.status_code == 200
    assert got.content != mov  # server watermark re-encode
    assert got.content[8:12] != b"qt  "  # now marked MP4
    # 2) Voice extracted server-side from stored video + phrase.
    r = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        data={"phrase": clone["consent_phrase"],
              "recorded_in_browser": "false",
              "capture_source": "stored_clone_video",
              "language": "en-US"}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "active"
    assert r.json()["has_voice_sample"] is True


def test_native_audio_and_rejections(client, tmp_path):
    auth = _auth(client)
    clone = client.post("/api/clones", json={"name": "Me"},
                        headers=auth).json()
    # Unknown source refused; browser source without attestation refused.
    r = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        data={"phrase": clone["consent_phrase"],
              "recorded_in_browser": "false",
              "capture_source": "file_upload"}, headers=auth)
    assert r.status_code == 422
    r = client.post(
        f"/api/clones/{clone['id']}/clone-video",
        files={"file": ("v.mov", io.BytesIO(b"x" * 20000), "video/quicktime")},
        data={"recorded_in_browser": "false",
              "capture_source": "browser"}, headers=auth)
    assert r.status_code == 422
    # stored_clone_video with no video saved refused.
    r = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        data={"phrase": clone["consent_phrase"],
              "recorded_in_browser": "false",
              "capture_source": "stored_clone_video"}, headers=auth)
    assert r.status_code == 422
