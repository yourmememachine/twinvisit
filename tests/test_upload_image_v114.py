"""v114: image generation detector/fallback + upload reading."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN = (ROOT / "app/main.py").read_text()
JS = (ROOT / "static/app.js").read_text()
HTML = (ROOT / "static/index.html").read_text()

from app import brain
from app.main import _sniff_upload, _extract_upload_text


def test_shell_114():
    assert "SHELL_VERSION = 141" in MAIN
    assert "SHELL_VERSION = 141" in JS
    assert "twinvisit-shell-v141" in (ROOT / "static/sw.js").read_text()


def test_image_detector_broad():
    for q in ("Generate an image of a cat", "draw a cat",
              "paint a sunset", "sketch me a dog",
              "make a picture of a cat", "image of a fox"):
        assert brain.is_image_request(q), q
    assert not brain.is_image_request("how to draw a cat")
    assert not brain.is_image_request("what is a cat")


def test_image_provider_fallback():
    assert "model=flux" in MAIN and "model=turbo" in MAIN
    assert "Making your image" in JS
    assert "retried" in JS


def test_upload_sniff_magic():
    assert _sniff_upload(b"\xff\xd8\xff\xe0x", "a.bin") == "image/jpeg"
    assert _sniff_upload(b"\x89PNG\r\n\x1a\nx", "a.png") == "image/png"
    assert _sniff_upload(b"%PDF-1.4 x", "a.pdf") == "pdf"
    assert _sniff_upload(b"hello world", "a.txt") == "text"
    assert _sniff_upload(b"MZ\x90\x00evil", "a.txt") is None
    assert _sniff_upload(b"PK\x03\x04x", "a.zip") is None


def test_upload_text_extract():
    assert _extract_upload_text("text", b"hello Maya") == "hello Maya"


def test_upload_ui_and_endpoint():
    assert 'id="demo-upload"' in HTML and 'id="demo-file"' in HTML
    assert "demoSendUpload" in JS and "upload-preview" in JS
    assert '"/api/demo/upload"' in MAIN
    assert "_UPLOAD_MAX = 25 * 1024 * 1024" in MAIN
    assert "describe_image" in (ROOT / "app/brain.py").read_text()
