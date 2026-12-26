"""v117: clean chat UI + broad image detector + loading bubble."""
from pathlib import Path

from app import brain

ROOT = Path(__file__).resolve().parent.parent
MAIN = (ROOT / "app/main.py").read_text()
JS = (ROOT / "static/app.js").read_text()
CSS = (ROOT / "static/style.css").read_text()
HTML = (ROOT / "static/index.html").read_text()


def test_shell_117():
    assert "SHELL_VERSION = 117" in MAIN and "SHELL_VERSION = 117" in JS
    assert "twinvisit-shell-v117" in (ROOT / "static/sw.js").read_text()


def test_clean_chat_ui():
    assert "maya-header-avatar" in HTML and "maya-header-text" in HTML
    assert "Demo clone" in HTML and 'id="demo-memory-indicator"' in HTML
    assert 'placeholder="Message Maya…"' in HTML
    assert "v117 clean chat UI" in CSS
    assert "border-bottom-right-radius: 6px" in CSS  # user tail
    assert "#demo-send" in CSS and "var(--gold)" in CSS


def test_image_phrasings():
    yes = ["Generate an image of a cat", "draw a cat", "cat image",
           "image of a fox", "send me a photo of sunset",
           "I need a poster for my shop", "can you draw a dog",
           "make wallpaper mountains", "show picture of beach",
           "photo please", "bomma cheyyi cat", "paint sunset",
           "logo for TwinVisit", "create avatar girl",
           "give me pic of Hyderabad", "sketch me a dog",
           "Maya image generate cheyyi", "image cat",
           "generate image cat", "picture of my house please"]
    for q in yes:
        assert brain.is_image_request(q), q
    no = ["how to draw a cat", "what is an image",
          "explain this image", "read this photo",
          "what is a cat", "tell me the news"]
    for q in no:
        assert not brain.is_image_request(q), q


def test_image_loading_bubble():
    assert "Making your image…" in JS
    assert "imageAsk" in JS
