"""v63 Grok free-CPU: stronger prosody, viseme, emotion face
bank, RMS-trimmed sample, honest UI copy. Checked vs v62:
clone emotion was dropped by both client and server."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()
HTML = (ROOT / "static/index.html").read_text()
MAIN = (ROOT / "app/main.py").read_text()
WORKER = (ROOT / "app/clone_worker.py").read_text()
SW = (ROOT / "static/sw.js").read_text()


def test_shell_v63_everywhere():
    assert "SHELL_VERSION = 101" in MAIN and "SHELL_VERSION = 101" in JS
    assert "twinvisit-shell-v101" in SW
    assert "/app.js?v=101" in SW and "/style.css?v=101" in SW
    assert "/app.js?v=101" in HTML and "/style.css?v=101" in HTML
    assert "build v90" in HTML


def test_stronger_prosody_all_real_emotions():
    for pair in ('"happy": (0.85, 0.85)', '"laugh": (0.80, 0.90)',
                 '"playful": (0.82, 0.90)', '"surprised": (0.88, 0.82)',
                 '"concerned": (1.15, 0.45)', '"sad": (1.22, 0.40)',
                 '"warm": (1.04, 0.58)', '"thoughtful": (1.08, 0.50)',
                 '"angry": (0.90, 0.70)', '"neutral": (1.00, 0.65)'):
        assert pair in WORKER, pair
    # Checked API: current piper takes syn_config kwarg, not positional.
    assert "syn_config=SynthesisConfig(" in WORKER


def test_clone_emotion_wired_client_and_server():
    assert "emotion: emotion || currentEmotion.chat" in JS
    assert "emotion=body.emotion" in MAIN


def test_sample_trim_rms_and_cache_v3():
    assert "sr * 0.2" in WORKER
    assert "librosa.effects.trim" in WORKER
    assert "Final RMS normalise" in WORKER
    assert "se-v3-" in WORKER and "se-v2-" not in WORKER


def test_viseme_stronger_amplitude_phoneme():
    assert "level || 0) * 1.4" in JS
    assert '"aeiouy".includes(ch) ? 0.95' in JS
    assert '"bmp".includes(ch) ? 0.08' in JS
    assert "cls * (0.5 + 0.5 * amp)" in JS


def test_emotion_face_bank_no_motion():
    assert 'happy: "happy", playful: "happy"' in JS
    assert 'surprised: "surprised"' in JS
    assert 'concerned: "sad"' in JS
    assert "const mapped = BANK_EXPRESSION[name]" in JS
    assert 'const mapped = "neutral"' not in JS
    assert "bankSetExpression(emo)" in JS
    assert "No sway/transform, no dancing" in JS


def test_honest_ui_copy():
    assert HTML.count("Voice is your timbre") >= 3
    assert "emotion and accent come from the base voice" in HTML
    assert "real still frame with a moving mouth" in HTML


def test_emotion_changes_voice_cache_key(monkeypatch):
    monkeypatch.setenv("TWINVISIT_CLONE_FAST", "1")
    from app import voice
    happy = voice.cache_key(0, "Hello", None, "demo", "en-US", "happy")
    sad = voice.cache_key(0, "Hello", None, "demo", "en-US", "sad")
    assert happy != sad
    assert "prosody-rms" in (ROOT / "app/voice.py").read_text()
