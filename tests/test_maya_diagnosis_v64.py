from pathlib import Path
from app import brain
ROOT=Path(__file__).resolve().parent.parent
JS=(ROOT/"static/app.js").read_text(); SW=(ROOT/"static/sw.js").read_text()
MAIN=(ROOT/"app/main.py").read_text(); HTML=(ROOT/"static/index.html").read_text()
def test_shell_v64():
    assert "SHELL_VERSION = 141" in MAIN and "SHELL_VERSION = 141" in JS
    assert "twinvisit-shell-v141" in SW and "/app.js?v=141" in SW and "/app.js?v=141" in HTML
    assert "build v86" in HTML
def test_strict_language_rule():
    for lang in ("te-IN","hi-IN","es-ES"):
        r=brain._strict_language_rule(lang)
        assert "LANGUAGE RULE" in r and lang in r
        assert "mainly in" in r and "technical terms" in r
    p=brain._persona_prompt("Maya",[],[],demo=True,reply_language="te-IN")
    assert "LANGUAGE RULE" in p
def test_first_tap_prime_audit():
    assert 'document.addEventListener("pointerdown", () => primeSpeech(), true)' in JS
    assert "audioUnlocking" in JS
    # never-reset unlocked element guard preserved
    assert "cloneAudio === unlockedAudio" in JS
