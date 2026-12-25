"""Keyed spread-spectrum mark for synthesized speech.

Low-level noise, shaped to the speech loudness, repeats every
PERIOD samples; detection folds the file over that period and
correlates. It is evidence that this server made a file, not
tamper-proofing: speed change, heavy filtering or re-recording
through a speaker can remove it.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

from . import db

RATE = 22050
PERIOD = 16384
STRENGTH = 0.05          # about -26 dB under the local speech level
THRESHOLD = 6.0          # detector score, in standard deviations


def enabled() -> bool:
    return os.environ.get("TWINVISIT_AUDIO_WATERMARK", "1") != "0"


def _key() -> bytes:
    env = os.environ.get("TWINVISIT_AUDIO_MARK_KEY")
    if env:
        return env.encode()
    path = db.data_dir() / "audio-mark.key"
    if not path.exists():
        tmp = path.with_name(f".mark-{secrets.token_hex(6)}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, secrets.token_hex(32).encode())
        os.close(fd)
        try:
            os.link(tmp, path)          # never overwrites a key
        except FileExistsError:
            pass
        except OSError:                 # no hard links here
            if not path.exists():
                os.replace(tmp, path)
        tmp.unlink(missing_ok=True)
    os.chmod(path, 0o600)
    return path.read_bytes().strip()


def _sequence() -> np.ndarray:
    seed = int.from_bytes(hashlib.sha256(_key()).digest()[:8], "big")
    spectrum = np.zeros(PERIOD // 2 + 1, complex)
    freqs = np.fft.rfftfreq(PERIOD, 1 / RATE)
    band = (freqs >= 1000) & (freqs <= 6000)
    phases = np.random.default_rng(seed).uniform(0, 2 * np.pi, band.sum())
    spectrum[band] = np.exp(1j * phases)
    seq = np.fft.irfft(spectrum, PERIOD)
    return seq / np.sqrt(np.mean(seq ** 2))


def _decode(path: Path) -> np.ndarray:
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "f32le",
         "-ac", "1", "-ar", str(RATE), "-"],
        capture_output=True, timeout=60, check=True).stdout
    return np.frombuffer(out, dtype="<f4").astype(float)


def _level(x: np.ndarray, width: int = 1024) -> np.ndarray:
    kernel = np.ones(width) / width
    return np.sqrt(np.maximum(np.convolve(x ** 2, kernel, "same"), 0))[:len(x)]


def embed(path: Path) -> None:
    """Mark an audio file in place (rewritten as 16-bit WAV).
    Raises on failure so unmarked speech is never served."""
    x = _decode(path)
    if len(x) < 1024:
        raise RuntimeError("audio too short to mark")
    seq = np.resize(_sequence(), len(x))
    marked = np.clip(x + STRENGTH * _level(x) * seq, -1, 1)
    tmp = path.with_name(path.name + ".marking")
    with wave.open(str(tmp), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes((marked * 32767).astype("<i2").tobytes())
    os.replace(tmp, path)


def score(path: Path) -> float:
    x = _decode(path)
    if len(x) < PERIOD:
        x = np.pad(x, (0, PERIOD - len(x)))
    spectrum = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(len(x), 1 / RATE)
    spectrum[(freqs < 1000) | (freqs > 6000)] = 0
    band = np.fft.irfft(spectrum, len(x))
    level = _level(band)
    flat = band / (level + 0.1 * (level.mean() + 1e-9))
    folded = np.zeros(PERIOD)
    np.add.at(folded, np.arange(len(flat)) % PERIOD, flat)
    corr = np.fft.irfft(np.fft.rfft(folded) *
                        np.conj(np.fft.rfft(_sequence())), PERIOD)
    peak = int(np.argmax(np.abs(corr)))
    rest = np.delete(corr, np.arange(peak - 32, peak + 33) % PERIOD)
    return float(abs(corr[peak]) / (rest.std() + 1e-12))


def self_test() -> bool:
    """One real embed and detect, so a broken ffmpeg shows at boot."""
    try:
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "t.wav"
            noise = np.random.default_rng(0).normal(0, 0.1, RATE * 2)
            with wave.open(str(path), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(RATE)
                out.writeframes((np.clip(noise, -1, 1) * 32767).astype("<i2").tobytes())
            embed(path)
            return score(path) >= THRESHOLD
    except Exception:
        return False


if __name__ == "__main__":
    value = score(Path(sys.argv[1]))
    print(f"score={value:.1f} marked={value >= THRESHOLD}")
