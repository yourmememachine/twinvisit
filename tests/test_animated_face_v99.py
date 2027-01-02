"""v99 animated face, checked: blink + expression crossfade +
mouth viseme only. No head tilt/breathing/float dancing.
Server reply emotion field is preferred by the client."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
CSS = (ROOT / "static" / "style.css").read_text()
MAIN = (ROOT / "app" / "main.py").read_text()
HTML = (ROOT / "static" / "index.html").read_text()
SW = (ROOT / "static" / "sw.js").read_text()


def test_shell_v99():
    assert "SHELL_VERSION = 123" in MAIN and "SHELL_VERSION = 123" in JS
    assert "twinvisit-shell-v132" in SW
    assert "/app.js?v=132" in SW and "/style.css?v=132" in SW
    assert "/app.js?v=132" in HTML and "/style.css?v=132" in HTML


def test_emotion_class_actually_added():
    # Was remove-only: the face never switched.
    assert 'stage.classList.add("emo-" + emo)' in JS
    assert 'if (!EMOTIONS[emo]) emo = "neutral";' in JS


def test_server_emotion_preferred():
    # Demo + clone replies carry the server emotion field...
    assert '"emotion": _emo' in MAIN  # demo reply
    assert '"emotion": prefetch.emotion_for(answer)' in MAIN  # clone reply
    # ...and the client prefers it over its own lexicon.
    assert "answerEmotion = ev.emotion || null" in JS
    assert "answerEmotion = out.emotion || null" in JS
    assert "EMOTIONS[serverEmotion] ? serverEmotion : emotionFor(answer)" in JS
    assert "res.emotion" in JS


def test_expression_crossfade_clipped_no_transform():
    v99 = CSS[CSS.index("v99 animated face"):]
    assert "mask-image: radial-gradient(ellipse 47% 31% at 50% 45%" in v99
    assert "transition: opacity .35s ease !important" in v99
    assert ".talk-stage.emo-happy .face-smile" in CSS
    assert ".talk-stage.emo-playful .face-laugh" in v99
    assert ".talk-stage.emo-sad .face-concern" in CSS
    # No dancing in the v99 block: no transform/animation motion.
    assert "rotate(" not in v99 and "translate" not in v99
    assert "scale(" not in v99 and "@keyframes" not in v99
    # Zero-motion override still present above it.
    assert "ZERO head/body motion" in CSS


def test_mouth_viseme_opacity_steps_from_amplitude():
    assert 'avatar.dataset.viseme = viseme' in JS
    assert 'level > 0.42 ? "open"' in JS
    v99 = CSS[CSS.index("v99 animated face"):]
    assert '[data-viseme="mid"] .face-talk' in v99
    assert '[data-viseme="open"] .face-talk' in v99
    assert '[data-viseme="closed"] .face-talk' in v99


def test_blink_driver_kept_subtle():
    assert '"blink-now"' in JS
    assert "}, 2600);" in JS  # ~5s average, 140ms closed
    assert "#demo-avatar.blink-now .face-blink" in CSS


def test_demo_chat_returns_emotion(client=None):
    # Endpoint shape via the instant joke path (no brain needed).
    import os
    os.environ.setdefault("TWINVISIT_MAIL_MODE", "capture")
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        r = c.post("/api/demo/chat", json={"question": "tell me a joke"})
        assert r.status_code == 200, r.text
        assert r.json()["emotion"] == "playful"
        r2 = c.post("/api/demo/chat", json={"question": "I am sad"})
        assert r2.json()["emotion"] in ("sad", "concerned", "neutral")  # v103 clear emotion
