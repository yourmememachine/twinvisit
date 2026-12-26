from pathlib import Path
from app import brain, languages
ROOT=Path(__file__).resolve().parent.parent
def test_shell84():
    assert "SHELL_VERSION = 84" in (ROOT/"app/main.py").read_text()
    assert "twinvisit-shell-v84" in (ROOT/"static/sw.js").read_text()
def test_strict_all_languages():
    for code,_ in languages.LANGUAGES:
        r=brain._strict_language_rule(code)
        assert "STRICT LANGUAGE RULE" in r
        if code!="en-US": assert code in r and "Never use English words" in r
    assert len(brain._LANG_NAMES)>=26
def test_instant_no_english_leak():
    for lang in ("te-IN","hi-IN","ta-IN","es-ES"):
        for q in ("capital of India","largest planet","2 plus 2"):
            a=brain.topic_answer(q,lang)
            assert a and not languages.looks_english(a), (lang,q,a)
    # unlocalized fact -> None, brain answers in-language
    assert brain.topic_answer("who painted the mona lisa","ta-IN") is None
def test_spoken_always_sent():
    js=(ROOT/"static/app.js").read_text()
    assert "spoken_language: spokenLanguage || detectLanguage(text)" in js
    assert "spoken_language: lang, language: lang" in js
def test_spanish_not_german():
    assert languages.resolve("¿Cuál es la capital de la India?", spoken_language="es-ES")=="es-ES"
    assert languages.resolve("భారతదేశ రాజధాని ఏది?", spoken_language="es-ES")=="te-IN"
