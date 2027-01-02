"""v130 InvalidStateError recovery pins."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()


def test_registry_and_force_release():
    assert "knownMediaStreams" in JS and "knownRecorders" in JS
    assert "function releaseKnownMedia" in JS
    assert "async function forceReleaseAndAcquire" in JS
    assert "forceReleaseAndAcquire({ stopFirst: [oldConsent, oldMirror] })" in JS
    assert "forceReleaseAndAcquire({ plainPromise, stopFirst: [oldMirror, consentStream] })" in JS


def test_release_delay_and_longer_second_retry():
    assert "opts.releaseDelay ?? 600" in JS
    assert "opts.retryDelay ?? 1000" in JS
    assert "for (let round = 0; round < 2; round++)" in JS
    assert '"InvalidStateError", "NotReadableError"' in JS


def test_permission_denied_no_retry():
    assert 'e.name === "NotAllowedError" || e.name === "SecurityError"' in JS
    body = JS.split("async function acquireMedia")[1].split("forceReleaseAndAcquire")[0]
    assert "throw e;" in body


def test_no_direct_getusermedia_outside_helper():
    assert JS.count("navigator.mediaDevices.getUserMedia") == 5  # plain helper guard+call, audio fallback, recovery guard+call (v134)
    assert "socialGetMedia" in JS and "allowAudioOnlyFallback: kind === \"video\"" in JS


def test_safari_guidance_only_true_inapp():
    assert 'name === "InvalidStateError" && inAppBrowser()' in JS
    # Real-Safari stuck message must not tell them to open Safari.
    stuck = JS.split('thing + " got stuck starting.')[1].split('else if')[0]
    assert "open twinvisit.com in Safari" not in stuck
    assert "Settings → Safari → Camera" in stuck


def test_diagnostics_name_only():
    assert "function cameraDiagnostic" in JS
    assert 'reportError("camera"' in JS
    assert 'msg + " (" + name + ")"' in JS


def test_audio_unlock_untouched_by_release():
    body = JS.split("function releaseKnownMedia")[1].split("function cameraDiagnostic")[0]
    assert "unlockedAudio" not in body
    assert ".src" not in body.replace("v.srcObject", "")


def test_shell_132():
    assert "SHELL_VERSION = 142" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 142" in JS
    assert "twinvisit-shell-v142" in (ROOT / "static/sw.js").read_text()
