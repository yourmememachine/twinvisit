"""The clone speaks in the owner's own voice.

Routes, owner-configured, cloned voice first:

1. Fast local clone (TWINVISIT_CLONE_FAST=1): a resident worker
   (app/clone_worker.py, voice venv) recolours a local base voice
   into the owner's timbre from their own sample. Measured on
   this VM: ~3-4s per sentence warm, any of en/es/fr/hi/te,
   nothing uploaded. This is the primary voice on the call.
2. Free/paid voice API shape (env key only): ElevenLabs /
   Cartesia, a voice the owner created from their own sample.
3. Local F5-TTS (TWINVISIT_F5_TTS=1): zero-shot clone, highest
   fidelity, but minutes per sentence on this CPU — a slow
   replay route, never the live voice.

Optional GPU worker (app/gpu_worker.py): dormant unless the
owner sets TWINVISIT_GPU_URL + TWINVISIT_GPU_KEY in the hidden
server env. Tried first, any failure falls back to the routes
below; a clone's sample is sent only under explicit opt-in.

Generic device speech is only a labelled fallback when the
cloned route fails. Cached by text hash forever; sample and
generated audio are owner-only, deletable with the clone/account,
and never train public models.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from . import audio_mark, db, gpu_worker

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
    elif which == "clone-fast":
        parts = [which, "piper+tonecolor-v4-prosody-rms-actualsrc-tau03",
                 _sample_identity(sample_path)]
        if sample_path is None:
            # Demo voice identity (ref_text carries the demo voice
            # fingerprint, e.g. hfc_female v4): a voice change must
            # bust cached Maya audio, never serve the old voice.
            parts.append(hashlib.sha256(
                (ref_text or "").encode()).hexdigest()[:16])
    elif which == "f5-local":
        parts = [which, "F5TTS_v1_Base",
                 hashlib.sha256(_F5_SCRIPT.encode()).hexdigest()[:16],
                 _sample_identity(sample_path),
                 hashlib.sha256((ref_text or "").encode()).hexdigest()]
    else:
        parts = [which]
    gpu = gpu_worker.fingerprint()
    if gpu:
        # GPU route configured: cached CPU audio must not mask it
        # (and removing the GPU config busts back to CPU audio).
        parts.append(gpu)
    parts.append("aac-44k-v5-loud14")  # iPhone-safe delivery format
    return "\n".join(parts)


def cache_key(clone_id: int, text: str,
              sample_path: str | None = None,
              ref_text: str = "", lang: str = "en-US",
              emotion: str = "") -> str:
    # sample_path/ref_text only matter for f5-local (see
    # _provider_fingerprint); request_voice passes both, so an F5
    # sample change cannot serve stale audio. 32 hex chars, as
    # voice_file validates. Language is part of the key: the same
    # words in Hindi and English are different audio.
    fingerprint = _provider_fingerprint(sample_path, ref_text)
    return hashlib.sha256(
        (f"{clone_id}\n{fingerprint}\n{lang}\n{emotion}\n{text.strip()}"
         + ("\nwm1" if audio_mark.enabled() else "")).encode()
    ).hexdigest()[:32]


def _cached_file(clone_id: int, key: str, ready_only: bool = False) -> Path | None:
    # ready_only: a WAV still transcoding to AAC is NOT ready —
    # serving "ready" then 404 on voice-audio left clones silent.
    for suffix in (".m4a", ".mp3") if ready_only else (".m4a", ".mp3", ".wav"):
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
    # Default ON: a server started without the env flag (test
    # launch, VM replacement) must not go silent — that left Maya
    # inaudible on the owner's iPhone at v48. Opt out with =0.
    if os.environ.get("TWINVISIT_CLONE_FAST") != "0":
        return "clone-fast"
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


_WORKER = None
_WORKER_LOCK = threading.Lock()
_WORKER_RESTARTS = 0
_WORKER_LAST_RESTART = 0.0
_WORKER_LAST_ERROR = ""


def worker_status() -> dict:
    """Liveness without starting anything (health must stay fast)."""
    proc = _WORKER
    alive = proc is not None and proc.poll() is None
    return {"provider": provider(), "worker_alive": alive,
            "worker_restarts": _WORKER_RESTARTS,
            "worker_last_error": _WORKER_LAST_ERROR or None}


def ensure_worker_async() -> dict:
    """Restart a dead clone worker in the background, throttled so
    health checks can never spawn a restart storm."""
    global _WORKER_LAST_RESTART
    status = worker_status()
    if status["provider"] != "clone-fast" or status["worker_alive"]:
        return status
    now = time.time()
    if now - _WORKER_LAST_RESTART < 30:
        return {**status, "worker": "restart-throttled"}
    _WORKER_LAST_RESTART = now
    warm_clone_worker()
    return {**status, "worker": "restarting"}


def _clone_worker():
    """The resident fast-clone worker, started once and kept warm
    (model load + warmup is ~30s; sentences after that are ~3s).
    Restarted transparently if it ever dies."""
    global _WORKER
    if _WORKER is not None and _WORKER.poll() is None:
        return _WORKER
    python = os.environ.get(
        "TWINVISIT_CLONE_PYTHON",
        str(Path.home() / "workspace/voice-clone/venv/bin/python"))
    env = {**os.environ, "NO_PROXY": "localhost,127.0.0.1",
           "no_proxy": "localhost,127.0.0.1", "HF_HUB_OFFLINE": "1"}
    proc = subprocess.Popen(
        [python, str(Path(__file__).with_name("clone_worker.py"))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, env=env)
    ready = _read_line(proc, 120)
    if '"ready"' not in ready:
        proc.kill()
        raise RuntimeError("clone worker failed to start")
    global _WORKER_RESTARTS
    if _WORKER is not None:
        _WORKER_RESTARTS += 1
    _WORKER = proc
    return proc


def _synth_clone_fast(sample_path: str, text: str, lang: str,
                      out: Path, emotion: str = "") -> None:
    """One sentence in the owner's cloned voice via the resident
    worker. Serialised: the worker is one process, one sentence
    at a time — the call streams sentence by sentence anyway."""
    with _WORKER_LOCK:
        proc = _clone_worker()
        proc.stdin.write(json.dumps({
            "text": text, "lang": lang, "sample_path": sample_path,
            "out_path": str(out), "emotion": emotion}) + "\n")
        proc.stdin.flush()
        reply = _read_line(proc, 45)
    result = json.loads(reply) if reply else {"ok": False}
    if not result.get("ok"):
        global _WORKER_LAST_ERROR
        _WORKER_LAST_ERROR = str(result.get("error", "no reply"))[:120]
        if proc.poll() is not None:
            globals()["_WORKER"] = None  # next call restarts it
        raise RuntimeError(
            f"clone worker failed: {result.get('error', 'no reply')}")


def warm_clone_worker() -> None:
    """Start the worker at server boot so the first call is fast."""
    if provider() != "clone-fast":
        return
    threading.Thread(target=lambda: _synth_clone_fast_warm(),
                     daemon=True).start()


def _synth_clone_fast_warm() -> None:
    try:
        with _WORKER_LOCK:
            _clone_worker()
    except Exception as exc:
        logger.warning("clone worker warmup failed: %s",
                       type(exc).__name__)


def _prune_failed_jobs() -> None:
    """Bound _JOBS: drop the oldest failed entries beyond the cap.
    Pending entries are never pruned. Caller holds _LOCK; dict
    order is insertion order, and failures re-insert at the end
    (see _run_job_inner), so oldest-first is FIFO by failure."""
    failed = [k for k, state in _JOBS.items() if state == "failed"]
    for stale in failed[:max(0, len(failed) - _MAX_FAILED_JOBS)]:
        _JOBS.pop(stale, None)


def _transcode_aac(wav_path: Path) -> Path:
    """WAV (22.05kHz from the clone worker) -> AAC m4a 44.1kHz.

    iPhone Safari is unreliable with 22.05kHz WAV blobs; AAC in
    an mp4 container is its native format. ffmpeg is free/local.
    On any failure the WAV is kept (still playable elsewhere)."""
    m4a = wav_path.with_suffix(".m4a")
    tmp = wav_path.with_suffix(".m4a.tmp.m4a")
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(wav_path),
             "-af", "loudnorm=I=-14:TP=-2.0:LRA=11,alimiter=limit=0.89",  # -14 LUFS: audible on phone speaker
             "-ar", "44100", "-ac", "1", "-c:a", "aac",
             "-b:a", "64k", "-movflags", "+faststart", str(tmp)],
            timeout=60, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True)
        if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            raise RuntimeError("ffmpeg failed")
        os.replace(tmp, m4a)
        wav_path.unlink(missing_ok=True)
        return m4a
    except Exception as exc:
        logger.warning("aac transcode failed: %s", type(exc).__name__)
        tmp.unlink(missing_ok=True)
        return wav_path


def _mark(path: Path, required: bool = True) -> None:
    """Watermark synthesized speech. A real person's clone is never
    served unmarked; Maya (a sample voice, nobody's) still speaks."""
    if not audio_mark.enabled():
        return
    try:
        audio_mark.embed(path)
    except Exception:
        logger.error("audio watermark failed (required=%s)", required, exc_info=True)
        if required:
            path.unlink(missing_ok=True)
            raise


def _write_wav_as_aac(clone_id: int, key: str, audio: bytes) -> None:
    _marked_wav(clone_id, key, lambda p: p.write_bytes(audio))


def _run_job(clone_id: int, key: str, text: str,
             sample_path: str | None, ref_text: str,
             lang: str = "en-US", emotion: str = "") -> None:
    # Bounded concurrent synthesis; the F5 semaphore (1) still
    # serialises local generation inside this.
    with _VOICE_SEMAPHORE:
        _run_job_inner(clone_id, key, text, sample_path, ref_text, lang, emotion)


def _marked_wav(clone_id: int, key: str, make) -> None:
    """make(path) writes speech to a private name; it is marked
    before it takes a name voice_file() can serve."""
    part = cache_dir() / f"clone{clone_id}-{key}.part.wav"
    final = cache_dir() / f"clone{clone_id}-{key}.wav"
    try:
        make(part)
        _mark(part, required=clone_id != 0)
        part.replace(final)
    finally:
        part.unlink(missing_ok=True)
    _transcode_aac(final)


def _run_job_inner(clone_id: int, key: str, text: str,
                   sample_path: str | None, ref_text: str,
                   lang: str = "en-US", emotion: str = "") -> None:
    which = None
    try:
        which = provider()
        gpu_audio = gpu_worker.generate_voice(
            text, lang, emotion,
            sample_path=sample_path if clone_id != 0 else None)
        if gpu_audio:
            # Same marked path as every route: watermark burned
            # before the file takes a servable name.
            _write_wav_as_aac(clone_id, key, gpu_audio)
        elif which == "elevenlabs":
            audio = _synth_elevenlabs(text)
            if audio_mark.enabled():
                _marked_wav(clone_id, key, lambda p: p.write_bytes(audio))
            else:
                (cache_dir() / f"clone{clone_id}-{key}.mp3").write_bytes(audio)
        elif which == "cartesia":
            audio = _synth_cartesia(text)
            _write_wav_as_aac(clone_id, key, audio)
        elif which == "gemini-tts":
            audio = _synth_gemini_tts(text)
            _write_wav_as_aac(clone_id, key, audio)
        elif which == "groq-tts":
            audio = _synth_groq_tts(text)
            _write_wav_as_aac(clone_id, key, audio)
        elif which == "clone-fast" and (sample_path or clone_id == 0):
            _marked_wav(clone_id, key, lambda p: _synth_clone_fast(
                sample_path or "", text, lang, p, emotion))
        elif which == "f5-local" and sample_path:
            with _F5_SEMAPHORE:
                _marked_wav(clone_id, key, lambda p: _synth_f5(
                    sample_path, ref_text, text, p))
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
                  sample_path: str | None, ref_text: str,
                  lang: str = "en-US", wait_seconds: float = 0,
                  emotion: str = "") -> dict:
    """Start (or find) cloned-voice audio for one reply.

    With wait_seconds, block until the audio is ready (the fast
    clone lands in ~3-4s) so the call screen can play it at once
    instead of polling."""
    key = cache_key(clone_id, text, sample_path, ref_text, lang, emotion)
    if _cached_file(clone_id, key, ready_only=True):
        return {"status": "ready", "key": key, "provider": provider()}
    if provider() is None and not gpu_worker.available():
        return {"status": "unavailable", "key": key, "provider": None,
                "detail": "No cloned-voice route is configured yet; "
                          "replies use a labelled backup voice."}
    with _LOCK:
        state = _JOBS.get(key)
        if state != "pending":
            _JOBS[key] = "pending"
            threading.Thread(
                target=_run_job,
                args=(clone_id, key, text, sample_path, ref_text, lang, emotion),
                daemon=True).start()
            state = "pending"
    if wait_seconds > 0 and state == "pending":
        import time
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if _cached_file(clone_id, key, ready_only=True):
                return {"status": "ready", "key": key,
                        "provider": provider()}
            with _LOCK:
                if _JOBS.get(key) == "failed":
                    return {"status": "failed", "key": key,
                            "provider": provider()}
            time.sleep(0.15)
    return {"status": state, "key": key, "provider": provider()}


