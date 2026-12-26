from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent

def test_shell87():
    assert "SHELL_VERSION = 114" in (ROOT/"app/main.py").read_text()
    assert "twinvisit-shell-v114" in (ROOT/"static/sw.js").read_text()

def test_timeouts():
    brain = (ROOT/"app/brain.py").read_text()
    assert "_TIMEOUT = 24" in brain
    main = (ROOT/"app/main.py").read_text()
    assert "local_timeout=14" not in main
    assert main.count("local_timeout=2") >= 2

def test_no_filler():
    js = (ROOT/"static/app.js").read_text().lower()
    assert "checking…" not in js and "one second" not in js

def test_instant_first_and_cache():
    brain = (ROOT/"app/brain.py").read_text()
    assert brain.index("topic = topic_answer") < brain.index("for name in order")
    assert "_QA_CACHE" in brain

def test_english_gate_rejects_uzbek():
    from app import languages
    assert not languages.looks_english("Salom! Tush korishimizning asosiy sababi miyamiz kun davomida olgan malumotlarni saralab")
    assert languages.looks_english("We dream because the brain processes memories and emotions during sleep.")
