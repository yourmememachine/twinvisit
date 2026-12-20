"""The clone speaks in the owner's own voice.

Two routes, both owner-configured, neither required:

1. Free/paid voice API shape (env key only): ElevenLabs.
   ELEVENLABS_API_KEY + TWINVISIT_ELEVENLABS_VOICE_ID (a voice the
   owner created from their own sample in their own account).
   Seconds per reply.
2. Local F5-TTS (TWINVISIT_F5_TTS=1): zero-shot clone from the
   stored voice sample, fully on this machine, nothing uploaded.
   Measured on this VM at roughly 60-90x realtime — a typical
   reply sentence takes minutes, so it runs as a background job:
   the call speaks instantly in the device voice, and the cloned
   voice note swaps in when ready. Cached by text hash forever.

With neither configured, replies stay in the device voice and the
endpoint says so honestly. The sample and generated audio are
owner-only, deletable with the clone/account, and never train
public models.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import threading
import urllib.request
from pathlib import Path

from . import db

logger = logging.getLogger(__name__)

_JOBS: dict[str, str] = {}  # cache key -> pending|failed
_LOCK = threading.Lock()
_F5_SEMAPHORE = threading.Semaphore(1)  # one local generation at a time
_MAX_FAILED_JOBS = 500


def _voice_concurrency() -> int:
    try:
        return max(1, int(os.environ.get(
            "TWINVISIT_VOICE_CONCURRENCY", "4")))
    except ValueError:
        return 4


# Bounds simultaneous synthesis jobs (threads beyond this wait).
# Read once at import, like the other process-level limits.
_VOICE_SEMAPHORE = threading.Semaphore(_voice_concurrency())


def cache_dir() -> Path:
    folder = db.data_dir() / "voice-cache"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _sample_identity(sample_path: str | None) -> str:
    """Identity of an F5 reference sample: a hash of its bytes, so
    replacing the file at the same path still changes the key.
    Falls back to the path string when the file cannot be read."""
    if not sample_path:
        return "sample:unspecified"
    try:
        digest = hashlib.sha256()
        with open(sample_path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return f"sample:{digest.hexdigest()}"
    except OSError:
        return f"sample-path:{sample_path}"


def _provider_fingerprint(sample_path: str | None = None,
                          ref_text: str = "") -> str:
    """Provider + the voice/model config that shapes the audio.

    Cached audio is only valid for the configuration that made it:
    switching provider, voice, or model must not serve the old
    voice from cache. Defaults mirror the _synth_* functions."""
    which = provider() or "none"
    if which == "elevenlabs":
        parts = [which,
                 os.environ.get("TWINVISIT_ELEVENLABS_VOICE_ID", ""),
                 os.environ.get("TWINVISIT_ELEVENLABS_MODEL",
                                "eleven_multilingual_v2")]
    elif which == "cartesia":
        parts = [which,
                 os.environ.get("TWINVISIT_CARTESIA_VOICE_ID", ""),
                 os.environ.get("TWINVISIT_CARTESIA_MODEL", "sonic-3.6")]
    elif which == "gemini-tts":
        parts = [which,
                 os.environ.get("TWINVISIT_GEMINI_TTS_VOICE", "Kore"),
                 os.environ.get("TWINVISIT_GEMINI_TTS_MODEL",
                                "gemini-2.5-flash-preview-tts")]
    elif which == "groq-tts":
        parts = [which,
                 os.environ.get("TWINVISIT_GROQ_TTS_VOICE", "tara"),
                 os.environ.get("TWINVISIT_GROQ_TTS_MODEL",
                                "canopylabs/orpheus-v1-english")]
    elif which == "f5-local":
        parts = [which, "F5TTS_v1_Base",
                 hashlib.sha256(_F5_SCRIPT.encode()).hexdigest()[:16],
                 _sample_identity(sample_path),
                 hashlib.sha256((ref_text or "").encode()).hexdigest()]
    else:
        parts = [which]
    return "\n".join(parts)


def cache_key(clone_id: int, text: str,
              sample_path: str | None = None,
              ref_text: str = "") -> str:
    # sample_path/ref_text only matter for f5-local (see
    # _provider_fingerprint); request_voice passes both, so an F5
    # sample change cannot serve stale audio. 32 hex chars, as
    # voice_file validates.
    fingerprint = _provider_fingerprint(sample_path, ref_text)
    return hashlib.sha256(
        f"{clone_id}\n{fingerprint}\n{text.strip()}".encode()
    ).hexdigest()[:32]


def _cached_file(clone_id: int, key: str) -> Path | None:
    for suffix in (".mp3", ".wav"):
        path = cache_dir() / f"clone{clone_id}-{key}{suffix}"
        if path.exists() and path.stat().st_size > 0:
            return path
    return None


def provider() -> str | None:
    if os.environ.get("ELEVENLABS_API_KEY") and os.environ.get(
            "TWINVISIT_ELEVENLABS_VOICE_ID"):
        return "elevenlabs"
    if os.environ.get("CARTESIA_API_KEY") and os.environ.get(
            "TWINVISIT_CARTESIA_VOICE_ID"):
        return "cartesia"
    if os.environ.get("TWINVISIT_F5_TTS") == "1":
        return "f5-local"
    # Free natural voices (not the owner's clone): instant, honest
    # fallback while no cloned-voice route is configured.
    if os.environ.get("TWINVISIT_GEMINI_TTS") == "1" and (
            os.environ.get("GEMINI_API_KEY")
            or os.environ.get("GOOGLE_API_KEY")):
        return "gemini-tts"
    if os.environ.get("TWINVISIT_GROQ_TTS") == "1" and \
            os.environ.get("GROQ_API_KEY"):
        return "groq-tts"
    return None


def _synth_elevenlabs(text: str) -> bytes:
    voice_id = os.environ["TWINVISIT_ELEVENLABS_VOICE_ID"]
    req = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
        data=json.dumps({
            "text": text,
            "model_id": os.environ.get(
                "TWINVISIT_ELEVENLABS_MODEL", "eleven_multilingual_v2"),
        }).encode(),
        headers={
            "Content-Type": "application/json",
            "xi-api-key": os.environ["ELEVENLABS_API_KEY"],
            "Accept": "audio/mpeg",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as res:
        return res.read()


def _synth_cartesia(text: str) -> bytes:
    """Cartesia streaming TTS shape (sonic model, cloned voice id
    from the owner's own account). One sentence per request is what
    makes the call feel instant: the first sentence speaks while
    the rest still generate."""
    req = urllib.request.Request(
        "https://api.cartesia.ai/tts/bytes",
        data=json.dumps({
            "model_id": os.environ.get("TWINVISIT_CARTESIA_MODEL", "sonic-3.6"),
            "transcript": text,
            "voice": {"mode": "id",
                      "id": os.environ["TWINVISIT_CARTESIA_VOICE_ID"]},
            "output_format": {"container": "wav", "encoding": "pcm_s16le",
                              "sample_rate": 44100},
        }).encode(),
        headers={
            "Content-Type": "application/json",
            "X-API-Key": os.environ["CARTESIA_API_KEY"],
            "Cartesia-Version": "2024-06-10",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as res:
        return res.read()


def _synth_gemini_tts(text: str) -> bytes:
    """Gemini free-tier TTS, prebuilt voice (not a clone). Free
    limits are small (~10 requests/day), so this is a quality
    fallback, cached per sentence; device voice stays instant."""
    import base64
    import struct
    key = os.environ.get("GEMINI_API_KEY") or os.environ["GOOGLE_API_KEY"]
    model = os.environ.get("TWINVISIT_GEMINI_TTS_MODEL",
                           "gemini-2.5-flash-preview-tts")
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent",
        data=json.dumps({
            "contents": [{"parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {
                    "voiceName": os.environ.get(
                        "TWINVISIT_GEMINI_TTS_VOICE", "Kore")}}},
            },
        }).encode(),
        headers={"Content-Type": "application/json",
                 "x-goog-api-key": key},
        method="POST")
    with urllib.request.urlopen(req, timeout=60) as res:
        payload = json.loads(res.read())
    pcm = base64.b64decode(
        payload["candidates"][0]["content"]["parts"][0]
        ["inlineData"]["data"])
    # Wrap raw 24kHz s16le PCM in a WAV header.
    header = (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
              + struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
              + b"data" + struct.pack("<I", len(pcm)))
    return header + pcm


def _synth_groq_tts(text: str) -> bytes:
    """Groq free-tier Orpheus TTS, prebuilt voice (not a clone),
    200 chars per request — sentence chunking fits it exactly."""
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/audio/speech",
        data=json.dumps({
            "model": os.environ.get("TWINVISIT_GROQ_TTS_MODEL",
                                    "canopylabs/orpheus-v1-english"),
            "input": text[:200],
            "voice": os.environ.get("TWINVISIT_GROQ_TTS_VOICE", "tara"),
            "response_format": "wav",
        }).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"},
        method="POST")
    with urllib.request.urlopen(req, timeout=60) as res:
        return res.read()


_F5_SCRIPT = '''
import sys, torch
torch.set_num_threads(4)
import torchaudio, soundfile as sf
def _load(path, *a, **k):
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    return torch.from_numpy(data.T.copy()), sr
torchaudio.load = _load
from f5_tts.api import F5TTS
import numpy as np
ref, ref_text, gen_text, out = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
tts = F5TTS(model="F5TTS_v1_Base", device="cpu")
wav, sr, _ = tts.infer(ref_file=ref, ref_text=ref_text, gen_text=gen_text,
                       nfe_step=16, cfg_strength=2.0, seed=42)
sf.write(out, np.asarray(wav, dtype=np.float32), sr)
'''


def _synth_f5(sample_path: str, ref_text: str, text: str, out: Path) -> None:
    venv_python = os.environ.get(
        "TWINVISIT_F5_PYTHON",
        str(Path.home() / "workspace/voice-clone/venv/bin/python"))
    script = cache_dir() / "f5-synth.py"
    if not script.exists() or script.read_text() != _F5_SCRIPT:
        # Atomic replace: a concurrent job never reads a torn
        # script, and a stale script from an older build is
        # refreshed instead of silently kept.
        tmp = script.with_suffix(".tmp")
        tmp.write_text(_F5_SCRIPT)
        os.replace(tmp, script)
    env = {**os.environ, "NO_PROXY": "localhost,127.0.0.1",
           "no_proxy": "localhost,127.0.0.1",
           "HF_HUB_DISABLE_XET": "1", "HF_HUB_OFFLINE": "1"}
    try:
        timeout = float(os.environ.get("TWINVISIT_F5_TIMEOUT", "1800"))
    except ValueError:
        timeout = 1800.0
    proc = subprocess.run(
        [venv_python, str(script), sample_path, ref_text, text, str(out)],
        env=env, timeout=timeout,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        # Last stderr line only: enough to diagnose (missing
        # model, bad sample) without dumping tracebacks/paths
        # of user content into logs.
        tail = (proc.stderr or "").strip().splitlines()
        logger.warning("f5 synth failed rc=%s: %s", proc.returncode,
                     tail[-1][:200] if tail else "no stderr")
        raise subprocess.CalledProcessError(proc.returncode, proc.args)


def _prune_failed_jobs() -> None:
    """Bound _JOBS: drop the oldest failed entries beyond the cap.
    Pending entries are never pruned. Caller holds _LOCK; dict
    order is insertion order, and failures re-insert at the end
    (see _run_job_inner), so oldest-first is FIFO by failure."""
    failed = [k for k, state in _JOBS.items() if state == "failed"]
    for stale in failed[:max(0, len(failed) - _MAX_FAILED_JOBS)]:
        _JOBS.pop(stale, None)


def _run_job(clone_id: int, key: str, text: str,
             sample_path: str | None, ref_text: str) -> None:
    # Bounded concurrent synthesis; the F5 semaphore (1) still
    # serialises local generation inside this.
    with _VOICE_SEMAPHORE:
        _run_job_inner(clone_id, key, text, sample_path, ref_text)


def _run_job_inner(clone_id: int, key: str, text: str,
                   sample_path: str | None, ref_text: str) -> None:
    which = None
    try:
        which = provider()
        if which == "elevenlabs":
            audio = _synth_elevenlabs(text)
            (cache_dir() / f"clone{clone_id}-{key}.mp3").write_bytes(audio)
        elif which == "cartesia":
            audio = _synth_cartesia(text)
            (cache_dir() / f"clone{clone_id}-{key}.wav").write_bytes(audio)
        elif which == "gemini-tts":
            audio = _synth_gemini_tts(text)
            (cache_dir() / f"clone{clone_id}-{key}.wav").write_bytes(audio)
        elif which == "groq-tts":
            audio = _synth_groq_tts(text)
            (cache_dir() / f"clone{clone_id}-{key}.wav").write_bytes(audio)
        elif which == "f5-local" and sample_path:
            out = cache_dir() / f"clone{clone_id}-{key}.wav"
            with _F5_SEMAPHORE:
                _synth_f5(sample_path, ref_text, text, out)
        else:
            raise RuntimeError("no voice provider")
        with _LOCK:
            _JOBS.pop(key, None)
    except Exception as exc:
        # Provider name + exception type only: never keys or text.
        logger.warning("voice provider %s failed: %s",
                       which or "unknown", type(exc).__name__)
        with _LOCK:
            _JOBS.pop(key, None)  # re-insert at end: FIFO by failure
            _JOBS[key] = "failed"
            _prune_failed_jobs()


def request_voice(clone_id: int, text: str,
                  sample_path: str | None, ref_text: str) -> dict:
    """Start (or find) cloned-voice audio for one reply."""
    key = cache_key(clone_id, text, sample_path, ref_text)
    if _cached_file(clone_id, key):
        return {"status": "ready", "key": key, "provider": provider()}
    if provider() is None:
        return {"status": "unavailable", "key": key, "provider": None,
                "detail": "No cloned-voice route is configured yet; "
                          "replies use the device voice."}
    with _LOCK:
        state = _JOBS.get(key)
        if state != "pending":
            _JOBS[key] = "pending"
            threading.Thread(
                target=_run_job,
                args=(clone_id, key, text, sample_path, ref_text),
                daemon=True).start()
            state = "pending"
    return {"status": state, "key": key, "provider": provider()}


def voice_file(clone_id: int, key: str) -> Path | None:
    if not all(c in "0123456789abcdef" for c in key) or len(key) != 32:
        return None
    return _cached_file(clone_id, key)


def delete_clone_voice(clone_id: int) -> None:
    for path in cache_dir().glob(f"clone{clone_id}-*"):
        try:
            path.unlink()
        except OSError:
            pass
