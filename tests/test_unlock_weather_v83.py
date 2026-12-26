from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
def test_shell83_no_hear_no_relock():
    js=(ROOT/"static/app.js").read_text()
    assert "SHELL_VERSION = 106" in (ROOT/"app/main.py").read_text()
    assert "demo-hear" not in js and "Hear Maya again" not in js
    assert 'addEventListener("pointerdown", () => primeSpeech(), true)' in js
    assert "audioUnlocked = false" not in js.split("visibilitychange")[1].split("});")[0]
def test_weather_tomorrow():
    b=(ROOT/"app/brain.py").read_text()
    assert "chanceofrain" in b and "Tomorrow" in b
