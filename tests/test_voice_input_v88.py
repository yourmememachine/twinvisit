from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()

def test_shell88_everywhere():
    assert "SHELL_VERSION = 122" in (ROOT/"app/main.py").read_text()
    assert "SHELL_VERSION = 122" in JS
    assert "twinvisit-shell-v122" in (ROOT/"static/sw.js").read_text()
    html = (ROOT/"static/index.html").read_text()
    assert "/app.js?v=109" in html and "/style.css?v=109" in html

def test_iphone_recording_first():
    assert "function isIOSDevice()" in JS
    assert "/iPhone|iPad|iPod/" in JS
    assert "navigator.maxTouchPoints > 1" in JS  # iPad desktop UA
    assert "return !SpeechRec || asrFallbackWanted() || isIOSDevice();" in JS
    # listenOnce routes recording-first before constructing SpeechRec
    body = JS[JS.index("function listenOnce"):]
    assert body.index("recordingFirstWanted()") < body.index("new SpeechRec()")

def test_transcribe_then_send_preserved():
    assert 'api("/api/transcribe"' in JS
    assert "opts.onText(text);" in JS
    assert "opts.onSend(text, detected);" in JS
    assert "blob.size < 2000" in JS

def test_no_src_reset_and_talk_unlock_continuous():
    # primeSpeech never strips src; recording path pauses only
    prime = JS[JS.index("function primeSpeech"):JS.index("document.addEventListener(\"visibilitychange\"")]
    assert "removeAttribute" not in prime and '.src = ""' not in prime
    rec = JS[JS.index("async function listenByRecording"):JS.index("function listenOnce")]
    assert "unlockedAudio.pause()" in rec and "unlockedAudio.src" not in rec
    talk = JS[JS.index('$("demo-talk").addEventListener'):]
    assert "primeSpeech();" in talk[:300]
    assert "startDemoContinuous();" in talk[:400]
