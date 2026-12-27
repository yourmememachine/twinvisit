"""GPU worker hook v91: dormant, checked, CPU fallback."""
import io
import json
from pathlib import Path

import pytest

from app import gpu_worker, voice

ROOT = Path(__file__).resolve().parent.parent
WAV = b"RIFF" + (36).to_bytes(4, "little") + b"WAVE" + b"\x00" * 40
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("TWINVISIT_GPU_URL", "TWINVISIT_GPU_KEY",
                 "TWINVISIT_GPU_SEND_SAMPLE"):
        monkeypatch.delenv(name, raising=False)


def configure(monkeypatch, url="https://gpu.example.com"):
    monkeypatch.setenv("TWINVISIT_GPU_URL", url)
    monkeypatch.setenv("TWINVISIT_GPU_KEY", "test-secret")


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def mock_opener(monkeypatch, body, captured):
    class FakeOpener:
        def open(self, req, timeout=None):
            captured["url"] = req.full_url
            captured["auth"] = req.headers.get("Authorization")
            captured["timeout"] = timeout
            captured["payload"] = json.loads(req.data)
            return FakeResponse(body)
    monkeypatch.setattr(gpu_worker.urllib.request, "build_opener",
                        lambda *a, **k: FakeOpener())


def test_dormant_without_env():
    assert gpu_worker.available() is False
    assert gpu_worker.fingerprint() == ""
    assert gpu_worker.generate_voice("hello") is None
    assert gpu_worker.generate_face_video(b"x", "ref") is None


def test_https_and_key_required(monkeypatch):
    monkeypatch.setenv("TWINVISIT_GPU_URL", "http://gpu.example.com")
    monkeypatch.setenv("TWINVISIT_GPU_KEY", "k")
    assert gpu_worker.available() is False  # plain http remote
    monkeypatch.setenv("TWINVISIT_GPU_URL", "https://gpu.example.com")
    monkeypatch.delenv("TWINVISIT_GPU_KEY")
    assert gpu_worker.available() is False  # no key, no call
    monkeypatch.setenv("TWINVISIT_GPU_URL",
                       "https://user:pass@gpu.example.com")
    monkeypatch.setenv("TWINVISIT_GPU_KEY", "k")
    assert gpu_worker.available() is False  # creds in URL
    monkeypatch.setenv("TWINVISIT_GPU_URL", "http://127.0.0.1:8000")
    assert gpu_worker.available() is True  # local GPU box


def test_voice_call_auth_timeout_and_validation(monkeypatch):
    configure(monkeypatch)
    captured = {}
    mock_opener(monkeypatch, WAV, captured)
    assert gpu_worker.generate_voice("hello", "te-IN") == WAV
    assert captured["url"].endswith("/voice")
    assert captured["auth"] == "Bearer test-secret"
    assert 1 <= captured["timeout"] <= 20
    assert captured["payload"]["language"] == "te-IN"
    assert "sample_b64" not in captured["payload"]
    # Non-WAV body rejected -> CPU fallback.
    mock_opener(monkeypatch, b"not audio at all........", captured)
    assert gpu_worker.generate_voice("hello") is None


def test_clone_sample_never_sent_without_opt_in(monkeypatch, tmp_path):
    configure(monkeypatch)
    sample = tmp_path / "sample.wav"
    sample.write_bytes(WAV)
    captured = {}
    mock_opener(monkeypatch, WAV, captured)
    # No opt-in: refuses before any network call.
    assert gpu_worker.generate_voice(
        "hello", sample_path=str(sample)) is None
    assert captured == {}
    monkeypatch.setenv("TWINVISIT_GPU_SEND_SAMPLE", "1")
    assert gpu_worker.generate_voice(
        "hello", sample_path=str(sample)) == WAV
    assert captured["payload"]["sample_b64"]


def test_failure_returns_none_for_cpu_fallback(monkeypatch):
    configure(monkeypatch)

    class Boom:
        def open(self, req, timeout=None):
            raise TimeoutError("slow")
    monkeypatch.setattr(gpu_worker.urllib.request, "build_opener",
                        lambda *a, **k: Boom())
    assert gpu_worker.generate_voice("hello") is None
    assert gpu_worker.generate_face_video(WAV, "ref") is None


def test_face_video_hook_validates_mp4(monkeypatch):
    configure(monkeypatch)
    captured = {}
    mock_opener(monkeypatch, MP4, captured)
    assert gpu_worker.generate_face_video(WAV, "maya") == MP4
    assert captured["url"].endswith("/video")
    mock_opener(monkeypatch, WAV, captured)
    assert gpu_worker.generate_face_video(WAV, "maya") is None


def test_voice_job_gpu_first_then_watermarked_path(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setattr(gpu_worker, "generate_voice",
                        lambda *a, **k: WAV)
    written = {}
    monkeypatch.setattr(voice, "_write_wav_as_aac",
                        lambda cid, key, audio: written.update(
                            cid=cid, audio=audio))
    monkeypatch.setattr(voice, "provider", lambda: "clone-fast")
    voice._run_job_inner(0, "a" * 32, "hello", None, "", "en-US")
    assert written == {"cid": 0, "audio": WAV}
    # GPU failure -> CPU route still runs (clone-fast marked path).
    monkeypatch.setattr(gpu_worker, "generate_voice",
                        lambda *a, **k: None)
    marked = {}
    monkeypatch.setattr(voice, "_marked_wav",
                        lambda cid, key, make: marked.update(cid=cid))
    voice._run_job_inner(0, "b" * 32, "hello", None, "", "en-US")
    assert marked == {"cid": 0}


def test_no_provider_names_in_hook_or_ui():
    for rel in ("app/gpu_worker.py", "static/index.html"):
        text = (ROOT / rel).read_text().lower()
        for name in ("vast.ai", "cosyvoice", "musetalk",
                     "liveportrait", "gpu.example"):
            assert name not in text


def test_shell91():
    assert "SHELL_VERSION = 123" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 123" in (ROOT / "static/app.js").read_text()
    assert "twinvisit-shell-v123" in (ROOT / "static/sw.js").read_text()
    assert "/app.js?v=109" in (ROOT / "static/index.html").read_text()
