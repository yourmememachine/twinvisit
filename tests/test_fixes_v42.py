"""Regressions for the v42 fixes (voice, mic, mouth, proxy lockout)."""
import inspect
from pathlib import Path

from app import main, voice

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text(encoding="utf8")
CSS = (ROOT / "static" / "style.css").read_text(encoding="utf8")


def test_demo_routes_use_the_proxy_aware_client_key():
    for fn in (main.demo_voice, main.demo_chat, main._demo_allowance,
               main.demo_memory_save):
        source = inspect.getsource(fn)
        assert "_client_key(request)" in source, fn.__name__
        assert "request.client.host" not in source, fn.__name__


def test_demo_address_cap_resets_daily():
    assert "_client_key(request) + day" in inspect.getsource(main._demo_allowance)


def test_demo_voice_never_holds_a_request_thread():
    assert "wait_seconds=0" in inspect.getsource(voice.request_demo_voice)


def test_hung_worker_is_killed():
    class Hung:
        def __init__(self):
            import threading
            self.gone = threading.Event()
            self.stdout = self

        def readline(self):
            self.gone.wait(5)
            return ""

        def kill(self):
            self.gone.set()

    proc = Hung()
    assert voice._read_line(proc, 0.05) == ""
    assert proc.gone.is_set()


def test_frontend_audio_and_mic_guards():
    assert "createMediaStreamDestination" not in JS
    assert 'why !== "interrupted"' in JS
    assert JS.count("new SpeechRec()") == 1
    assert "startElementMouth(bytes, audio)" in JS
    assert "const mouth = setInterval" not in JS
    assert '.talk-avatar[data-character="maya"] .face-talk' in CSS
