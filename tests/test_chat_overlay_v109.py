import pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
CSS = (ROOT / "static/style.css").read_text()
JS = (ROOT / "static/app.js").read_text()
MAIN = (ROOT / "app/main.py").read_text()
HTML = (ROOT / "static/index.html").read_text()
SW = (ROOT / "static/sw.js").read_text()

def test_shell_112():
    assert "SHELL_VERSION = 134" in MAIN and "SHELL_VERSION = 134" in JS
    assert "twinvisit-shell-v134" in SW
    assert "/app.js?v=134" in HTML and "/style.css?v=134" in HTML

def test_overlay_above_face_and_keyboard():
    # v109 block must override the old fullscreen display:none:
    # it comes later in the file and re-displays as fixed overlay.
    assert CSS.rindex("body.demo-fullscreen #view-demo .chat-scroll") > \
        CSS.index("body.demo-fullscreen #view-demo .chat-scroll { display: none; }")
    block = CSS[CSS.rindex("/* ===== v109"):]
    assert "display: block" in block
    assert "position: fixed" in block and "z-index: 9" in block
    assert "var(--kb, 0px)" in block  # rides above iOS keyboard
    assert "overflow-y: auto" in block
    assert ":has(#demo-messages:empty)" in block  # face clear when no chat
    assert "#demo-starters" in block  # fine print/starters never cover face

def test_keyboard_repin_scroll():
    assert 'getElementById("demo-scroll")' in JS
    assert "sc.scrollTop = sc.scrollHeight" in JS
