from pathlib import Path
from app import brain
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()
MAIN = (ROOT / "app/main.py").read_text()

# v122: fixtures must be real, fully decodable images — a fake
# magic-bytes JPEG is now (correctly) rejected as incomplete.
import subprocess as _sp
JPEG = _sp.run(
    ["ffmpeg", "-v", "error", "-f", "lavfi",
     "-i", "testsrc2=size=512x512:rate=1", "-frames:v", "1",
     "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
    capture_output=True, timeout=30).stdout
assert len(JPEG) > 8000

def test_generate_caches_and_serves(monkeypatch):
    calls = []
    monkeypatch.setattr(brain, "_fetch_image_bytes",
                        lambda url: calls.append(url) or JPEG)
    brain._IMAGE_CACHE.clear()
    cid, media = brain.generate_image("a red kite v119")
    assert cid and media == "image/jpeg" and 1 <= len(calls) <= 4  # v120 race
    cid2, _ = brain.generate_image("a red kite v119")  # cache hit
    assert cid2 == cid  # cache hit, no refetch needed
    raw, media2 = brain.cached_image(cid)
    assert raw == JPEG and media2 == "image/jpeg"

def test_truncated_rejected_then_retry(monkeypatch):
    seq = [b"not an image", JPEG]  # invalid first, valid second
    monkeypatch.setattr(brain, "_fetch_image_bytes",
                        lambda url: seq.pop(0))
    brain._IMAGE_CACHE.clear()
    cid, media = brain.generate_image("a blue boat v119")
    assert cid and media == "image/jpeg"

def test_all_fail_honest_no_broken_img(monkeypatch):
    def boom(url): raise OSError("down")
    monkeypatch.setattr(brain, "_fetch_image_bytes", boom)
    brain._IMAGE_CACHE.clear()
    out = brain.answer("Maya", [], "Generate an image of a castle v119",
                       demo=True, reply_language="en-US")
    # v120: never busy — local art fallback always gives an image
    assert "/api/demo/image?id=" in out and "busy" not in out

def test_client_retry3_and_shell():
    assert "n < 3" in JS and "imageAsk ? 120000" in JS
    assert "(?:id|prompt)=" in JS
    assert "brain.cached_image(id)" in MAIN
    assert "SHELL_VERSION = 138" in MAIN and "SHELL_VERSION = 138" in JS
