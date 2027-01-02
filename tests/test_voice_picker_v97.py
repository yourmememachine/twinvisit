"""v97: Piper voice every picker language except Punjabi
(no Piper model), female preferred; picker choice persists
and is never overridden by detection/answers/memory."""
from pathlib import Path
from app import voice
ROOT = Path(__file__).resolve().parent.parent

PICKER = {"en","hi","te","ta","pa","ur","mr","gu","kn","ml","bn",
          "es","fr","de","it","pt","nl","pl","tr","id","ar","ru",
          "zh","ja","ko"}

def test_voice_languages_cover_picker_except_punjabi():
    assert voice.CLONE_FAST_LANGUAGES == PICKER - {"pa"}

def test_demo_voice_table():
    w = (ROOT / "app/clone_worker.py").read_text()
    for lang in sorted(PICKER - {"pa"}):
        assert f'"{lang}": "piper/' in w, lang
    # Female picks + male-only bases converted female.
    for name in ("hfc_female", "priyamvada", "padmavathi",
                 "aegis_female", "meera", "kerstin", "paola",
                 "nathalie", "gosia", "irina"):
        assert name in w, name
    assert 'DEMO_FEMALE_CONVERT = {"pt", "ar", "tr", "gu", "ja"}' in w

def test_picker_persistence_and_no_override():
    js = (ROOT / "static/app.js").read_text()
    assert 'DEMO_LANG_KEY = "twinvisit-demo-language"' in js
    assert 'addEventListener("change"' in js
    assert "localStorage.setItem(DEMO_LANG_KEY, code)" in js
    assert "savedDemoLanguage() || sel.value" in js
    # Answer/memory must not force the picker (Portuguese bug).
    assert '$("demo-language").value = answerLang' not in js
    assert '$("demo-language").value = mem.language;\n  saveDemoMemory' not in js
    # Picker wins over detection.
    assert 'picked !== "en-US" ? picked : (spokenOverride || detected)' in js
    # English "a" is not Portuguese: distinctive hints + >=2.
    assert "bestScore >= 2" in js
    assert '"pt-PT", ["o", "a"' not in js
