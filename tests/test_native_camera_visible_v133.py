from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
HTML=(ROOT/'static/index.html').read_text(); JS=(ROOT/'static/app.js').read_text()
def test_native_camera_always_visible_secondary_near_record():
    box=HTML.split('id="native-capture-fallback"')[1].split('>')[0]
    assert 'hidden' not in box
    assert HTML.index('id="consent-rec-btn"') < HTML.index('id="native-capture-fallback"') < HTML.index('id="mic-meter"')
    assert 'id="native-camera-btn" type="button" class="btn secondary wide"' in HTML
    assert 'accept="video/*" capture="user"' in HTML
    assert 'classList.add("attention")' in JS
def test_no_fake_language_prepend_and_presence_exists():
    assert 'forceMayaLanguage' not in JS and 'forceLanguage' not in JS
    assert 'renderSocialPeerSub' in JS and 'socialLastSeen(p.last_seen)' in JS
    assert 'loadSocialConversations();\n  }, 3000)' in JS
def test_shell_133():
    assert 'SHELL_VERSION = 139' in (ROOT/'app/main.py').read_text()
    assert 'twinvisit-shell-v139' in (ROOT/'static/sw.js').read_text()

def test_call_state_test_button_and_ice_guards():
    html=(ROOT/'static/index.html').read_text()
    # v135: people-call UI removed from DOM entirely
    assert 'id="social-test-call-btn"' not in html and 'Test audio call' not in html
    assert 'id="social-call-detail"' not in html
    for needle in ('socialSetCallState("ringing", "Ringing…")',
                   'socialSetCallState("connected", "Connected")',
                   'socialSetCallState("failed"',
                   'socialState.callPollBusy','socialState.incomingPollBusy',
                   'socialState.restartAttempts >= 2','socialTestCallSetup',
                   'Relay (TURN) reachable'):
        assert needle in JS, needle
    # call id only read after server creates it; queued ICE flushes after
    start=JS.split('async function startSocialCall')[1].split('async function acceptSocialCall')[0]
    assert start.index('await api("/api/social/calls"') < start.index('socialState.iceQueue.forEach')
