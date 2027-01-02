"""iPhone InvalidStateError camera fix: fallback chain pins."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()


def test_fallback_chain_order():
    i_ideal = JS.index("attempts.push({ video: idealVideo, audio: idealAudio })")
    i_plain = JS.index("attempts.push({ video: true, audio: true })")
    i_vonly = JS.index("attempts.push({ video: true, audio: false })")
    i_aonly = JS.index("attempts.push({ video: false, audio: true })")
    assert i_ideal < i_plain < i_vonly < i_aonly


def test_old_tracks_stopped_first():
    assert "(opts.stopFirst || []).forEach(stopStreamTracks)" in JS
    assert "stopFirst: [oldConsent, oldMirror]" in JS


def test_no_direct_getusermedia_outside_helper():
    assert JS.count("navigator.mediaDevices.getUserMedia") == 5  # plain helper guard+call, audio fallback, recovery guard+call (v134)


def test_inapp_safari_message():
    assert "inAppBrowser()" in JS
    assert "Open twinvisit.com in Safari" in JS
    assert "InvalidStateError" in JS


def test_permission_refusal_breaks_chain():
    assert 'e.name === "NotAllowedError"' in JS


def test_fullscreen_safari_overlay_on_invalidstate():
    assert "showSafariCameraOverlay" in JS
    assert "showSafariCameraOverlay();" in JS and "inAppBrowser()" in JS
    assert "safari-camera-overlay" in JS
    assert "Open the <strong>Safari</strong> app" in JS
    assert "Copy twinvisit.com" in JS
    assert "navigator.clipboard.writeText" in JS


def test_inapp_browser_is_detected_but_camera_is_still_tried():
    assert "function inAppBrowser" in JS
    assert "Always try getUserMedia first" in JS
