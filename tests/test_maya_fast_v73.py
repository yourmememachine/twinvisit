from pathlib import Path
from app import brain
ROOT=Path(__file__).resolve().parents[1]
def test_capital_instant_correct():
    assert brain.topic_answer("what is capital of France")=="The capital of France is Paris."
    assert brain.topic_answer("capital of India?")=="The capital of India is New Delhi."
def test_fast_never_silent_pins():
    main=(ROOT/"app/main.py").read_text(); js=(ROOT/"static/app.js").read_text()
    assert "SHELL_VERSION = 102" in main and "local_timeout=14" in main
    assert "Maya is thinking" in js and "thinkingLi.remove()" in js
    assert "answer visible before voice loads" in js
    assert "ctl.abort(), 16000" in js
