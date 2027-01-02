"""v134: every media tap plain-first, primeSpeech exempt, audio-only call fallback."""
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()

def seg(start, end):
    return JS.split(start)[1].split(end)[0]

def test_media_tap_selector_covers_all():
    sel = seg("const MEDIA_TAP_SELECTOR =", "function primeSpeechUnlessRecording")
    for bid in ("social-call-video","social-call-audio","social-call-accept",
                "social-test-call-btn","social-voice","demo-talk","chat-talk",
                "demo-mic","chat-mic","demo-camera-toggle","chat-camera-toggle",
                "mirror-start","room-cam","showtell-cam","consent-rec-btn",
                "native-camera-btn"):
        assert "#" + bid in sel, bid
    assert "t.closest(MEDIA_TAP_SELECTOR)" in JS

def test_plain_first_in_call_accept_test():
    start = seg("async function startSocialCall", "async function acceptSocialCall")
    assert start.index("plainMediaPromise(") < start.index("socialCallUi(")
    assert start.index("plainMediaPromise(") < start.index("await socialGetMedia")
    accept = seg("async function acceptSocialCall", "function endSocialCall")
    assert accept.index("plainMediaPromise(") < accept.index("socialCallUi(")
    test = seg("async function socialTestCallSetup", '$("social-test-call-btn")')
    assert test.index("plainMediaPromise(") < test.index("forceReleaseAndAcquire")

def test_plain_first_other_media_taps():
    for needle in (
        'plainMediaPromise({ video: false, audio: true })',   # mic + voice note + test
        'plainMediaPromise({ video: true, audio: false })',   # camera toggles/showtell
        'plainMediaPromise({ video: true, audio: true })',    # record/mirror/room
    ):
        assert needle in JS, needle
    listen = seg("async function listenByRecording", "function listenOnce")
    assert listen.index("plainMediaPromise(") < listen.index("opts.onStart()")
    assert listen.index("plainMediaPromise(") < listen.index('setAudioSession("play-and-record")')

def test_no_prime_before_mic():
    talk = seg('$("demo-talk").addEventListener', '$("demo-back")')
    assert "primeSpeech()" not in talk
    cont = seg("function startContinuous", "function stopContinuous")
    assert "primeSpeech();" not in cont

def test_audio_only_call_fallback():
    acq = seg("async function acquireMedia", "async function forceReleaseAndAcquire")
    assert "allowAudioOnlyFallback" in acq
    assert '"InvalidStateError", "NotReadableError"' in acq
    assert "audioOnlyFallback = true" in acq
    assert "Camera stuck — audio-only call" in JS
    start = seg("async function startSocialCall", "async function acceptSocialCall")
    assert 'kind = "audio"' in start

def test_shell_134():
    assert "SHELL_VERSION = 134" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 134" in JS
    assert "twinvisit-shell-v134" in (ROOT / "static/sw.js").read_text()