def job_failed(key: str) -> bool:
    with _LOCK:
        return _JOBS.get(key) == "failed"


def _read_line(proc, seconds: float) -> str:
    """readline() with a deadline. A hung worker is killed (readline
    then returns "") instead of holding _WORKER_LOCK forever."""
    timer = threading.Timer(seconds, lambda: getattr(proc, "kill", lambda: None)())
    timer.daemon = True
    timer.start()
    try:
        return proc.stdout.readline()
    finally:
        timer.cancel()


def voice_file(clone_id: int, key: str) -> Path | None:
    if not all(c in "0123456789abcdef" for c in key) or len(key) != 32:
        return None
    path = _cached_file(clone_id, key)
    # A WAV whose AAC transcode is still running must not be served
    # yet: iPhone Safari is unreliable with 22.05kHz WAV blobs.
    if path is not None and path.suffix == ".wav":
        with _LOCK:
            if _JOBS.get(key) == "pending":
                return None
    return path


def delete_clone_voice(clone_id: int) -> None:
    for path in cache_dir().glob(f"clone{clone_id}-*"):
        try:
            path.unlink()
        except OSError:
            pass


def purge_voiceprints() -> None:
    """Drop speaker embeddings and reference audio with no live sample."""
    conn = db.connect()
    try:
        paths = [r[0] for r in conn.execute(
            "SELECT voice_sample_path FROM clones WHERE voice_sample_path IS NOT NULL")]
    finally:
        conn.close()
    live = set()
    for sample in paths:
        try:
            live.add(hashlib.sha256(Path(sample).read_bytes()).hexdigest()[:32])
        except OSError:
            pass
    for path in cache_dir().glob("se-v3-*"):
        if path.suffix != ".pth" or path.stem[6:] not in live:
            path.unlink(missing_ok=True)


