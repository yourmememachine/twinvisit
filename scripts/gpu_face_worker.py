#!/usr/bin/env python3
"""Dormant GPU face worker server (stdlib only, runs on the GPU box).

Implements the contract app/gpu_worker.py already speaks:

    POST /video  Authorization: Bearer <key>
    {"audio_b64": "...", "face_ref": "maya"}  ->  MP4 bytes

Nothing here runs on the main server. On a GPU host (rented pod,
free notebook tunnel, or a local card) the owner sets:

    TWINVISIT_FACE_WORKER_KEY=<secret>          (required, no default)
    TWINVISIT_FACE_DIR=/path/to/faces           (allowlisted portraits)
    TWINVISIT_FACE_CMD=<command template>       (the lip-sync engine)

The command template may use {face} {audio} {out} placeholders, e.g.
a lip-sync inference script that reads a portrait + wav and writes
an mp4. It is split with shlex and run without a shell.

Safety rules, same spirit as the client hook:
- No key configured -> refuses to start. Wrong key -> 401.
- face_ref is an allowlist name, never a path: only files inside
  TWINVISIT_FACE_DIR whose stem matches [a-z0-9_-]+ can be used,
  so a request can never point the engine at arbitrary files.
  Real users' faces are NOT served by this worker until a consent
  + sample-transfer design is approved; demo portrait only.
- Bounded body/audio sizes, bounded engine runtime, temp dir wiped.
- The TwinVisit watermark is burned into every frame with ffmpeg
  before the MP4 leaves this box; if marking fails, nothing is
  returned (never serve an unmarked generated face).
- Logs carry status codes only, never keys, text, or audio.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_MAX_BODY = 12 * 1024 * 1024
_MAX_AUDIO = 8 * 1024 * 1024
_MAX_VIDEO = 64 * 1024 * 1024
_REF_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_FACE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".mp4")


def _key() -> str:
    return os.environ.get("TWINVISIT_FACE_WORKER_KEY", "").strip()


def _face_path(ref: str) -> Path | None:
    if not _REF_RE.match(ref or ""):
        return None
    base = Path(os.environ.get("TWINVISIT_FACE_DIR", "")).expanduser()
    if not base.is_dir():
        return None
    for ext in _FACE_EXTS:
        candidate = (base / f"{ref}{ext}").resolve()
        if candidate.parent == base.resolve() and candidate.is_file():
            return candidate
    return None


def _engine_timeout() -> float:
    try:
        return min(300.0, max(5.0, float(
            os.environ.get("TWINVISIT_FACE_TIMEOUT", "120"))))
    except ValueError:
        return 120.0


def render(face: Path, audio: bytes) -> bytes | None:
    """Run the configured engine, watermark, return MP4 or None."""
    template = os.environ.get("TWINVISIT_FACE_CMD", "").strip()
    if not template:
        return None
    with tempfile.TemporaryDirectory(prefix="tv-face-") as tmp:
        work = Path(tmp)
        audio_path = work / "audio.wav"
        raw_path = work / "raw.mp4"
        marked_path = work / "marked.mp4"
        audio_path.write_bytes(audio)
        try:
            argv = [part.format(face=str(face), audio=str(audio_path),
                                out=str(raw_path))
                    for part in shlex.split(template)]
        except (KeyError, IndexError, ValueError):
            return None
        try:
            proc = subprocess.run(argv, timeout=_engine_timeout(),
                                  capture_output=True)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0 or not raw_path.is_file():
            return None
        # Burn the watermark into every frame; unmarked never leaves.
        mark = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(raw_path),
             "-vf", "drawtext=text='TWINVISIT':fontsize=h/28:"
                    "fontcolor=white@0.85:borderw=2:bordercolor=black@0.6:"
                    "x=w-tw-16:y=h-th-14",
             "-c:a", "copy", "-movflags", "+faststart",
             str(marked_path)],
            timeout=120, capture_output=True)
        if mark.returncode != 0 or not marked_path.is_file():
            return None
        body = marked_path.read_bytes()
        if len(body) < 12 or len(body) > _MAX_VIDEO \
                or body[4:8] != b"ftyp":
            return None
        return body


class Handler(BaseHTTPRequestHandler):
    server_version = "TwinVisitFaceWorker/1"

    def log_message(self, fmt, *args):  # status only, no payloads
        sys.stderr.write("face-worker %s\n" % (args[1] if len(args) > 1
                                               else "-"))

    def _send(self, code: int, body: bytes = b"",
              ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - http.server API
        if self.path == "/health":
            self._send(200, b'{"ok":true}')
        else:
            self._send(404)

    def do_POST(self):  # noqa: N802 - http.server API
        if self.path != "/video":
            return self._send(404)
        key = _key()
        given = self.headers.get("Authorization", "")
        if not key or not hmac.compare_digest(given, f"Bearer {key}"):
            return self._send(401)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send(400)
        if length <= 0 or length > _MAX_BODY:
            return self._send(413)
        try:
            payload = json.loads(self.rfile.read(length))
            audio = base64.b64decode(payload["audio_b64"], validate=True)
            face = _face_path(str(payload.get("face_ref", "")))
        except (ValueError, KeyError, TypeError, binascii.Error):
            return self._send(400)
        if face is None:
            return self._send(404)
        if not audio or len(audio) > _MAX_AUDIO:
            return self._send(413)
        body = render(face, audio)
        if body is None:
            return self._send(502)
        self._send(200, body, "video/mp4")


def main() -> int:
    if not _key():
        sys.stderr.write("TWINVISIT_FACE_WORKER_KEY is required\n")
        return 2
    if not os.environ.get("TWINVISIT_FACE_CMD", "").strip():
        sys.stderr.write("TWINVISIT_FACE_CMD is required\n")
        return 2
    port = int(os.environ.get("TWINVISIT_FACE_PORT", "8010"))
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
