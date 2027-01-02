"""v116: iPhone photo upload — body limit, compression, friendly error."""
from pathlib import Path

from fastapi.testclient import TestClient

from app import brain
from app.main import app

ROOT = Path(__file__).resolve().parent.parent
MAIN = (ROOT / "app/main.py").read_text()
JS = (ROOT / "static/app.js").read_text()


def test_shell_116_and_limits():
    assert "SHELL_VERSION = 139" in MAIN and "SHELL_VERSION = 139" in JS
    assert "twinvisit-shell-v139" in (ROOT / "static/sw.js").read_text()
    assert "_UPLOAD_BODY_LIMIT = 26 * 1024 * 1024" in MAIN
    assert "_UPLOAD_MAX = 25 * 1024 * 1024" in MAIN
    assert 'scope["path"] == "/api/demo/upload"' in MAIN
    assert "Request body too large" not in MAIN


def test_client_compresses_and_friendly_error():
    assert "compressDemoImage" in JS and "createImageBitmap" in JS
    assert "1600" in JS and '"image/jpeg", 0.82' in JS
    assert "That photo was too big for Maya" in JS
    assert "8MB max" not in JS


def test_large_iphone_photo_accepted(monkeypatch):
    seen = {}
    def fake_describe(raw, mime, q, lang):
        seen["size"] = len(raw); seen["mime"] = mime
        return "A big photo."
    monkeypatch.setattr(brain, "describe_image", fake_describe)
    # 6MB JPEG-magic payload: over old 64KB JSON limit and near
    # old 8MB cap; must pass the middleware now.
    raw = b"\xff\xd8\xff\xe0" + b"\x00" * (6 * 1024 * 1024)
    with TestClient(app) as client:
        res = client.post(
            "/api/demo/upload",
            files={"file": ("IMG_0001.jpg", raw, "image/jpeg")},
            data={"question": "what is this", "language": "en-US"})
    assert res.status_code == 200, res.text
    assert res.json()["answer"] == "A big photo."
    assert seen["size"] == len(raw)


def test_oversize_friendly_413():
    raw = b"\xff\xd8\xff\xe0" + b"\x00" * (26 * 1024 * 1024)
    with TestClient(app) as client:
        res = client.post(
            "/api/demo/upload",
            files={"file": ("IMG_0002.jpg", raw, "image/jpeg")},
            data={"question": "", "language": "en-US"})
    assert res.status_code == 413
    assert "too big for Maya" in res.json()["detail"]