def purge_orphan_audio() -> None:
    """Remove cached speech whose clone no longer exists."""
    purge_voiceprints()
    conn = db.connect()
    try:
        live = {r[0] for r in conn.execute("SELECT id FROM clones")}
    finally:
        conn.close()
    for path in cache_dir().glob("clone*-*"):
        head = path.name[5:].split("-", 1)[0]
        if head.isdigit() and int(head) != 0 and int(head) not in live:
            path.unlink(missing_ok=True)




# Every picker language with a Piper voice (v97). Punjabi has
# no Piper model: device-voice fallback, never English garble.
CLONE_FAST_LANGUAGES = frozenset({
    "en", "hi", "te", "ta", "ur", "mr", "gu", "kn", "ml", "bn",
    "es", "fr", "de", "it", "pt", "nl", "pl", "tr", "id", "ar",
    "ru", "zh", "ja", "ko"})

def request_demo_voice(text: str, lang: str = "en-US", emotion: str = "") -> dict:
    """Maya demo voice: Piper base only (clone_id 0), no sample,
    no conversion. Cached like clone audio; public demo lines."""
    if provider() == "clone-fast" and not gpu_worker.available() and lang.split("-")[0].lower() not in CLONE_FAST_LANGUAGES:
        # An English Piper voice must not read Tamil or Arabic.
        # The page shows her words on screen instead.
        return {"status": "unavailable", "reason": "language", "provider": "clone-fast"}
    # v3 fingerprint: Telugu Maya converted female (was male
    # venkatesh base) — old cached male clips must never serve.
    fingerprint = ("demo-hfc-female-v4"
                   if lang.split("-")[0].lower() == "en"
                   else "demo-female-all-v5")
    return request_voice(0, text, None, fingerprint, lang=lang, emotion=emotion,
                         wait_seconds=0)  # the page polls


def warm_demo_voice() -> None:
    """Pre-generate Maya's greeting at boot so the first
    tap answers instantly from cache (female hfc_female voice, owner pick C)."""
    if provider() != "clone-fast":
        return
    def _warm():
        for text in ("Hello! I'm Maya, a sample clone. "
                     "Ask me something.",):
            try:
                request_demo_voice(text, lang="en-US")
            except Exception as exc:
                logger.warning("demo voice warmup failed: %s",
                               type(exc).__name__)
    threading.Thread(target=_warm, daemon=True).start()
