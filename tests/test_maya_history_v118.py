from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()
MAIN = (ROOT / "app/main.py").read_text()
BRAIN = (ROOT / "app/brain.py").read_text()
HTML = (ROOT / "static/index.html").read_text()

def test_persistent_history_80_kept_40_sent():
    assert 'DEMO_HISTORY_KEY = "twinvisit_maya_history_v1"' in JS
    assert "MAX_HISTORY_TURNS = 80" in JS
    assert "MAX_HISTORY_SENT = 40" in JS
    assert "localStorage.setItem(DEMO_HISTORY_KEY" in JS
    assert "history: demoHistoryForSend()" in JS
    assert "demoHistory.slice(-12)" not in JS

def test_replay_and_forget_clears():
    assert "function replayDemoHistory()" in JS
    assert "replayDemoHistory(); // past chats" in JS
    assert "localStorage.removeItem(DEMO_HISTORY_KEY)" in JS
    assert "clearDemoHistory(); // on-device" in JS

def test_server_accepts_40_brain_uses_50():
    assert "max_length=40" in MAIN
    assert "(body.history or [])[-40:]" in MAIN
    assert "history[-50:]" in BRAIN

def test_privacy_copy_and_shell():
    assert "kept on this device" in HTML
    assert "SHELL_VERSION = 122" in MAIN and "SHELL_VERSION = 122" in JS

def test_history_recall_not_searched_or_denied():
    assert "code-word recall" in BRAIN
    assert "ARE known to you" in BRAIN

def test_deterministic_recall():
    from app import brain
    h = [("you", "My secret code word is BANANA42, remember it."),
         ("maya", "Got it.")] + [("you", f"filler {i}") for i in range(38)]
    out = brain.answer("Maya", [], "What is my secret code word?",
                       history=h, demo=True, reply_language="en-US")
    assert out == "Your secret code word is BANANA42."
