"""v60: Maya captions removed; clone captions off by default."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "static/index.html").read_text()
JS = (ROOT / "static/app.js").read_text()
CSS = (ROOT / "static/style.css").read_text()
MAIN = (ROOT / "app/main.py").read_text()
SW = (ROOT / "static/sw.js").read_text()


def test_maya_has_no_caption_element_or_toggle():
    assert 'id="demo-caption"' not in HTML
    assert 'id="demo-captions"' not in HTML
    assert "demo-caption" not in JS
    assert "demo-captions" not in JS
    assert "#demo-caption" not in CSS


def test_maya_speaking_never_forces_captions_on():
    # Voice/mic failure paths must not resurrect caption text.
    assert 'classList.add("captions-on")' not in JS


def test_clone_captions_off_by_default_toggle_kept():
    assert "let captionsOn = false;" in JS
    assert 'localStorage.getItem("twinvisit-captions")' not in JS
    assert 'id="chat-captions"' in HTML
    assert '$("chat-captions").addEventListener("click", toggleCaptions);' in JS
    assert "body:not(.captions-on) #chat-caption" in CSS


def test_shell_v60_everywhere():
    assert "SHELL_VERSION = 135" in MAIN and "SHELL_VERSION = 135" in JS
    assert "twinvisit-shell-v135" in SW
    assert "/app.js?v=135" in SW and "/style.css?v=135" in SW
    assert "/app.js?v=135" in HTML and "/style.css?v=135" in HTML
