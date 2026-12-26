from app import brain

def test_gemini_helper_preferred(monkeypatch, tmp_path):
    h = tmp_path / "gemini_brain.py"; h.write_text("# helper")
    monkeypatch.setenv("TWINVISIT_GEMINI_HELPER", str(h))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert brain.provider() == "gemini"

def test_helper_failure_falls_back(monkeypatch, tmp_path):
    h = tmp_path / "gemini_brain.py"
    h.write_text("import json;print(json.dumps({'error':'http 400'}))")
    monkeypatch.setenv("TWINVISIT_GEMINI_HELPER", str(h))
    brain._GEMINI_HELPER_DOWN_UNTIL = 0.0
    assert brain._ask_gemini_helper("s", "q") is None
    assert brain._GEMINI_HELPER_DOWN_UNTIL > 0  # circuit breaker
    brain._GEMINI_HELPER_DOWN_UNTIL = 0.0

def test_groq_helper_fallback(monkeypatch, tmp_path):
    h = tmp_path / "groq_brain.py"
    h.write_text("import json;print(json.dumps({'text':'New Delhi.'}))")
    monkeypatch.setenv("TWINVISIT_GROQ_HELPER", str(h))
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    brain._GROQ_HELPER_DOWN_UNTIL = 0.0
    assert brain._ask_groq("s", "capital?") == "New Delhi."
