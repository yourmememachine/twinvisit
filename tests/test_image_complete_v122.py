"""v122: partial/truncated images are rejected, never cached.

Dilip's screenshot: 'Tiger hunting elephants image' rendered
half photo, half grey — a truncated JPEG stream that v119-v121
accepted on magic bytes and 'repaired' with an end marker.
Validation now requires complete structure + dimensions and a
full ffmpeg decode with no errors; failures retry the next
provider/seed, then painted local art.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

from app import brain

ROOT = Path(__file__).resolve().parent.parent


def _real_jpeg() -> bytes:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi",
         "-i", "testsrc2=size=512x512:rate=1", "-frames:v", "1",
         "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
        capture_output=True, timeout=30)
    assert proc.returncode == 0 and len(proc.stdout) > 8000
    return proc.stdout


needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg required")


@needs_ffmpeg
def test_complete_jpeg_accepted():
    raw = _real_jpeg()
    assert brain._jpeg_dims(raw) == (512, 512)
    assert brain._image_media(raw) == "image/jpeg"


@needs_ffmpeg
def test_half_grey_truncated_jpeg_rejected():
    raw = _real_jpeg()
    half = raw[:len(raw) // 2]
    assert brain._image_media(half) is None
    # The old v119 'repair': appending the end marker must not
    # make a partial scan acceptable.
    assert brain._image_media(half + b"\xff\xd9") is None
    assert brain._image_media(raw[:len(raw) // 4] + b"\xff\xd9") is None


def test_fake_and_tiny_rejected():
    assert brain._image_media(b"\xff\xd8\xff\xe0" + b"x" * 9000
                              + b"\xff\xd9") is None
    assert brain._image_media(b"\xff\xd8\xff\xd9") is None
    assert brain._image_media(b"not an image" * 1000) is None
    assert brain._image_media(b"") is None


def test_png_complete_vs_truncated():
    raw = brain._local_art("ocean sunset v122")
    assert brain._png_dims(raw) == (512, 512)
    assert brain._image_media(raw) == "image/png"
    assert brain._image_media(raw[:len(raw) // 2]) is None
    # Truncated body with a forged IEND still fails full decode.
    forged = raw[:len(raw) // 2] + raw[-12:]
    assert brain._image_media(forged) is None


@needs_ffmpeg
def test_truncated_retries_then_valid_wins(monkeypatch):
    good = _real_jpeg()
    half = good[:len(good) // 2]
    seq = [half, half + b"\xff\xd9", half, good]
    monkeypatch.setattr(brain, "_fetch_image_bytes",
                        lambda url: seq.pop(0))
    brain._IMAGE_CACHE.clear()
    cid, media = brain.generate_image("tiger hunting elephants v122")
    assert cid and media == "image/jpeg"
    raw, _ = brain.cached_image(cid)
    assert raw == good  # the complete image, not a partial


@needs_ffmpeg
def test_all_truncated_falls_back_to_complete_local_art(monkeypatch):
    good = _real_jpeg()
    half = good[:len(good) // 2]
    monkeypatch.setattr(brain, "_fetch_image_bytes",
                        lambda url: half)
    brain._IMAGE_CACHE.clear()
    cid, media = brain.generate_image("a truncated castle v122")
    assert cid and media == "image/png"
    raw, _ = brain.cached_image(cid)
    assert brain._image_media(raw) == "image/png"


@needs_ffmpeg
def test_cached_partial_is_evicted_and_regenerated(monkeypatch):
    good = _real_jpeg()
    brain._IMAGE_CACHE.clear()
    monkeypatch.setattr(brain, "_fetch_image_bytes",
                        lambda url: good)
    cid, media = brain.generate_image("a cached tiger v122")
    assert media == "image/jpeg"
    # Poison the cache like a pre-v122 build could have.
    ts, _raw, _m = brain._IMAGE_CACHE[cid]
    brain._IMAGE_CACHE[cid] = (ts, good[:len(good) // 2], "image/jpeg")
    cid2, media2 = brain.generate_image("a cached tiger v122")
    assert cid2 == cid and media2 == "image/jpeg"
    raw, _ = brain.cached_image(cid)
    assert raw == good


def test_no_repair_code_left_and_shell_122():
    src = (ROOT / "app/brain.py").read_text()
    assert 'raw + b"\\xff\\xd9"' not in src
    assert "SHELL_VERSION = 141" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 141" in (ROOT / "static/app.js").read_text()
    assert "twinvisit-shell-v141" in (ROOT / "static/sw.js").read_text()
