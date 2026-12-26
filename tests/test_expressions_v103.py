from pathlib import Path
from app.prefetch import emotion_for
ROOT=Path(__file__).resolve().parent.parent
CSS=(ROOT/"static/style.css").read_text(); JS=(ROOT/"static/app.js").read_text()
def test_shell_v103():
    assert "SHELL_VERSION = 117" in (ROOT/"app/main.py").read_text()
    assert "SHELL_VERSION = 117" in JS
    assert "twinvisit-shell-v117" in (ROOT/"static/sw.js").read_text()
def test_clear_emotion_single_word():
    assert emotion_for("I am angry")=="angry"
    assert emotion_for("That made me mad")=="angry"
    assert emotion_for("I feel sad")=="sad"
    assert emotion_for("Wow!")=="surprised"
    assert emotion_for("I am happy")=="happy"
    assert emotion_for("Show a smile")=="happy"
    assert emotion_for("How does this work? Why?")=="neutral"
def test_warm_default_speaking():
    assert 'return "warm"' in JS and "speakingEmotion(replyEmo, userEmotion.demo)" in JS
def test_expression_layers_visible():
    v103=CSS[CSS.index("v103/v105 expressions"):]
    assert "z-index: 2" in v103
    for sel in [".emo-warm .face-smile",".emo-angry .face-concern",".emo-sad .face-concern",".emo-surprised .face-smile"]:
        assert sel in v103
    assert "rotate(" not in v103 and "@keyframes" not in v103
