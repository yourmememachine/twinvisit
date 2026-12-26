"""v59: Maya mic Dictation dead-end + male Telugu Maya.

Owner screenshot: Maya te-IN, tap mic -> "Turn on Dictation
(Settings > General > Keyboard), or type instead." iOS refuses
recognition when Dictation is off. Fix: record + free local
whisper (/api/transcribe), remembered so next taps record
directly. Maya Telugu was male venkatesh base; now converted
to female timbre (F0 ~160 -> ~239Hz measured).
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()
MAIN = (ROOT / "app/main.py").read_text()
SW = (ROOT / "static/sw.js").read_text()
HTML = (ROOT / "static/index.html").read_text()
WORKER = (ROOT / "app/clone_worker.py").read_text()
VOICE = (ROOT / "app/voice.py").read_text()


def test_shell_v60_everywhere():
    assert "SHELL_VERSION = 82" in MAIN and "SHELL_VERSION = 82" in JS
    assert "twinvisit-shell-v81" in SW
    assert "/app.js?v=81" in SW and "/app.js?v=81" in HTML


def test_no_dictation_dead_end():
    assert "Turn on Dictation" not in JS
    assert "listenByRecording" in JS
    assert "/api/transcribe" in JS
    # refusal routes to recording, and is remembered
    assert '"service-not-allowed"' in JS
    assert "rememberAsrFallback" in JS
    assert "twinvisit-asr-fallback" in JS
    # mic works even with no SpeechRecognition at all
    assert "if (!SpeechRec || asrFallbackWanted())" in JS


def test_transcribe_endpoint_local_and_transient():
    assert '@app.post("/api/transcribe")' in MAIN
    assert "asr.transcribe" in MAIN
    asr = (ROOT / "app/asr.py").read_text()
    worker = (ROOT / "app/asr_worker.py").read_text()
    assert "faster_whisper" in worker or "WhisperModel" in worker
    assert "TemporaryDirectory" in asr  # deleted, never stored
    assert "MAX_ASR_BYTES" in asr


def test_transcribe_route(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main, asr
    monkeypatch.setattr(
        asr, "transcribe",
        lambda audio, lang="": {"text": "నీ పేరు ఏంటి",
                                "language": "te"})
    with TestClient(main.app) as client:
        r = client.post(
            "/api/transcribe",
            files={"file": ("q.m4a", b"x" * 5000, "audio/mp4")},
            data={"language": "te-IN"})
    assert r.status_code == 200, r.text
    assert r.json() == {"text": "నీ పేరు ఏంటి", "language": "te"}


def test_maya_female_every_language():
    # female bases + Telugu male base converted female
    for model in ("hfc_female", "claude", "siwis", "priyamvada", "huayan"):
        assert model in WORKER
    assert 'DEMO_FEMALE_CONVERT = {"te"}' in WORKER
    assert "female_se()" in WORKER
    assert "demo-female-all-v3" in VOICE  # old male cache invalid


def test_hands_free_loop_barge_end_no_echo():
    assert "scheduleRelisten" in JS and "stopHandsFree" in JS
    assert "startDemoContinuous" in JS and "startChatContinuous" in JS  # Talk starts loop
    assert 'scheduleRelisten("demo")' in JS
    assert 'scheduleRelisten("chat")' in JS
    # End stops loop on both screens
    assert 'stopHandsFree("chat")' in JS
    assert 'stopHandsFree("demo")' in JS
    # echo guard: never relisten while speaking/thinking/playing
    assert 'st.mode === "speaking"' in JS
    assert "!audio.paused && !audio.ended" in JS
    assert "delay === undefined ? 500 : delay" in JS  # 500ms relisten


def test_instant_reply_no_pause_text_first():
    assert "400 + Math.random" not in JS  # artificial pause gone
    assert "demo-caption" not in JS  # Maya captions removed (v60)
    assert '$("chat-caption").textContent = answer;' in JS
    assert "_TRANSCRIBE_BODY_LIMIT" in MAIN
