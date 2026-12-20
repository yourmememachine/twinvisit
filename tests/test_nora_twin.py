"""Nora-like twin: expression bank from enrollment, guided
read-aloud, sample-quality rejection, stronger clone strength."""
import struct
from pathlib import Path

from app.main import _sample_voiced_ratio

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()
HTML = (ROOT / "static/index.html").read_text()


def _wav_bytes(amplitude, secs=10, sr=16000):
    import math
    frames = b"".join(
        struct.pack("<h", int(amplitude * math.sin(2 * math.pi * 220 * i / sr)))
        for i in range(sr * secs))
    return (b"RIFF" + struct.pack("<I", 36 + len(frames)) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16)
            + b"data" + struct.pack("<I", len(frames)) + frames)


def test_voiced_ratio_silence_vs_speech():
    assert _sample_voiced_ratio(_wav_bytes(0)) == 0
    assert _sample_voiced_ratio(_wav_bytes(12000)) > 0.9
    assert _sample_voiced_ratio(b"not audio") is None


def test_expression_bank_and_switching():
    for name in ("idle", "smile", "listen", "warm", "laugh", "gentle"):
        assert name in JS
    assert "EXPRESSION_BANK" in JS and "setExpression" in JS
    assert 'setExpression("listen")' in JS
    assert "EMOTION_EXPRESSION" in JS
    assert "blink" in JS


def test_guided_paragraph_and_quality_gate():
    assert "read this paragraph aloud" in HTML
    assert "checkSampleQuality" in JS
    assert "mostly silence" in JS
    main = (ROOT / "app/main.py").read_text()
    assert "_sample_voiced_ratio" in main and "mostly silence" in main


def test_clone_strength_tuned():
    worker = (ROOT / "app/clone_worker.py").read_text()
    assert 'TWINVISIT_CLONE_TAU", "0.4"' in worker
    assert "aac-44k-v3-loudnorm" in (ROOT / "app/voice.py").read_text()
