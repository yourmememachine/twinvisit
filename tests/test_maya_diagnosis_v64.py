from pathlib import Path
from app import brain
ROOT=Path(__file__).resolve().parent.parent
JS=(ROOT/"static/app.js").read_text(); SW=(ROOT/"static/sw.js").read_text()
MAIN=(ROOT/"app/main.py").read_text(); HTML=(ROOT/"static/index.html").read_text()
def test_shell_v64():
    assert "SHELL_VERSION = 64" in MAIN and "SHELL_VERSION = 64" in JS
    assert "twinvisit-shell-v64" in SW and "/app.js?v=64" in SW and "/app.js?v=64" in HTML
    assert "build v64" in HTML
def test_strict_language_rule():
    for lang in ("te-IN","hi-IN","es-ES"):
        r=brain._strict_language_rule(lang)
        assert "STRICT LANGUAGE RULE" in r and lang in r
        assert "Never switch to English" in r and "Repeating English is a failure" in r
    p=brain._persona_prompt("Maya",[],[],demo=True,reply_language="te-IN")
    assert "STRICT LANGUAGE RULE" in p
def test_first_tap_prime_audit():
    assert 'document.addEventListener("pointerdown", () => primeSpeech(), true)' in JS
    assert "audioUnlocking" in JS
    # never-reset unlocked element guard preserved
    assert "cloneAudio === unlockedAudio" in JS
