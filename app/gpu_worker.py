"""Optional GPU voice/face worker hook — dormant by default.

Nothing runs until the owner sets both env vars in the hidden
server environment (never in code, never in the repo):

    TWINVISIT_GPU_URL=https://<gpu-host>
    TWINVISIT_GPU_KEY=<secret>

Checked rules:
- HTTPS only, except plain HTTP to loopback (a local GPU box).
- Bearer auth always; no key configured means no call at all.
- No redirects (a redirect could leak the key to another host),
  bounded timeout, bounded response size, magic-byte validation.
- Any failure returns None and the caller falls back to the
  free CPU voice. The GPU route can never silence Maya/a clone.
- A real clone's voice sample is NEVER sent unless the owner
  explicitly sets TWINVISIT_GPU_SEND_SAMPLE=1. Without that,
  only the Maya demo voice (nobody's sample) may use the GPU.
- Audio returned here still goes through the normal watermark
  path in app/voice.py before it can be served.
- No provider/model names in any user-facing copy; logs carry
  only the failure type, never the URL, key, or text.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

_MAX_AUDIO_BYTES = 8 * 1024 * 1024
_MAX_VIDEO_BYTES = 64 * 1024 * 1024
_MAX_SAMPLE_BYTES = 2 * 1024 * 1024
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def _config() -> tuple[str, str] | None:
    url = os.environ.get("TWINVISIT_GPU_URL", "").strip().rstrip("/")
    key = os.environ.get("TWINVISIT_GPU_KEY", "").strip()
    if not url or not key:
        return None
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" and parsed.hostname:
        pass
    elif parsed.scheme == "http" and parsed.hostname in _LOOPBACK:
        pass
    else:
        logger.warning("gpu worker disabled: URL must be https "
                       "(http only for loopback)")
        return None
    if parsed.username or parsed.password or parsed.query:
        logger.warning("gpu worker disabled: URL must not carry "
                       "credentials or a query string")
        return None
    return url, key


def available() -> bool:
    return _config() is not None


def fingerprint() -> str:
    """Cache-busting identity when the GPU route is configured.
    Hash of the endpoint only — never the key, never the raw URL
    in a cache key that could be guessed from."""
    config = _config()
    if config is None:
        return ""
    digest = hashlib.sha256(config[0].encode()).hexdigest()[:16]
    sample = "sample" if os.environ.get(
        "TWINVISIT_GPU_SEND_SAMPLE") == "1" else "demo-only"
    return f"gpu-worker-v1:{digest}:{sample}"


def _timeout(name: str, default: float, cap: float) -> float:
    try:
        return min(cap, max(1.0, float(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _post(path: str, payload: dict, timeout: float,
          max_bytes: int) -> bytes | None:
    config = _config()
    if config is None:
        return None
    url, key = config
    req = urllib.request.Request(
        f"{url}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}",
                 "Accept": "audio/wav, video/mp4"},
        method="POST")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as res:
            if res.status != 200:
                return None
            body = res.read(max_bytes + 1)
    except Exception as exc:
        # Type only: never URL, key, or text in logs.
        logger.warning("gpu worker %s failed: %s",
                       path, type(exc).__name__)
        return None
    if not body or len(body) > max_bytes:
        return None
    return body


def generate_voice(text: str, language: str = "en-US",
                   emotion: str = "",
                   sample_path: str | None = None) -> bytes | None:
    """WAV bytes from the GPU worker, or None -> CPU fallback.

    sample_path is only read/sent under the explicit owner
    opt-in; callers pass it only for real clones."""
    if _config() is None or not text.strip():
        return None
    payload: dict = {"text": text[:500], "language": language,
                     "emotion": emotion or "neutral"}
    if sample_path:
        if os.environ.get("TWINVISIT_GPU_SEND_SAMPLE") != "1":
            return None  # clone sample stays on this server
        try:
            raw = Path(sample_path).read_bytes()
        except OSError:
            return None
        if not raw or len(raw) > _MAX_SAMPLE_BYTES:
            return None
        payload["sample_b64"] = base64.b64encode(raw).decode()
    body = _post("/voice", payload,
                 _timeout("TWINVISIT_GPU_VOICE_TIMEOUT", 8, 20),
                 _MAX_AUDIO_BYTES)
    if body is None or len(body) < 44 \
            or body[:4] != b"RIFF" or body[8:12] != b"WAVE":
        return None
    return body


def generate_face_video(audio_bytes: bytes,
                        face_ref: str) -> bytes | None:
    """MP4 bytes from the GPU worker, or None. Dormant hook:
    no caller yet — the still-face renderer stays primary until
    a GPU is actually connected and proven on a real phone.
    Callers must burn the watermark into every frame before
    serving; this hook never serves anything by itself."""
    if _config() is None or not audio_bytes or not face_ref:
        return None
    if len(audio_bytes) > _MAX_AUDIO_BYTES:
        return None
    body = _post("/video", {
        "audio_b64": base64.b64encode(audio_bytes).decode(),
        "face_ref": face_ref[:200],
    }, _timeout("TWINVISIT_GPU_VIDEO_TIMEOUT", 25, 60),
        _MAX_VIDEO_BYTES)
    if body is None or len(body) < 12 or body[4:8] != b"ftyp":
        return None
    return body
