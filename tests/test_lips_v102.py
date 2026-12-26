import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT/"static/app.js").read_text(); CSS = (ROOT/"static/style.css").read_text()

def test_shell_v102():
    assert "SHELL_VERSION = 109" in (ROOT/"app/main.py").read_text()
    assert "SHELL_VERSION = 109" in JS
    assert "twinvisit-shell-v109" in (ROOT/"static/sw.js").read_text()

def test_real_amplitude_no_webaudio_routing():
    assert "decodeAudioData(bytes.slice(0))" in JS  # decode a copy
    assert "createMediaElementSource" not in JS     # never route playback
    assert 'avatar.dataset.viseme = viseme' in JS
    assert 'level <= 0.10 ? "closed"' in JS
    assert 'el.dataset.viseme = "closed"' in JS     # idle closed

def test_mouth_layer_above_expressions_masked():
    v102 = CSS[CSS.index("v102 lips"):]
    assert "z-index: 3" in v102 and "ellipse 26% 13% at 50% 63%" in v102
    assert '[data-viseme="closed"] .face-talk' in v102
    assert "rotate(" not in v102 and "@keyframes" not in v102

def test_expressions_clear_v103():
    from app.prefetch import emotion_for
    assert emotion_for("That is great, how are you? Thanks for the help") == "happy"  # v103 single clear word
    assert emotion_for("I am so happy today") == "happy"
    assert emotion_for("haha that joke") == "playful"
    assert emotion_for("I feel sad") == "sad"
    assert "EMO_STRONG" in JS
