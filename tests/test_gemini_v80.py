from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
def test_v80_gemini_model_and_shell():
    brain=(ROOT/"app/brain.py").read_text()
    assert 'gemini-3.5-flash-lite' in brain
    assert 'gemini-2.5-flash"' not in brain
    assert 'brain.env' in brain
    assert "SHELL_VERSION = 135" in (ROOT/"app/main.py").read_text()
    assert "SHELL_VERSION = 135" in (ROOT/"static/app.js").read_text()
    assert "twinvisit-shell-v135" in (ROOT/"static/sw.js").read_text()
