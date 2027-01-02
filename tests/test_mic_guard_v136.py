"""A tap while the mic is live must not flip iOS audio to playback."""
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).parent.parent
APP = (ROOT / "static" / "app.js").read_text()
HTML = (ROOT / "static" / "index.html").read_text()


def test_tap_keeps_capture_session_while_mic_live():
    helpers = APP[APP.index("const micStreams"):APP.index("function trackMediaStream")]
    body = APP[APP.index("function primeSpeech() {"):]
    body = body[:body.index("\n}\n") + 3]
    js = """
const chatState = {}, demoState = {};
const navigator = { audioSession: { type: "play-and-record" } };
let micCtx, voiceOn = true, unlockedAudio = null, audioUnlocking = true,
    audioUnlocked = false, audioUnlockedAt = 0;
function micContext() {}
class Audio {}
""" + helpers + body + """
const track = { readyState: "live" };
noteMicStream({ getAudioTracks: () => [track] });
primeSpeech();
console.log(navigator.audioSession.type);
track.readyState = "ended";
primeSpeech();
console.log(navigator.audioSession.type);
demoState.recognition = {};
navigator.audioSession.type = "play-and-record";
primeSpeech();
console.log(navigator.audioSession.type);
demoState.recognition = null;
chatState.recognition = {};
primeSpeech();
console.log(navigator.audioSession.type);
"""
    out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True)
    assert out.stdout.split() == [
        "play-and-record", "playback", "play-and-record", "play-and-record"]


def test_mic_streams_tracked_on_every_acquire_path():
    # Registry hook + plain-first promise both note the mic stream.
    assert "noteMicStream(stream);\n  if (stream) knownMediaStreams.add(stream);" in APP
    assert ".then(noteMicStream)" in APP
    assert "navigator.audioSession && !micIsLive()" in APP


def test_shell_136_calls_pricing_still_removed():
    assert "SHELL_VERSION = 141" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 141" in APP
    assert "twinvisit-shell-v141" in (ROOT / "static/sw.js").read_text()
    assert "/app.js?v=141" in HTML and "/style.css?v=141" in HTML
    assert "const SOCIAL_CALLS_ENABLED = false;" in APP
    assert "const PRICING_UI_ENABLED = false;" in APP
    assert "MEDIA_TAP_SELECTOR" in APP
    assert "primeSpeechUnlessRecording" in APP
