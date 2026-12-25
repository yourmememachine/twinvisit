from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
JS=(ROOT/"static/app.js").read_text(); SW=(ROOT/"static/sw.js").read_text()
MAIN=(ROOT/"app/main.py").read_text(); HTML=(ROOT/"static/index.html").read_text()
def test_shell_v65():
    assert "SHELL_VERSION = 68" in MAIN and "SHELL_VERSION = 68" in JS
    assert "twinvisit-shell-v68" in SW and "/app.js?v=68" in SW and "/app.js?v=68" in HTML
    assert "build v68" in HTML
def test_listen_never_strips_unlocked_src():
    # v64 root: listenOnce removeAttribute("src") re-locked iOS element
    assert 'unlockedAudio.removeAttribute("src")' not in JS
    assert "NEVER strip src" in JS
def test_hear_again_always_after_voice():
    assert "Hear Maya again" in JS and "Hear your clone again" in JS
    assert "hearBytes[which] = bytes" in JS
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
    assert "Date.now() + 30000" in JS
    assert "Date.now() + 12000" not in JS
