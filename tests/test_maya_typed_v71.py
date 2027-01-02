"""v71: Maya typed answers must never die on env/token; voice C."""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_local_brain_defaults_on(monkeypatch, tmp_path):
    from app import brain
    fake = tmp_path / "python"
    fake.write_text("")
    monkeypatch.delenv("TWINVISIT_LOCAL_BRAIN", raising=False)
    monkeypatch.setenv("TWINVISIT_LOCAL_BRAIN_PYTHON", str(fake))
    assert brain.local_brain_enabled() is True
    assert brain.configured() is True
    monkeypatch.setenv("TWINVISIT_LOCAL_BRAIN", "0")
    assert brain.local_brain_enabled() is False


def test_demo_chat_without_token_answers():
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as client:
        res = client.post("/api/demo/chat", json={
            "question": "hello", "spoken_language": "en-US",
            "history": []})
    assert res.status_code == 200
    assert res.json()["answer"]
    assert res.json()["seconds_remaining"] is None  # unlimited


def test_maya_english_voice_is_hfc_female():
    worker = (ROOT / "app/clone_worker.py").read_text()
    assert "en_US-hfc_female-medium.onnx" in worker
    assert "en_US-amy-medium.onnx" not in worker
    voice = (ROOT / "app/voice.py").read_text()
    assert "demo-hfc-female-v4" in voice  # cache bust for English
    # Other languages keep their voices/cache fingerprint.
    assert "demo-female-all-v3" in voice
    assert "priyamvada" in worker and "siwis" in worker


def test_shell_v71():
    assert "SHELL_VERSION = 73" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 73" in (ROOT / "static/app.js").read_text()
    assert "twinvisit-shell-v138" in (ROOT / "static/sw.js").read_text()



def test_demo_voice_cache_key_busts_on_voice_change():
    from app.voice import cache_key
    old = cache_key(0, "Hello", None, "demo-female-all-v3", lang="en-US")
    new = cache_key(0, "Hello", None, "demo-hfc-female-v4", lang="en-US")
    assert old != new
