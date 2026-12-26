from pathlib import Path
from app import brain
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()
MAIN = (ROOT / "app/main.py").read_text()

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 9000 + b"\xff\xd9"

def test_generate_caches_and_serves(monkeypatch):
    calls = []
    monkeypatch.setattr(brain, "_fetch_url",
                        lambda url, timeout=8: calls.append(url) or JPEG)
    brain._IMAGE_CACHE.clear()
    cid, media = brain.generate_image("a red kite v119")
    assert cid and media == "image/jpeg" and len(calls) == 1
    cid2, _ = brain.generate_image("a red kite v119")  # cache hit
    assert cid2 == cid and len(calls) == 1
    raw, media2 = brain.cached_image(cid)
    assert raw == JPEG and media2 == "image/jpeg"

def test_truncated_rejected_then_retry(monkeypatch):
    seq = [b"not an image", JPEG]  # invalid first, valid second
    monkeypatch.setattr(brain, "_fetch_url",
                        lambda url, timeout=8: seq.pop(0))
    brain._IMAGE_CACHE.clear()
    cid, media = brain.generate_image("a blue boat v119")
    assert cid and media == "image/jpeg"

def test_all_fail_honest_no_broken_img(monkeypatch):
    def boom(url, timeout=8): raise OSError("down")
    monkeypatch.setattr(brain, "_fetch_url", boom)
    brain._IMAGE_CACHE.clear()
    out = brain.answer("Maya", [], "Generate an image of a castle v119",
                       demo=True, reply_language="en-US")
    assert "/api/demo/image" not in out and "busy" in out

def test_client_retry3_and_shell():
    assert "n < 3" in JS and "imageAsk ? 120000" in JS
    assert "(?:id|prompt)=" in JS
    assert "brain.cached_image(id)" in MAIN
    assert "SHELL_VERSION = 119" in MAIN and "SHELL_VERSION = 119" in JS
