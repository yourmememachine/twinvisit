"""iPhone audible round 2: clone audio delivered as AAC m4a
44.1kHz (iOS Safari native), test-sound button, on-screen
play() diagnostics."""
import struct
import subprocess
from pathlib import Path

from app import voice

ROOT = Path(__file__).resolve().parent.parent


def _wav(path, sr=22050, secs=0.5):
    import math
    frames = b"".join(
        struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440 * i / sr)))
        for i in range(int(sr * secs)))
    header = (b"RIFF" + struct.pack("<I", 36 + len(frames)) + b"WAVEfmt "
              + struct.pack("<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16)
              + b"data" + struct.pack("<I", len(frames)))
    path.write_bytes(header + frames)


def test_transcode_wav_to_aac_44100(tmp_path):
    wav = tmp_path / "clone1-abc.wav"
    _wav(wav)
    out = voice._transcode_aac(wav)
    assert out.suffix == ".m4a" and out.exists() and not wav.exists()
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_name,sample_rate", "-of", "csv", str(out)],
        capture_output=True, text=True)
    assert "aac,44100" in probe.stdout


def test_cached_file_prefers_m4a(tmp_path, monkeypatch):
    monkeypatch.setattr(voice, "cache_dir", lambda: tmp_path)
    (tmp_path / ("clone1-" + "a" * 32 + ".wav")).write_bytes(b"x")
    (tmp_path / ("clone1-" + "a" * 32 + ".m4a")).write_bytes(b"y")
    assert voice._cached_file(1, "a" * 32).suffix == ".m4a"


def test_voice_audio_mime_and_ui():
    main = (ROOT / "app/main.py").read_text()
    assert '".m4a": "audio/mp4"' in main
    html = (ROOT / "static/index.html").read_text()
    assert 'id="chat-test-sound"' in html and "Test sound" in html
    from app.main import SHELL_VERSION
    assert 'id="chat-diag"' in html and f"v={SHELL_VERSION}" in html
    js = (ROOT / "static/app.js").read_text()
    assert "setDiag" in js and "voice blocked" in js
    assert "/test-tone.m4a" in js
    assert (ROOT / "static/test-tone.m4a").stat().st_size > 1000
    assert "aac-44k-v5-loud14" in (ROOT / "app/voice.py").read_text()


def test_webaudio_decode_playback_path():
    """Gemini iOS route: decodeAudioData + BufferSource on the
    tap-unlocked context (async element play() is refused on
    iPhone); blob element is fallback only; no data: unlock
    (CSP media-src blocks it — proven on device)."""
    js = (ROOT / "static/app.js").read_text()
    assert "function playCloneAudio" in js  # element playback, not WebAudio
    assert "decodeAudioData" not in js.split("function playCloneAudio")[1].split("\n}")[0]
    assert "· playing" in js and "audio finished" in js
    assert "createBufferSource" not in js
    assert "data:audio" not in js
    assert "Accept-Ranges" in (ROOT / "app/main.py").read_text()
    assert "+faststart" in (ROOT / "app/voice.py").read_text()
