from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
JS=(ROOT/"static/app.js").read_text(); SW=(ROOT/"static/sw.js").read_text()
MAIN=(ROOT/"app/main.py").read_text(); HTML=(ROOT/"static/index.html").read_text()
def test_shell_v65():
    assert "SHELL_VERSION = 113" in MAIN and "SHELL_VERSION = 113" in JS
    assert "twinvisit-shell-v113" in SW and "/app.js?v=109" in SW and "/app.js?v=109" in HTML
    assert "build v80" in HTML
def test_listen_never_strips_unlocked_src():
    # v64 root: listenOnce removeAttribute("src") re-locked iOS element
    assert 'unlockedAudio.removeAttribute("src")' not in JS
    assert "NEVER strip src" in JS
def test_no_hear_maya_again():
    assert "Hear Maya again" not in JS and "demo-hear" not in JS
    assert "demo-hear" not in HTML
    assert "Hear your clone again" in JS
def test_audibility_watchdog_and_diag():
    assert "playing-but-stuck" in JS
    assert "reportVoiceDiag" in JS and "voice-diag-" in JS
def test_maya_test_sound():
    assert 'id="demo-test-sound"' in HTML
    assert '$("demo-test-sound").addEventListener' in JS
def test_prime_never_interrupts_playing_reply():
    guard=JS.index("voice already playing: never touch it")
    unlocked=JS.index("if (audioUnlocked || audioUnlocking) return true;")
    assert guard < unlocked

def test_demo_voice_poll_waits_for_cold_worker():
    assert "Date.now() + 12000" in JS  # v73 voice deadline
