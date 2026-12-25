"""Server ASR fallback for the mic (free, local, transient).

Browser speech recognition is the fast path, but iOS Safari
refuses it entirely when Dictation is off
(service-not-allowed) and for some languages. Then the page
records the question and posts it here; a resident
faster-whisper worker (voice venv) transcribes it on this
machine. Audio lives in a temp file for seconds and is
deleted — never stored, never uploaded anywhere else.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

_WORKER = None
_LOCK = threading.Lock()
MAX_ASR_BYTES = 8 * 1024 * 1024


def _worker():
    global _WORKER
    if _WORKER is not None and _WORKER.poll() is None:
        return _WORKER
    python = os.environ.get(
        "TWINVISIT_CLONE_PYTHON",
        str(Path.home() / "workspace/voice-clone/venv/bin/python"))
    env = {**os.environ, "NO_PROXY": "localhost,127.0.0.1",
           "no_proxy": "localhost,127.0.0.1", "HF_HUB_OFFLINE": "1"}
    proc = subprocess.Popen(
        [python, str(Path(__file__).with_name("asr_worker.py"))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, env=env)
    ready = _read_line(proc, 180)
    if '"ready"' not in ready:
        proc.kill()
        raise RuntimeError("asr worker failed to start")
    _WORKER = proc
    return proc


def _read_line(proc, seconds: float) -> str:
    timer = threading.Timer(
        seconds, lambda: getattr(proc, "kill", lambda: None)())
    timer.daemon = True
    timer.start()
    try:
        return proc.stdout.readline()
    finally:
        timer.cancel()


def warm_asr_worker() -> None:
    threading.Thread(target=_warm, daemon=True).start()


def _warm() -> None:
    try:
        with _LOCK:
            _worker()
    except Exception as exc:
        logger.warning("asr worker warmup failed: %s",
                       type(exc).__name__)


def transcribe(audio: bytes, lang: str = "", force: bool = False) -> dict:
    """Bytes (Safari mp4/aac, webm/opus, wav) -> {text, language}.

    ffmpeg decodes to 16kHz wav first; whisper never sees the
    browser container. Raises RuntimeError on any failure so the
    route can answer honestly instead of inventing text."""
    if not audio or len(audio) > MAX_ASR_BYTES:
        raise RuntimeError("audio size")
    with tempfile.TemporaryDirectory(prefix="twinvisit-asr-") as tmp:
        src = Path(tmp) / "in.bin"
        wav = Path(tmp) / "in.wav"
        src.write_bytes(audio)
        proc = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(src),
             "-ar", "16000", "-ac", "1", "-t", "30", str(wav)],
            timeout=30, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        if proc.returncode != 0 or not wav.exists() \
                or wav.stat().st_size < 2000:
            raise RuntimeError("audio decode")
        with _LOCK:  # one resident model, one question at a time
            worker = _worker()
            worker.stdin.write(json.dumps(
                {"path": str(wav), "lang": lang or "", "force": force}) + "\n")
            worker.stdin.flush()
            reply = _read_line(worker, 90)
        result = json.loads(reply) if reply else {"ok": False}
        if not result.get("ok"):
            if worker.poll() is not None:
                globals()["_WORKER"] = None
            raise RuntimeError(
                f"asr failed: {result.get('error', 'no reply')}")
        return {"text": (result.get("text") or "").strip(),
                "language": result.get("language") or ""}
