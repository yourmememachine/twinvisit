from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
JS=(ROOT/"static/app.js").read_text(); HTML=(ROOT/"static/index.html").read_text()
def test_typed_silent_default():
    assert "let typedVoiceOn = false" in JS
    assert "demo-typed-voice" in HTML and "Typed voice off" in HTML
    assert "opts && opts.voice) || typedVoiceOn" in JS
    assert 'demoSend(t, l, { voice: true })' in JS
    assert "text only, no voice" in JS
