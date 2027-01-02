import pathlib

from app import brain

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_shell_v77():
    assert "SHELL_VERSION = 136" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 136" in (ROOT / "static/app.js").read_text()
    assert "twinvisit-shell-v136" in (ROOT / "static/sw.js").read_text()


def test_openrouter_helper_answers(monkeypatch, tmp_path):
    h = tmp_path / "openrouter_brain.py"
    h.write_text("import json;print(json.dumps({'text':'New Delhi.'}))")
    monkeypatch.setenv("TWINVISIT_OPENROUTER_HELPER", str(h))
    brain._OPENROUTER_HELPER_DOWN_UNTIL = 0.0
    out = brain._ask_helper(brain._openrouter_helper(), "s", "capital?",
                            "_OPENROUTER_HELPER_DOWN_UNTIL")
    assert out == "New Delhi."


def test_rotation_order_gemini_groq_openrouter_local():
    src = (ROOT / "app/brain.py").read_text()
    assert '["gemini", "groq", "openrouter"]' in src
    assert '["gemini", "groq", "openrouter", "local"]' in src


def test_openrouter_helper_free_models_only():
    helper = (pathlib.Path.home() / "workspace/custom-connectors"
              / "custom.openrouter/bin/openrouter_brain.py")
    if not helper.exists():
        return
    src = helper.read_text()
    assert 'endswith(":free")' in src
    for line in src.splitlines():
        if ":free" in line and "/" in line and '"' in line:
            assert line.strip().rstrip(",").rstrip('"').endswith(":free")
