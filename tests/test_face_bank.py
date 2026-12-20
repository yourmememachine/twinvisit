"""Face bank: real frames cut from the owner's enrollment video,
served owner-only with validated names; guided enrollment prompts."""
import subprocess
from pathlib import Path

import pytest

from app import facebank

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()
HTML = (ROOT / "static/index.html").read_text()
MAIN = (ROOT / "app/main.py").read_text()


def _synthetic_video(path: Path, secs=20):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
         "-i", f"testsrc2=size=640x480:rate=10:duration={secs}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True, timeout=120)


def test_build_bank_from_video(tmp_path):
    video = tmp_path / "video.mp4"
    _synthetic_video(video)
    manifest = facebank.build_bank(video, tmp_path)
    assert manifest is not None
    assert manifest["size"] == 512
    for name in ("neutral", "smile", "happy", "surprised", "sad",
                 "thinking", "stern", "blink"):
        assert (tmp_path / "face-bank" / f"{name}.jpg").exists(), name
    assert 8 <= len(manifest["visemes"]) <= 24
    assert manifest["masks"]["mouth"]["w"] > 0
    assert facebank.has_bank(tmp_path)


def test_build_bank_rejects_short_or_missing(tmp_path):
    assert facebank.build_bank(tmp_path / "nope.mp4", tmp_path) is None
    video = tmp_path / "short.mp4"
    _synthetic_video(video, secs=3)
    assert facebank.build_bank(video, tmp_path) is None


def test_frame_name_validation():
    for good in ("neutral.jpg", "smile.jpg", "blink.jpg", "viseme-00.jpg",
                 "viseme-23.jpg"):
        assert facebank.NAME_OK.match(good), good
    for bad in ("../sample.webm", "sample.webm", "manifest.json",
                "viseme-1.jpg", "viseme-99.jpg", "..%2fneutral.jpg",
                "neutral.jpg/extra", ""):
        assert not facebank.NAME_OK.match(bad), bad


def test_endpoints_owner_only_and_no_sample_exposure():
    assert '"/api/clones/{clone_id}/face-bank"' in MAIN
    assert '"/api/clones/{clone_id}/face-bank/{name}"' in MAIN
    assert "facebank.NAME_OK.match(name)" in MAIN
    assert "_own_clone(clone_id, user)" in MAIN
    assert "has_face_bank" in MAIN


def test_guided_enrollment_and_compositor():
    for prompt in ("Look calmly at the camera", "Big happy smile",
                   "Look surprised", "Look sad", "Blink slowly",
                   "guide-banner", "guide-instruction", "guide-progress",
                   "More light on your face", "Move closer",
                   "record-retake", "sampleFace", "micLevel", "I can hear you",
                   "I could not hear your voice", "Face the camera straight"):
        assert prompt in JS, prompt
    assert "expression_windows" in JS and "expression_windows" in MAIN
    assert "record-quick" in HTML and "Quick mode" in HTML
    assert "too dark" in JS  # plain quality gate
    assert "drawBankFace" in JS and "loadFaceBank" in JS
    assert "visemeIndex" in JS
    # fallback to the video loop stays
    assert "startPortraitRenderer" in JS
