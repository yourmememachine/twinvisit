from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
JS=(ROOT/"static/app.js").read_text(); HTML=(ROOT/"static/index.html").read_text(); CSS=(ROOT/"static/style.css").read_text()
def test_no_face_fallback_visible():
    assert "chat-no-face" in HTML and "Record my face" in HTML
    assert "no-face-video" in JS and "no-face-video" in CSS
    assert "illustrated Twin is shown" in HTML
def test_greeting_clone_voice_plain_audio():
    assert "greetCloneVoice" in JS and "fetchClonedSentence(line, clone" in JS
    assert 'playCloneAudio(bytes, "chat")' in JS
