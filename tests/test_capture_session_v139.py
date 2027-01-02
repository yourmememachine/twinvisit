"""Every mic request switches iOS out of "playback" first, synchronously."""
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).parent.parent
JS = (ROOT / "static" / "app.js").read_text()


def test_plain_media_session_is_capture_ready_when_camera_requested():
    fn = JS[JS.index("function plainMediaPromise"):JS.index("async function acquireMedia")]
    code = """
const navigator = { audioSession: { type: "playback" }, mediaDevices: {
  getUserMedia(c) { console.log(navigator.audioSession.type, JSON.stringify(c));
    return Promise.resolve({ getAudioTracks: () => [{}] }); } } };
function setAudioSession(t) { navigator.audioSession.type = t; }
function noteMicStream(s) { return s; }
""" + fn + """
plainMediaPromise({ video: true, audio: true });
navigator.audioSession.type = "playback";
plainMediaPromise({ video: true });
console.log("video-only leaves", navigator.audioSession.type);
"""
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True)
    lines = out.stdout.strip().splitlines()
    assert lines[0] == 'play-and-record {"video":true,"audio":true}'
    assert lines[1] == 'playback {"video":true}'
    assert lines[2] == "video-only leaves playback"


def test_every_acquire_audio_attempt_sets_capture_session():
    acquire = JS[JS.index("async function acquireMedia"):JS.index("async function forceReleaseAndAcquire")]
    # audio-only fallback + recovery chain both switch before asking
    assert acquire.count('setAudioSession("play-and-record")') == 2
    assert 'if (c.audio) setAudioSession("play-and-record");' in acquire
    # no getUserMedia in acquireMedia without a preceding session switch
    assert acquire.index('setAudioSession("play-and-record")') < acquire.index("getUserMedia")


def test_shell_139():
    assert "SHELL_VERSION = 139" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 139" in JS
    assert "twinvisit-shell-v139" in (ROOT / "static/sw.js").read_text()
    html = (ROOT / "static/index.html").read_text()
    assert "/app.js?v=139" in html and "/style.css?v=139" in html
