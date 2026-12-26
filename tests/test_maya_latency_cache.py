"""Maya latency + stale-shell pins (owner: answers not instant,
old male voice/dancing UI stuck on iPhone from cache)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
SW = (ROOT / "static" / "sw.js").read_text()
CSS = (ROOT / "static" / "style.css").read_text()
MAIN = (ROOT / "app" / "main.py").read_text()
BRAIN = (ROOT / "app" / "brain.py").read_text()
VOICE = (ROOT / "app" / "voice.py").read_text()
WORKER = (ROOT / "app" / "clone_worker.py").read_text()


def test_shell_v60_everywhere():
    assert "twinvisit-shell-v106" in SW
    assert "/app.js?v=106" in SW and "/style.css?v=106" in SW
    assert "SHELL_VERSION = 106" in JS
    assert "SHELL_VERSION = 106" in MAIN


def test_no_stale_shell_trap():
    # SW updates bypass HTTP cache, take control, page reloads once.
    assert 'updateViaCache: "none"' in JS
    assert "controllerchange" in JS
    assert "/api/build" in JS and "/api/build" in MAIN
    assert "skipWaiting" in SW and "clients.claim" in SW
    # Shell code is network-first in the SW, never cache-first.
    assert "isShellCode" in SW
    # Origin tells caches to revalidate shell entry points.
    assert '"/sw.js", "/", "/index.html", "/app.js", "/style.css", "/reset.html"' in MAIN


def test_no_filler_audio_anywhere():
    # Owner order: no "Hmm" filler voice on any path.
    assert "prefetchDemoFiller" not in JS
    assert "demoFillerBytes" not in JS
    assert '"Hmm."' not in JS
    assert '"Hmm."' not in VOICE
    # No artificial thinking pause before speaking an answer that
    # already waited on the brain.
    demo = JS[JS.index("async function demoSpeakReply"):JS.index("function interruptDemo")]
    assert "const pause" not in demo


def test_resident_local_brain_and_demo_voice_warm():
    assert "_local_worker" in BRAIN and "warm_local_brain" in BRAIN
    assert (ROOT / "app" / "local_brain_worker.py").is_file()
    assert "warm_demo_voice" in VOICE
    # Demo female voices load at worker warmup, not first sentence.
    assert "for lang in DEMO_VOICES" in WORKER
    assert '"en": "piper/en/en_US/hfc_female/medium/en_US-hfc_female-medium.onnx"' in WORKER
    # First-sentence voice starts server-side with the answer.
    assert "request_demo_voice" in MAIN.split("/api/demo/chat")[1][:9000]


def test_motion_still_not_dancing():
    # Zero motion: final override kills every sway/bob/breathe layer.
    assert "ZERO head/body motion" in CSS
    tail = CSS[CSS.index("ZERO head/body motion"):]
    assert "animation: none !important" in tail
    assert "transform: none !important" in tail
    assert "--gaze-x" not in JS and "ctx.translate(sway" not in JS


def test_build_stamp_and_reset_and_localized_fallback():
    assert "/api/build" in MAIN and "/api/build" in JS
    assert "build-stamp" in JS
    assert "_DEMO_FALLBACK" in MAIN
    for lang in ('"hi":', '"es":', '"te":', '"fr":', '"zh":'):
        assert lang in MAIN
    assert "overscroll-behavior: none" in CSS
