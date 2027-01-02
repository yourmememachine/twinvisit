from pathlib import Path
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT/"static/index.html").read_text(); JS=(ROOT/"static/app.js").read_text()
CSS=(ROOT/"static/style.css").read_text(); BRAIN=(ROOT/"app/brain.py").read_text()

def test_shell_120():
    assert "SHELL_VERSION = 138" in (ROOT/"app/main.py").read_text()
    assert "SHELL_VERSION = 138" in JS
    assert "twinvisit-shell-v138" in (ROOT/"static/sw.js").read_text()

def test_tabs_and_home_icon():
    for i in ("maya-tab-chat","maya-tab-call","welcome-chat","home-maya-chat"):
        assert f'id="{i}"' in HTML
    assert 'openMaya("chat")' in JS and 'openMaya("call")' in JS
    assert "maya-chat-mode" in CSS and "maya-chat-mode" in JS

def test_never_busy_local_art_fallback():
    from app import brain
    with patch.object(brain, "_fetch_image_bytes", side_effect=OSError("407")):
        cid, media = brain.generate_image("a purple elephant v120 test")
    assert cid and media == "image/png"
    raw, m = brain.cached_image(cid)
    assert raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) > 8000
    assert "busy right now" not in BRAIN

def test_local_art_valid_png():
    from app import brain
    raw = brain._local_art("ocean sunset")
    assert raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) > 8000
