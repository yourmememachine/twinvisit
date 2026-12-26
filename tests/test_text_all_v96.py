"""v96 text: longer conversational demo (800 tokens, temp 0.7,
factual accuracy guard 0.2), full paragraphs, clause streaming.
Voice parked at owner order — no voice changes in v96."""
from pathlib import Path
from app import brain, languages
ROOT = Path(__file__).parent.parent

def test_demo_longer_conversational_with_accuracy_guard(monkeypatch):
    seen = {}
    def fake_gemini(system, question, max_tokens=260, temperature=0.2):
        seen.update(system=system, max_tokens=max_tokens, temperature=temperature)
        return ("That is a good question, and the short answer is yes. "
                "Here is the fuller picture, with a little context. "
                "It also connects to what you asked before. "
                "So the practical takeaway is simple and clear.")
    monkeypatch.setattr(brain, "_ask_gemini", fake_gemini)
    monkeypatch.setattr(brain, "_gemini_key", lambda: "x")
    monkeypatch.setattr(brain, "_groq_helper", lambda: None)
    monkeypatch.setattr(brain, "_openrouter_helper", lambda: None)
    monkeypatch.setattr(brain, "local_brain_enabled", lambda: False)
    out = brain.answer("Maya", [], "I feel lonely lately, talk with me",
                       demo=True, reply_language="en-US")
    assert out and seen["max_tokens"] == 800
    assert seen["temperature"] == 0.7
    assert "four to eight sentences" in seen["system"]
    assert "full paragraphs" in seen["system"]
    brain.answer("Maya", [], "who is the CEO of Netflix today",
                 demo=True, reply_language="en-US")
    assert seen["temperature"] == 0.2 and seen["max_tokens"] == 800

def test_all_26_picker_languages_present():
    assert len(languages.LANGUAGES) == 26
    for code, _ in languages.LANGUAGES:
        assert languages.is_allowed(code)
        assert code in brain._LANG_NAMES or code.split("-")[0] in str(brain._LANG_NAMES)

def test_clause_streaming_kept():
    js = (ROOT / "static/app.js").read_text()
    assert "function splitClauses(text)" in js
    assert "fetchDemoSentence(sentences[i + 1], lang)" in js

def test_shell_v96():
    assert "SHELL_VERSION = 100" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 100" in (ROOT / "static/app.js").read_text()
    assert "twinvisit-shell-v100" in (ROOT / "static/sw.js").read_text()
