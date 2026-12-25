"""TwinVisit server.

Storage-minimal by design:
- Mirror and Talk recordings are made in the browser and stay on the
  user's own device. The server has no video upload endpoint at all.
- The only file the server stores is a clone's voice sample, and a
  voice sample can only arrive one way: recorded in the browser,
  with the owner attesting that the recording is them reading that
  clone's consent phrase out loud. That consent step is a recorded
  attestation, not a voice verification: the endpoint checks that
  an in-browser recording was submitted with the exact phrase text
  and that the bytes sniff as audio, and only then stores the sample
  and activates the clone — but the server cannot listen to the
  recording and does not verify that the voice in it is the owner's,
  or that the words spoken match the phrase. There is no general
  file-upload path.
- Sign-up is verified by an emailed one-time code, and passwords
  can be reset the same way (see app/otp.py and app/mailer.py). A
  code is only ever stored as a hash and only ever sent by email;
  it never appears in an API response.
"""
import hashlib
import ipaddress
import json
import logging
import re
import os
import random
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from . import asr, auth, billing, brain, db, facebank, voice, languages, mailer, otp, passwords, phrases, ratelimit, segments, watermark, prefetch, consent

MAX_VOICE_SAMPLE_BYTES = 5 * 1024 * 1024  # 5 MB cap per sample, enforced while streaming

# Serialises the voice-sample quota check + write (see upload path).
_sample_quota_lock = threading.Lock()

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def max_clones_per_user() -> int:
    return _env_int("TWINVISIT_MAX_CLONES_PER_USER", 5)


def max_sample_bytes_per_user() -> int:
    return _env_int("TWINVISIT_MAX_SAMPLE_BYTES_PER_USER", 25 * 1024 * 1024)


def connection_reask_days() -> int:
    """Cooling-off period after a connection is declined or
    removed, before the same pair can be asked again."""
    return _env_int("TWINVISIT_CONNECTION_REASK_DAYS", 30)


def max_talks_per_clone() -> int:
    return _env_int("TWINVISIT_MAX_TALKS_PER_CLONE", 1000)


def max_memories_per_clone() -> int:
    return _env_int("TWINVISIT_MAX_MEMORIES_PER_CLONE", 1000)


def max_checkins_per_clone() -> int:
    return _env_int("TWINVISIT_MAX_CHECKINS_PER_CLONE", 200)


def max_checkins_per_account() -> int:
    # The account-level stored bound behind the per-clone one:
    # the due list's SQL stage caps what it loads by this, and
    # creation refuses past it. The default is the clone cap
    # times the clone quota (5 x 200), so it binds only an
    # account spreading plans across many clones.
    return _env_int("TWINVISIT_MAX_CHECKINS_PER_ACCOUNT", 1000)


# ---------- audio sniffing ----------

# The ISO BMFF major brands that carry audio only (M4A audio,
# M4B audiobooks, M4P protected audio). Any other ftyp brand —
# isom/avc1 video, heic/avif images — is not a voice sample.
_AUDIO_FTYP_BRANDS = (b"M4A ", b"M4B ", b"M4P ")


def _ftyp_box_sane(data: bytes) -> bool:
    """The ftyp box-size field must be plausible, not just the
    brand: a real ftyp box holds size+type+major brand+minor
    version (16 bytes) plus whole 4-byte compatible brands, and
    in practice stays far under a kilobyte. The bound is a
    plausibility cap, not ``size <= len(data)``: callers sniff
    header slices (16-64 bytes) of files whose ftyp box is
    legitimately larger than the slice, so requiring the box to
    fit the slice would refuse real recordings. The special
    size values 0 (box runs to EOF) and 1 (64-bit largesize)
    are not valid for an ftyp box and fall under the floor."""
    if len(data) < 12 or data[4:8] != b"ftyp":
        return False
    size = int.from_bytes(data[0:4], "big")
    return 16 <= size <= 4096 and size % 4 == 0


# MPEG audio frame-header tables (bitrates in kbps, by version
# group and layer; index 0 is free-format, 15 is forbidden).
_MPEG_BITRATES = {
    # (is_mpeg1, layer) -> table; layer 1/2/3 as named, not bits.
    (True, 1): (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (True, 2): (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (True, 3): (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (False, 1): (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (False, 2): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (False, 3): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_MPEG_SAMPLE_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000),
                      0: (11025, 12000, 8000)}  # by version bits; 1 is reserved


def _mpeg_frame(data: bytes, offset: int = 0):
    """Parse one MPEG-audio / ADTS frame header at ``offset``.

    Returns (kind, frame_length) where kind is ".mp3" or ".aac"
    and frame_length is None only for free-format MP3 (whose
    length the header does not carry), or None when the header
    is not a valid frame start. A bare sync pattern is not
    enough: version, layer, bitrate and sample-rate fields must
    all hold legal values, so random 0xFFEx bytes in some other
    file do not sniff as audio."""
    if offset + 4 > len(data):
        return None
    b0, b1, b2 = data[offset], data[offset + 1], data[offset + 2]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return None
    layer_bits = (b1 >> 1) & 0x03
    if layer_bits == 0:
        # Layer bits 00 are reserved in MPEG audio — this is an
        # ADTS (AAC) header instead, and it must prove it: the
        # sync is 12 bits, the profile is not the reserved
        # value, and the sampling-frequency index is legal.
        if (b1 & 0xF0) != 0xF0 or (b2 >> 6) == 3 or ((b2 >> 2) & 0x0F) == 15:
            return None
        if offset + 7 > len(data):
            return ".aac", None
        frame_length = (((data[offset + 3] & 0x03) << 11)
                        | (data[offset + 4] << 3) | (data[offset + 5] >> 5))
        if frame_length < 7:  # shorter than its own header
            return None
        return ".aac", frame_length
    version_bits = (b1 >> 3) & 0x03
    if version_bits == 1:  # reserved
        return None
    layer = 4 - layer_bits  # bits 11/10/01 name Layer I/II/III
    bitrate_index = (b2 >> 4) & 0x0F
    sample_index = (b2 >> 2) & 0x03
    if bitrate_index == 15 or sample_index == 3:
        return None
    if bitrate_index == 0:
        return ".mp3", None  # free format: no length in header
    bitrate = _MPEG_BITRATES[(version_bits == 3, layer)][bitrate_index] * 1000
    sample_rate = _MPEG_SAMPLE_RATES[version_bits][sample_index]
    padding = (b2 >> 1) & 0x01
    if layer == 1:
        frame_length = (12 * bitrate // sample_rate + padding) * 4
    elif layer == 2 or version_bits == 3:
        frame_length = 144 * bitrate // sample_rate + padding
    else:  # MPEG-2/2.5 Layer III carries half the samples
        frame_length = 72 * bitrate // sample_rate + padding
    if frame_length < 4:
        return None
    return ".mp3", frame_length


def _mpeg_stream_ok(data: bytes, offset: int = 0):
    """The sniff verdict for an MPEG/ADTS stream starting at
    ``offset``: the first header must parse (see _mpeg_frame)
    and, when the bytes at hand reach it, the NEXT frame sync
    must sit exactly one computed frame length later — a lone
    sync pattern inside other data does not repeat on frame
    boundaries. Callers also sniff short header slices (the
    voice-sample download reads 64 bytes), so a slice too short
    to hold a second frame is judged on its first header alone;
    a full upload at or over the voice-sample floor that ends
    mid-frame, with no second sync where one belongs, is not
    a recording. Free-format streams carry no length, so for
    them the next sync is searched for instead."""
    first = _mpeg_frame(data, offset)
    if first is None:
        return None
    kind, frame_length = first
    media = "audio/mpeg" if kind == ".mp3" else "audio/aac"
    if frame_length is None:
        if len(data) - offset < MIN_VOICE_SAMPLE_BYTES:
            return kind, media
        # Next-sync check: another valid header of the same kind
        # must appear within a plausible frame span.
        for pos in range(offset + 4, min(len(data) - 4, offset + 8192)):
            nxt = _mpeg_frame(data, pos)
            if nxt is not None and nxt[0] == kind:
                return kind, media
        return None
    end = offset + frame_length
    if end + 4 <= len(data):
        nxt = _mpeg_frame(data, end)
        if nxt is None or nxt[0] != kind:
            return None
    elif end > len(data) and len(data) - offset >= MIN_VOICE_SAMPLE_BYTES:
        return None  # a full-size upload ending mid-first-frame
    return kind, media


def sniff_audio(data: bytes) -> tuple[str, str] | None:
    """Identify audio from its actual bytes, never from a client claim.

    Returns (suffix, media type) or None when the bytes are not a
    recognised audio container.
    """
    if len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ".wav", "audio/wav"
    if len(data) >= 4 and data[0:4] == b"OggS":
        return ".ogg", "audio/ogg"
    if len(data) >= 4 and data[0:4] == b"fLaC":
        return ".flac", "audio/flac"
    if len(data) >= 4 and data[0:4] == b"\x1a\x45\xdf\xa3":  # EBML header (WebM)
        return ".webm", "audio/webm"
    # ISO BMFF: the ftyp box alone identifies nothing — video
    # MP4s and HEIC/AVIF images share the container. The major
    # brand decides: only the audio brands are a voice sample,
    # and the box-size field must be sane (see _ftyp_box_sane).
    if _ftyp_box_sane(data) and data[8:12] in _AUDIO_FTYP_BRANDS:
        return ".m4a", "audio/mp4"
    if len(data) >= 10 and data[0:3] == b"ID3":
        # An ID3v2 tag in front of MPEG frames: version bytes
        # are never 0xFF and the tag size is synchsafe (high bit
        # clear in every byte). When the bytes at hand reach
        # past the tag, real frames must follow it — "ID3" plus
        # padding is not a voice sample. A header slice that
        # ends inside the tag is judged on the tag header alone.
        if data[3] == 0xFF or data[4] == 0xFF or any(b & 0x80 for b in data[6:10]):
            return None
        tag_size = ((data[6] << 21) | (data[7] << 14)
                    | (data[8] << 7) | data[9])
        frames_at = 10 + tag_size + (10 if data[5] & 0x10 else 0)
        if frames_at + 4 <= len(data):
            return _mpeg_stream_ok(data, frames_at)
        if len(data) >= MIN_VOICE_SAMPLE_BYTES and frames_at + 4 > len(data):
            return None  # a full-size upload that is tag and no frames
        return ".mp3", "audio/mpeg"
    return _mpeg_stream_ok(data)


# A voice sample has to be a plausible recording, not a stub: a
# four-byte file that merely starts with a container signature
# ("OggS" and nothing else) sniffs as audio, and a clone
# activated on it is a clone with no voice at all. Uploads under
# the byte floor are refused outright, and a WAV — the format
# the in-browser recorder produces — must also parse to at
# least a fraction of a second of audio: the consent phrase
# takes longer than that to say.
MIN_VOICE_SAMPLE_BYTES = 512
_MIN_WAV_SECONDS = 0.4


def _wav_duration_seconds(data: bytes) -> float | None:
    """Duration of a RIFF/WAVE file from its fmt chunk's byte
    rate and its data chunk's size, or None when the chunks do
    not parse — a malformed header is not a voice sample
    either."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    byte_rate = None
    data_size = None
    offset = 12
    while offset + 8 <= len(data):
        chunk_id = data[offset:offset + 4]
        chunk_size = int.from_bytes(data[offset + 4:offset + 8], "little")
        body = offset + 8
        if chunk_id == b"fmt " and chunk_size >= 12 and body + 12 <= len(data):
            byte_rate = int.from_bytes(data[body + 8:body + 12], "little")
        elif chunk_id == b"data":
            data_size = min(chunk_size, len(data) - body)
        # Chunks are word-aligned: an odd-sized chunk is followed
        # by one pad byte.
        offset = body + chunk_size + (chunk_size & 1)
    if not byte_rate or data_size is None:
        return None
    return data_size / byte_rate


def _safe_export_name(clone_id: int) -> str:
    """Export filenames are built only from the numeric clone id, so no
    user text (quotes, CR/LF, path parts) can reach a response header."""
    return f"clone-{int(clone_id)}-talks.txt"


_log = logging.getLogger("twinvisit")

ONE_WORKER_NOTICE = (
    "ONE-WORKER DEPLOYMENT REQUIRED: TwinVisit must run with exactly "
    "one server worker (--workers 1). Rate-limit counters live in this "
    "process, so running more than one worker silently weakens every "
    "rate limit. See README.md / DEPLOY.md."
)


def _assert_one_worker() -> None:
    """State the one-worker assumption loudly at startup, and refuse
    to start when a worker count greater than one is configured."""
    for var in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        raw = os.environ.get(var)
        if raw is None:
            continue
        try:
            workers = int(raw)
        except ValueError:
            continue
        if workers > 1:
            raise RuntimeError(f"{ONE_WORKER_NOTICE} ({var}={raw})")
    # The environment is only half the launch surface: the
    # server command line takes the same setting as a flag
    # (--workers 2, or --workers=2), and a launch that uses it
    # sets no variable at all. Scan for that literal flag so
    # the refusal covers both ways of asking for more workers.
    # Only the flag itself is read — a test runner's arguments,
    # which carry no such token, pass straight through.
    args = sys.argv[1:]
    for index, arg in enumerate(args):
        raw = None
        if arg == "--workers" and index + 1 < len(args):
            raw = args[index + 1]
        elif arg.startswith("--workers="):
            raw = arg.split("=", 1)[1]
        if raw is None:
            continue
        try:
            workers = int(raw)
        except ValueError:
            continue
        if workers > 1:
            raise RuntimeError(f"{ONE_WORKER_NOTICE} (--workers {raw})")
    _log.warning(ONE_WORKER_NOTICE)


@asynccontextmanager
async def _lifespan(_app):
    _assert_one_worker()
    # The common-password blocklist must actually be loaded: a
    # missing list file would otherwise make is_common() quietly
    # false for every password, and the server would look healthy
    # while accepting the most-guessed passwords there are.
    passwords.assert_blocklist_ready()
    if mailer.mode() == "unconfigured":
        # Loud on purpose: with no SMTP and no explicitly chosen
        # log mode, sign-up and reset codes cannot be delivered at
        # all, and every such request will fail until it is fixed.
        _log.error(
            "EMAIL DELIVERY IS NOT CONFIGURED: set SMTP_HOST for real "
            "delivery, or TWINVISIT_MAIL_MODE=log for a local test copy. "
            "Sign-up and password-reset codes cannot be sent until then."
        )
    db.init_db()
    voice.warm_clone_worker()
    voice.warm_demo_voice()
    asr.warm_asr_worker()
    brain.warm_local_brain()
    # Retry any folder removals owed by deletions that could not
    # finish them (see _attempt_file_cleanups).
    _attempt_file_cleanups()
    voice.purge_orphan_audio()  # also clears audio older deletes left
    _purge_demo_memory()
    mailer.purge_expired_codes()
    yield


# The interactive API schema pages are disabled: the public surface
# is the app itself, and an open schema map only helps probing.
app = FastAPI(title="TwinVisit", lifespan=_lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(sqlite3.IntegrityError)
def _integrity_conflict(request: Request, exc: sqlite3.IntegrityError):
    """A foreign-key failure that escapes a route's own handling
    means the request raced a change to the very rows it was
    writing — above all a deletion: an account or clone teardown
    runs in one transaction, so a write that was checked against
    the parent row a moment earlier can reach its insert after
    the parent is gone, and the database refuses it. That is a
    conflict the caller can act on (the thing they were writing
    to no longer exists), not a server fault, so it is answered
    409 instead of 500. Routes that expect a specific integrity
    failure catch it themselves first (sign-up's duplicate email,
    the connection pair, event sequence allocation).

    Only foreign-key failures are translated. A uniqueness
    failure the code did not anticipate stays a loud server
    error, exactly as before: it signals something no route
    planned for, and quietly renaming it a conflict would hide
    it. Either way the failure is logged in full."""
    _log.exception("integrity error on %s %s", request.method, request.url.path)
    if "FOREIGN KEY" not in str(exc):
        raise exc
    return JSONResponse(
        status_code=409,
        content={
            "detail": "That conflicts with a change that just happened — "
                      "the account or item may have been removed. Refresh and try again."
        },
    )

# Request body ceilings. JSON calls are tiny by design; the voice
# sample route gets room for its own 5 MB streaming cap plus the
# multipart framing around it. Anything larger is refused before
# the body is parsed or spooled anywhere.
_JSON_BODY_LIMIT = 64 * 1024
_SAMPLE_BODY_LIMIT = 6 * 1024 * 1024
_TRANSCRIBE_BODY_LIMIT = 9 * 1024 * 1024  # mic question + multipart overhead
_VIDEO_BODY_LIMIT = 42 * 1024 * 1024  # 30s recording + multipart overhead


# The one security-header list every response carries. It lives
# here, above both middlewares, because two of them send
# responses: security_headers decorates the app's answers, and
# _RequestSizeLimitMiddleware answers 413 itself, before the app
# (and, depending on middleware order, before security_headers)
# ever sees the request. Both draw from this list so a refusal
# can never quietly carry a weaker, divergent copy.
_SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    # HSTS: once a browser has seen this app over HTTPS, it
    # refuses plain HTTP for a year. (On a plain-HTTP local test
    # copy the header is simply ignored by browsers.)
    ("Strict-Transport-Security", "max-age=31536000; includeSubDomains"),
    ("Content-Security-Policy",
     "default-src 'self'; "
     # The pose-tracking library is vendored under /vendor
     # (pinned version, SRI-checked at the script tag): no
     # third-party host is a script or connection source.
     "script-src 'self'; "
     "style-src 'self'; "
     # Fonts and the install manifest are self-hosted too:
     # the app makes no external request at runtime.
     "font-src 'self'; "
     "manifest-src 'self'; "
     "img-src 'self' data: blob:; "
     "media-src 'self' blob:; "
     "connect-src 'self' blob:; "
     "worker-src 'self' blob:; "
     # form-action has no default-src fallback: without it an
     # injected form could post wherever it liked even under
     # this policy. The app's own forms post to itself.
     "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; "
     "form-action 'self'"),
    # The camera and microphone are the app's own recording
    # surfaces, so they stay available to this origin only;
    # capabilities the app never uses are switched off outright
    # instead of left at the browser default.
    ("Permissions-Policy",
     "camera=(self), microphone=(self), geolocation=(), "
     "payment=(), usb=(), bluetooth=()"),
)


def _security_headers_for(path: str) -> tuple:
    """The shared list plus the cache rule for this path: API
    answers (account data) are never stored by any cache; the
    service worker and manifest must revalidate so an updated
    shell reaches installed apps promptly."""
    if path.startswith("/api/"):
        return (("Cache-Control", "no-store"),) + _SECURITY_HEADERS
    if path in ("/sw.js", "/", "/index.html", "/app.js", "/style.css", "/reset.html"):
        # Never stored: a stale cached shell once kept an old
        # voice/UI on the owner's iPhone for hours after the fix
        # shipped. Versioned assets below revalidate.
        return (("Cache-Control", "no-store"),) + _SECURITY_HEADERS
    if path in ("/manifest.webmanifest",):
        return (("Cache-Control", "no-cache"),) + _SECURITY_HEADERS
    return _SECURITY_HEADERS


class _BodyTooLarge(Exception):
    """Internal signal: a streamed (chunked) request body crossed
    the size limit mid-read. The middleware turns it into a 413."""


class _RequestSizeLimitMiddleware:
    """Pure ASGI guard: refuse oversized request bodies early."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api/"):
            return await self.app(scope, receive, send)
        if scope["method"] == "POST" and scope["path"].endswith("/clone-video"):
            limit = _VIDEO_BODY_LIMIT
        elif scope["method"] == "POST" and scope["path"].endswith("/voice-sample"):
            limit = _SAMPLE_BODY_LIMIT
        elif scope["method"] == "POST" and scope["path"] == "/api/transcribe":
            limit = _TRANSCRIBE_BODY_LIMIT
        else:
            limit = _JSON_BODY_LIMIT
        # Header names are case-insensitive by spec, and not
        # every server or proxy lowercases them before building
        # the scope: normalise before the lookup, or a capitalised
        # Content-Length would slip past the early refusal below
        # and only be caught by counting the body as it streams.
        headers = {name.lower(): value for name, value in scope.get("headers") or []}
        declared = headers.get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            return await self._too_large(send, scope.get("path", ""))
        counted = 0
        state = {"overflow": False, "started": False, "answered_413": False,
                 "finished": False, "terminated": False}

        async def terminate_started():
            # Headers are already on the wire, so a 413 can no
            # longer be sent: end the response stream instead of
            # letting the overflow escape as an unhandled error.
            if state["finished"] or state["terminated"]:
                return
            state["terminated"] = True
            state["finished"] = True
            try:
                await send({"type": "http.response.body", "body": b""})
            except Exception:
                # The client may already be gone; ending the
                # exchange is best-effort from here.
                pass

        async def counting_receive():
            nonlocal counted
            if state["overflow"]:
                raise _BodyTooLarge()
            message = await receive()
            if message["type"] == "http.request":
                counted += len(message.get("body", b""))
                if counted > limit:
                    # Chunked bodies carry no length to check up
                    # front; refuse with a real 413 (below) instead
                    # of blowing up the connection.
                    state["overflow"] = True
                    raise _BodyTooLarge()
            return message

        async def tracking_send(message):
            if state["overflow"]:
                if state["answered_413"] or state["terminated"]:
                    return
                if state["started"]:
                    # The app swallowed the signal and tried to
                    # keep answering after its headers went out:
                    # nothing more of its answer can be used, so
                    # close the stream it already started.
                    await terminate_started()
                    return
                # The app may swallow the signal and try to answer
                # anyway (a body-parse 400, typically): whatever it
                # sends is replaced by the one honest answer, 413.
                state["answered_413"] = True
                await self._too_large(send, scope.get("path", ""))
                return
            if message["type"] == "http.response.start":
                state["started"] = True
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                state["finished"] = True
            await send(message)

        try:
            return await self.app(scope, counting_receive, tracking_send)
        except _BodyTooLarge:
            if state["answered_413"] or state["terminated"]:
                return
            if not state["started"]:
                return await self._too_large(send, scope.get("path", ""))
            await terminate_started()
            return

    @staticmethod
    async def _too_large(send, path: str = ""):
        body = b'{"detail":"Request body too large"}'
        # The same security headers every other response carries
        # (see _SECURITY_HEADERS): a 413 is still an answer from
        # this origin, and it is exactly the answer an attacker
        # probing with oversized bodies receives.
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ] + [
            (name.lower().encode(), value.encode())
            for name, value in _security_headers_for(path)
        ]
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": headers,
            }
        )
        await send({"type": "http.response.body", "body": body})


app.add_middleware(_RequestSizeLimitMiddleware)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in _security_headers_for(request.url.path):
        response.headers[name] = value
    return response


# ---------- request bodies ----------

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
# Long-text variant: newline and tab are legitimate inside a
# story, a letter or a talk line, so only those two are let
# through; every other control character is refused. Carriage
# returns are normalised to newlines before the check (text
# pasted from anywhere arrives with CRLF endings) instead of
# being rejected for them.
_CONTROL_CHARS_MULTILINE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _clean_text(value, strip=False, multiline=False):
    """Reject control characters in user text.

    Stored values flow into pages, downloads and the talk-line
    export; a NUL byte corrupts downstream handling and stray
    control characters have no place in stored text, so C0/DEL
    characters are refused at the door instead of stored. Fields
    that hold long text (stories, memories, capsule letters, talk
    lines) pass multiline=True: paragraph breaks and tabs are part
    of writing, CRLF/CR line endings are normalised to LF, and
    only those characters are excused. Short fields — names,
    emails, single-line labels — stay strictly single-line.
    """
    if isinstance(value, str):
        if multiline:
            value = value.replace("\r\n", "\n").replace("\r", "\n")
        pattern = _CONTROL_CHARS_MULTILINE if multiline else _CONTROL_CHARS
        if pattern.search(value):
            raise ValueError("Text contains control characters")
        if strip:
            value = value.strip()
    return value


def _require_non_blank(value):
    if isinstance(value, str) and not value.strip():
        raise ValueError("Text must not be blank")
    return value


class RegisterBody(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(default="", max_length=80)
    age_confirmed: bool = False

    @field_validator("email", "display_name")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)


class LoginBody(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=128)

    @field_validator("email")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)


def _clean_code(value):
    value = _clean_text(value, strip=True)
    if not (isinstance(value, str) and len(value) == 5 and value.isdigit()):
        raise ValueError("Code must be 5 digits")
    return value


class RegisterVerifyBody(BaseModel):
    pending_id: str = Field(max_length=200)
    code: str = Field(max_length=5)

    @field_validator("pending_id")
    @classmethod
    def _clean_handle(cls, v):
        return _clean_text(v, strip=True)

    @field_validator("code")
    @classmethod
    def _clean(cls, v):
        return _clean_code(v)


class RegisterResendBody(BaseModel):
    pending_id: str = Field(max_length=200)

    @field_validator("pending_id")
    @classmethod
    def _clean_handle(cls, v):
        return _clean_text(v, strip=True)


class ResetRequestBody(BaseModel):
    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)


class ResetVerifyBody(BaseModel):
    email: str = Field(max_length=254)
    code: str = Field(max_length=5)
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("email")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)

    @field_validator("code")
    @classmethod
    def _clean_code_field(cls, v):
        return _clean_code(v)


class CloneBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    look: str = Field(default="Violet Beam", max_length=60)
    # Guided-enrollment / home language (BCP-47 allowlist).
    language: str = Field(default=languages.DEFAULT_LANGUAGE, max_length=20)

    @field_validator("name", "look")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True))

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v


class ClonePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    look: str | None = Field(default=None, max_length=60)
    pitch: float | None = Field(default=None, ge=0.5, le=2.0)
    speed: float | None = Field(default=None, ge=0.5, le=2.0)
    # Owner's switch for sharing this clone's saved Q&A and stories
    # with accepted connections. Off by default; memories are never
    # visible to anyone else while it is off.
    share_memory: bool | None = Field(default=None)
    language: str | None = Field(default=None, max_length=20)

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        if v is None:
            return v
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v

    @field_validator("name", "look")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True)) if v is not None else v


class TalkBody(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    # The language the clone speaks this line in, as a BCP-47 code
    # from app/languages.py. Optional for older clients; anything
    # outside the allowlist is refused, never stored.
    language: str = Field(default=languages.DEFAULT_LANGUAGE, max_length=20)

    @field_validator("text")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True, multiline=True))

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v


# ---------- helpers ----------

def _client_key(request: Request) -> str:
    """The rate-limit / sign-in-notice identity of the caller:
    the connection's peer address, always — unless the operator
    has explicitly declared a trusted proxy in front of this
    process with TWINVISIT_TRUST_PROXY=1.

    A forwarding header is a claim any direct client can write
    for itself, so trusting it by default would let one caller
    rotate X-Forwarded-For values and multiply every per-source
    limit (and forge the source named in sign-in notices). The
    live deployment sits behind a Cloudflare tunnel, where the
    peer is localhost for everyone and per-source limits would
    otherwise be one shared bucket; there the operator sets the
    flag, the tunnel is the only way in, and the first hop —
    the address the tunnel saw — is the caller. The value must
    still parse as an IP address, or the peer stands."""
    peer = request.client.host if request.client else "unknown"
    if os.environ.get("TWINVISIT_TRUST_PROXY") != "1":
        return peer
    forwarded = request.headers.get("x-forwarded-for", "")
    first = forwarded.split(",", 1)[0].strip() if forwarded else ""
    if not first:
        return peer
    try:
        return str(ipaddress.ip_address(first))
    except ValueError:
        return peer


_EMAIL_LOCAL_OK = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_EMAIL_LABEL_OK = re.compile(r"^[A-Za-z0-9-]+$")


def _valid_email(value) -> bool:
    """Strict single-address check for every path that accepts an
    email. Exactly one "@", no spaces, commas or control characters
    anywhere (a comma would let one submitted string name several
    recipients), a non-empty local part, and a domain of real
    labels with at least one dot. Deliberately narrower than the
    full RFC: an address TwinVisit cannot write to in this shape is
    refused at the door instead of failing later — or worse,
    delivering somewhere unintended."""
    if not isinstance(value, str):
        return False
    email = value.strip()
    if not email or len(email) > 254 or email.count("@") != 1:
        return False
    if any(ch.isspace() or ch in ",;<>" for ch in email):
        return False
    if _CONTROL_CHARS.search(email):
        return False
    local, domain = email.split("@")
    if not local or len(local) > 64 or not _EMAIL_LOCAL_OK.match(local):
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label or len(label) > 63 or not _EMAIL_LABEL_OK.match(label):
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
    return True


def _rate(scope: str, key: str, default_max: int, window_seconds: float) -> None:
    if not ratelimit.allow(scope, key, default_max, window_seconds):
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait and try again.")


def _clone_dict(row, viewer_id: int | None = None) -> dict:
    item = dict(row)
    item["has_voice_sample"] = bool(item.pop("voice_sample_path", None))
    item["has_clone_video"] = bool(item.pop("clone_video_path", None))
    item["has_face_bank"] = bool(
        item.get("user_id") and item.get("id") and facebank.has_bank(
            db.data_dir() / "uploads" / f"user_{item['user_id']}" / f"clone_{item['id']}"))
    # The safe-word itself is never exposed — only whether one is set.
    item["safe_word_set"] = bool(item.pop("safe_word_hash", None))
    item["share_memory"] = bool(item.get("share_memory", 0))
    if viewer_id is not None and viewer_id != item.get("user_id"):
        # A non-owner's view (the shared-clones list is the one such
        # surface) never carries the consent phrase or the stored
        # sample's filename. The phrase is the owner's to read aloud
        # into their own recording; in anyone else's hands it is
        # just a secret leaked for no reason.
        item.pop("consent_phrase", None)
        item.pop("voice_sample_name", None)
    return item


def _own_clone(clone_id: int, user: dict) -> dict:
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail="Clone not found")
    if row["user_id"] != user["id"]:
        # The same 404 as a missing clone: answering 403 here
        # would confirm the clone exists to anyone who guesses
        # its id, and ids are small sequential numbers.
        raise HTTPException(status_code=404, detail="Clone not found")
    return dict(row)


def _own_clone_on(conn, clone_id: int, user: dict) -> dict:
    """_own_clone's check on a caller-supplied connection. The
    write paths that re-verify their gates inside the write
    transaction (create_room, create_checkin) re-read the clone
    there too, under the write lock: the row the insert is gated
    on is the row as it stands at the insert, so a clone deleted
    or switched off since the pre-check is answered here, with
    the pre-check's own answers, instead of surfacing as a
    foreign-key failure at the insert — or, for a deactivation,
    not surfacing at all."""
    row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Clone not found")
    if row["user_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Clone not found")
    return dict(row)


# ---------- auth ----------

# ---------- email one-time codes (sign-up + password reset) ----------
#
# Both flows share the shape in app/otp.py: 5-digit codes, only a
# hash stored, 10-minute life, 5 tries, a fresh code kills the old
# one, resends cooled down and rate limited. A code never appears in
# any response — it travels only through app/mailer.py.

_CODE_WRONG = "That code is wrong or has expired. Check the code, or ask for a new one."
_RESET_GENERIC = "If that email has an account, a code is on its way."
_RESET_FAILED = "That code is wrong or has expired."


def _cleanup_otp_rows(conn, now: float) -> None:
    conn.execute("DELETE FROM pending_registrations WHERE expires_at < ?", (now,))
    conn.execute("DELETE FROM password_resets WHERE code_expires_at < ?", (now,))
    conn.execute("DELETE FROM login_challenges WHERE expires_at < ?", (now,))


def _issue_code(conn, table: str, row_id: int, now: float) -> str:
    """Generate a code for a row, replacing any previous code."""
    code = otp.new_code()
    conn.execute(
        f"UPDATE {table} SET code_hash = ?, attempts = 0, code_sent_at = ?, "
        "code_expires_at = ? WHERE id = ?",
        (otp.hash_code(table, row_id, code), now, now + otp.code_ttl_seconds(), row_id),
    )
    return code


def _reserve_code_try(conn, table: str, row_id: int) -> bool:
    """Atomically spend one of a code's tries, BEFORE the code
    itself is checked. Returns False when the code's tries are
    already spent (or the row is gone).

    The reservation has to come first: the verify endpoints used
    to check the presented code against a snapshot and only count
    the failure afterwards, so a burst of parallel wrong codes
    all passed the "tries left" check together and every one of
    them got its guess — twelve parallel tries were measured
    against a five-try code. Spending the try in one conditional
    statement makes the cap hold no matter how the tries race:
    at most max_attempts checks ever run against one code, the
    same bound sequential traffic always had. A correct code is
    refused only when the code's own tries are already gone —
    which is the code being retired, exactly as five sequential
    wrong tries retire it. `table` is only ever one of the
    internal OTP table names."""
    cur = conn.execute(
        f"UPDATE {table} SET attempts = attempts + 1 WHERE id = ? AND attempts < ?",
        (row_id, otp.max_attempts()),
    )
    return cur.rowcount == 1


def _settle_failed_try(conn, table: str, row_id: int) -> None:
    """After a reserved try failed its check: retire the code if
    that try spent the last one. (A try that SUCCEEDS needs no
    settling — the success paths delete the row themselves.)"""
    conn.execute(
        f"DELETE FROM {table} WHERE id = ? AND attempts >= ?",
        (row_id, otp.max_attempts()),
    )


def _fresh_code_row(conn, table: str, row_id: int):
    """The code row as it stands AFTER a try was reserved on it.

    Reserving the try is a write, so it takes the write lock:
    from that moment no resend can replace the code until this
    transaction commits. The row the verify endpoints read
    before reserving holds no such guarantee — a resend landing
    between that read and the reservation replaced the code,
    yet the presented code was still compared against the
    pre-resend snapshot hash, so the retired code verified.
    Re-reading here, under the lock the reservation took, makes
    the comparison decide on the code that is actually live.
    `table` is only ever one of the internal OTP table names."""
    return conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()


def _record_code_failure(conn, table: str, row_id: int) -> None:
    """Count one wrong code try, atomically: reserve the try and
    settle it (see the pair above). The verify endpoints reserve
    first and settle only on a mismatch; this one-shot form is
    for a failure that is already known."""
    if _reserve_code_try(conn, table, row_id):
        _settle_failed_try(conn, table, row_id)
    conn.commit()


@app.post("/api/auth/register", status_code=201)
def register(body: RegisterBody, request: Request):
    """Sign-up step 1: validate, hold a PENDING registration, and
    email a 5-digit code. No account and no session exist until the
    code is verified — the password is held only as its PBKDF2 hash,
    exactly as it would be for a live account."""
    _rate("register", _client_key(request), 10, 3600)
    # No platform-wide cap here: a single "all" bucket would let
    # garbage traffic from anywhere spend the whole platform's
    # sign-up allowance and freeze account creation for everyone.
    # The operative limits are per-source (above) and per-email
    # (below) — one person's traffic can only ever slow itself.
    email = body.email.strip().lower()
    # The address is validated BEFORE its per-email bucket is
    # charged: input that is about to be refused as malformed
    # must not spend the address's allowance or leave limiter
    # state behind for an address nobody could sign up with.
    if not _valid_email(email):
        raise HTTPException(status_code=422, detail="Enter a valid email")
    _rate("register_email", email, 5, 3600)
    if not body.age_confirmed:
        raise HTTPException(
            status_code=422,
            detail="You must confirm that you are 18 or older to create an account",
        )
    if passwords.is_common(body.password):
        raise HTTPException(status_code=422, detail=passwords.rejection_message())
    now = time.time()
    handle = otp.new_handle()
    # Hash the password BEFORE opening the database connection:
    # the cleanup below runs DELETEs, which open a write
    # transaction, and PBKDF2 at 600k rounds takes ~0.25s — holding
    # the write lock across that whole computation serialised
    # every other writer behind each sign-up.
    password_hash = auth.hash_password(body.password)
    conn = db.connect()
    try:
        _cleanup_otp_rows(conn, now)
        active = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if active is not None:
            # Documented v1 trade-off: an already-registered email is
            # told so at sign-up (see "Security notes" in README.md).
            raise HTTPException(status_code=409, detail="An account with that email already exists")
        # A pending sign-up for this email is silently replaced: the
        # response is identical whether or not one existed, so this
        # step never reveals a pending registration. The replacement
        # is ONE upsert statement, not a delete followed by an
        # insert: two sign-ups for the same address crossing in
        # flight cannot interleave into a state the unique index
        # rejects — whichever write lands last is simply the
        # pending registration, and exactly one row ever exists
        # for the address.
        conn.execute(
            "INSERT INTO pending_registrations "
            "(handle_hash, email, display_name, password_hash, code_hash, code_sent_at, "
            "code_expires_at, expires_at) VALUES (?, ?, ?, ?, '', ?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET "
            "handle_hash = excluded.handle_hash, "
            "display_name = excluded.display_name, "
            "password_hash = excluded.password_hash, "
            "code_hash = '', attempts = 0, "
            "code_sent_at = excluded.code_sent_at, "
            "code_expires_at = excluded.code_expires_at, "
            "expires_at = excluded.expires_at",
            (
                otp.hash_handle(handle),
                email,
                body.display_name.strip(),
                password_hash,
                now,
                now,
                now + otp.pending_ttl_seconds(),
            ),
        )
        # The id is read back rather than taken from the insert:
        # on the conflict path the upsert updates the existing
        # row, and the cursor's last-row id does not name it.
        pending = conn.execute(
            "SELECT id FROM pending_registrations WHERE email = ?", (email,)
        ).fetchone()
        code = _issue_code(conn, "pending_registrations", pending["id"], now)
        conn.commit()
    finally:
        conn.close()
    try:
        mailer.send_code(email, code, "signup")
    except mailer.MailDeliveryError:
        conn = db.connect()
        try:
            conn.execute(
                "DELETE FROM pending_registrations WHERE handle_hash = ?",
                (otp.hash_handle(handle),),
            )
            conn.commit()
        finally:
            conn.close()
        raise HTTPException(
            status_code=502, detail="We could not send the sign-up email. Please try again."
        )
    return {"status": "otp_sent", "pending_id": handle, "email": email}


@app.post("/api/auth/register/verify", status_code=201)
def register_verify(body: RegisterVerifyBody, request: Request):
    """Sign-up step 2: the code turns the pending registration into
    a live account and issues the first session."""
    # Per-source only: a platform-wide bucket on this route let
    # a handful of sources burn the cap with garbage codes and
    # freeze every honest sign-up completion behind them.
    _rate("otp_verify_ip", _client_key(request), 30, 900)
    now = time.time()
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM pending_registrations WHERE handle_hash = ?",
            (otp.hash_handle(body.pending_id),),
        ).fetchone()
        if row is None or row["expires_at"] < now:
            if row is not None:
                conn.execute("DELETE FROM pending_registrations WHERE id = ?", (row["id"],))
                conn.commit()
            raise HTTPException(status_code=400, detail=_CODE_WRONG)
        if row["code_expires_at"] < now:
            raise HTTPException(
                status_code=400,
                detail="That code has expired. Ask for a new code and try again.",
            )
        if not _reserve_code_try(conn, "pending_registrations", row["id"]):
            # The code's tries are already spent (or the row just
            # went away under a parallel try): the same generic
            # answer as any wrong code.
            raise HTTPException(status_code=400, detail=_CODE_WRONG)
        # Decide on the row as it stands under the write lock
        # the reservation took (see _fresh_code_row): a resend
        # that landed before the reservation retired the code
        # the snapshot above still carries.
        pending_id = row["id"]
        row = _fresh_code_row(conn, "pending_registrations", pending_id)
        if row is None or row["expires_at"] < now or row["code_expires_at"] < now \
                or not otp.code_matches("pending_registrations", pending_id, body.code, row["code_hash"]):
            # Settle the reserved try — retire the code if it was
            # the last one — and persist it before answering. (The
            # try is spent BEFORE the check, not counted after it:
            # see _reserve_code_try.)
            _settle_failed_try(conn, "pending_registrations", pending_id)
            conn.commit()
            raise HTTPException(status_code=400, detail=_CODE_WRONG)
        try:
            cur = conn.execute(
                "INSERT INTO users (email, display_name, password_hash, age_confirmed) "
                "VALUES (?, ?, ?, 1)",
                (row["email"], row["display_name"], row["password_hash"]),
            )
        except sqlite3.IntegrityError:
            # The one expected failure: the email was registered
            # between sign-up step 1 and this verify (the users
            # table's unique email is what fires). Only then is
            # the pending row spent and the answer a 409 — any
            # OTHER failure propagates as a server error with the
            # pending registration left in place, so a transient
            # fault neither burns the sign-up nor claims the
            # email is taken when it is not.
            conn.execute("DELETE FROM pending_registrations WHERE id = ?", (row["id"],))
            conn.commit()
            raise HTTPException(status_code=409, detail="An account with that email already exists")
        user_id = cur.lastrowid
        conn.execute("DELETE FROM pending_registrations WHERE id = ?", (row["id"],))
        conn.commit()
    finally:
        conn.close()
    token = auth.create_session(user_id)
    return {
        "token": token,
        "user": {"id": user_id, "email": row["email"], "display_name": row["display_name"]},
    }


@app.post("/api/auth/register/resend")
def register_resend(body: RegisterResendBody, request: Request):
    """Send a fresh sign-up code for a pending registration. The new
    code invalidates the old one; resends are cooled down."""
    _rate("otp_resend_ip", _client_key(request), 10, 3600)
    now = time.time()
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM pending_registrations WHERE handle_hash = ?",
            (otp.hash_handle(body.pending_id),),
        ).fetchone()
        if row is None or row["expires_at"] < now:
            if row is not None:
                conn.execute("DELETE FROM pending_registrations WHERE id = ?", (row["id"],))
                conn.commit()
            raise HTTPException(
                status_code=404,
                detail="That sign-up is no longer available. Please start again.",
            )
        if now - row["code_sent_at"] < otp.resend_cooldown_seconds():
            raise HTTPException(
                status_code=429,
                detail="Please wait a moment before asking for a new code.",
            )
        code = _issue_code(conn, "pending_registrations", row["id"], now)
        conn.commit()
        email = row["email"]
    finally:
        conn.close()
    try:
        mailer.send_code(email, code, "signup")
    except mailer.MailDeliveryError:
        raise HTTPException(
            status_code=502, detail="We could not send the sign-up email. Please try again."
        )
    return {"ok": True, "status": "otp_sent"}


def _reset_event_counts(conn, user_id: int, now: float) -> tuple[int, int]:
    """(codes issued in the last hour, failed code tries in the
    last day) for one account's password resets.

    Counted in the database, not in process memory — the same
    reasoning as _login_challenge_counts: these counts guard a
    flow an attacker can drive for hours, and a counter that
    resets when the server restarts would hand them a fresh
    allowance at every restart."""
    issued = conn.execute(
        "SELECT COUNT(*) FROM reset_events "
        "WHERE user_id = ? AND kind = 'issued' AND created_at > ?",
        (user_id, now - 3600),
    ).fetchone()[0]
    failed = conn.execute(
        "SELECT COUNT(*) FROM reset_events "
        "WHERE user_id = ? AND kind = 'failed' AND created_at > ?",
        (user_id, now - 86400),
    ).fetchone()[0]
    return issued, failed


def _record_reset_event(conn, user_id: int, kind: str, now: float) -> int:
    """Record one reset event; returns the new row's id, so a
    caller that has to take its own event back (a code whose
    email never went out) can name exactly that row — matching
    on the timestamp would do, until two issuances for one
    account land on the same clock tick and the rollback of one
    erases the other's record too."""
    cur = conn.execute(
        "INSERT INTO reset_events (user_id, kind, created_at) VALUES (?, ?, ?)",
        (user_id, kind, now),
    )
    # Prune this account's events once neither window can see them.
    conn.execute(
        "DELETE FROM reset_events WHERE user_id = ? AND created_at <= ?",
        (user_id, now - 86400),
    )
    return cur.lastrowid


@app.post("/api/auth/password-reset/request")
def password_reset_request(body: ResetRequestBody, request: Request):
    """Forgot-password step 1. The answer is ALWAYS the same generic
    message, whether or not the email has an account — this path
    must never reveal registered emails (unlike sign-up's documented
    409). Rate limits are keyed by source address and by the
    submitted email string, applied before any account lookup, so a
    429 reveals nothing either."""
    email = body.email.strip().lower()
    _rate("reset_ip", _client_key(request), 10, 3600)
    _rate("reset_email", email, 5, 3600)
    now = time.time()
    code = None
    reset_id = None
    issued_event_id = None
    gate_notice = False
    conn = db.connect()
    try:
        # BEGIN IMMEDIATE: the cooldown and issuance-gate reads
        # below and the writes they gate are one serial step.
        # The cleanup sweep's deletes happened to open the
        # write transaction first, so the reads were already
        # serialised in practice — but the guarantee should be
        # the transaction's shape, not an accident of which
        # statement runs first. The email itself is still sent
        # after the commit, below: holding the write lock
        # across a mail send would stall every other writer
        # behind the mail server, and the by-id rollback
        # already covers a send that fails.
        conn.execute("BEGIN IMMEDIATE")
        _cleanup_otp_rows(conn, now)
        user = None
        if _valid_email(email):
            user = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if user is not None:
            existing = conn.execute(
                "SELECT * FROM password_resets WHERE email = ?", (email,)
            ).fetchone()
            cooled = (
                existing is not None
                and now - existing["code_sent_at"] < otp.resend_cooldown_seconds()
            )
            if not cooled:
                # Issuance gate: once this account's failed reset
                # tries reach the cap (25 per day by default,
                # counted in the database), no NEW code is issued
                # until the window passes. Without it, each fresh
                # code — five requests an hour — carried five
                # fresh guesses, so the per-code try cap never
                # bounded the total guessing at all. The gate is
                # on issuance only: a code already issued still
                # verifies, so the owner is never locked out by
                # someone else's failures. And the answer stays
                # the generic one either way — a refused issuance
                # is indistinguishable from a sent code.
                _issued, failed = _reset_event_counts(conn, user["id"], now)
                if failed < ratelimit.limit_for("reset_fail_account", 25):
                    conn.execute("DELETE FROM password_resets WHERE email = ?", (email,))
                    cur = conn.execute(
                        "INSERT INTO password_resets "
                        "(user_id, email, code_hash, code_sent_at, code_expires_at) "
                        "VALUES (?, ?, '', ?, ?)",
                        (user["id"], email, now, now),
                    )
                    code = _issue_code(conn, "password_resets", cur.lastrowid, now)
                    reset_id = cur.lastrowid
                    issued_event_id = _record_reset_event(conn, user["id"], "issued", now)
                else:
                    # The gate has tripped: the account's failure
                    # budget is spent — quite possibly by someone
                    # else working the address over — and no new
                    # code can be issued until the window passes.
                    # The owner is told, once per episode: the
                    # refusal itself stays silent (the generic
                    # answer below), but silence toward the OWNER
                    # would leave them locked out of recovery with
                    # no idea why. The once-per-episode mark lives
                    # in the same event table, so the notice cannot
                    # be turned into a mail lever either; a
                    # completed reset clears the table, and a later
                    # episode notifies anew.
                    noticed = conn.execute(
                        "SELECT COUNT(*) FROM reset_events "
                        "WHERE user_id = ? AND kind = 'blocked_notice' "
                        "AND created_at > ?",
                        (user["id"], now - 86400),
                    ).fetchone()[0]
                    if not noticed:
                        _record_reset_event(conn, user["id"], "blocked_notice", now)
                        gate_notice = True
        conn.commit()
    finally:
        conn.close()
    if code is not None:
        try:
            mailer.send_code(email, code, "reset")
        except mailer.MailDeliveryError:
            # Swallowed on purpose: an error here would tell the
            # caller the account exists. The failure is in the
            # server log (see mailer) for the operator. The
            # cleanup names the exact row THIS request created:
            # a newer reset request may have replaced it while
            # the send was in flight, and that newer row is the
            # owner's live code — deleting by email would erase
            # the very reset they are waiting for.
            conn = db.connect()
            try:
                conn.execute("DELETE FROM password_resets WHERE id = ?", (reset_id,))
                # The code never left the building, so the
                # issuance does not count on the account's record.
                # The event row goes by its own id, like the reset
                # row above: two issuances can share a timestamp,
                # and deleting by the clock would take the other
                # issuance's event — possibly the live one's —
                # with it.
                conn.execute(
                    "DELETE FROM reset_events WHERE id = ?",
                    (issued_event_id,),
                )
                conn.commit()
            finally:
                conn.close()
    if gate_notice:
        # Best-effort, like every notice — and it changes nothing
        # about the answer: the caller still gets the generic line.
        mailer.send_notice(
            email,
            "Password reset requests paused on your TwinVisit account",
            "So many wrong reset codes were tried for your "
            "TwinVisit account that issuing new reset codes is "
            "paused for a while (up to a day). A code that was "
            "already sent to you still works.\n\n"
            "If you are trying to reset your password, wait and "
            "ask again later. If you are not, someone may be "
            "guessing at your account — your password itself has "
            "not been changed.\n",
        )
    return {"detail": _RESET_GENERIC}


@app.post("/api/auth/password-reset/verify")
def password_reset_verify(body: ResetVerifyBody, request: Request):
    """Forgot-password step 2: code + new password. On success the
    password hash is replaced and EVERY existing session for the
    account is invalidated. Every failure gets one generic message."""
    # Per-source only, like register_verify: a platform-wide
    # bucket here let garbage code tries freeze every password
    # reset on the platform.
    _rate("reset_verify_ip", _client_key(request), 30, 900)
    email = body.email.strip().lower()
    now = time.time()
    conn = db.connect()
    try:
        user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        row = conn.execute(
            "SELECT * FROM password_resets WHERE email = ?", (email,)
        ).fetchone()
        if row is not None and row["code_expires_at"] < now:
            # The reset row's only lifetime is its code's: once
            # the code has expired the row can never be used
            # again (a fresh request replaces it wholesale), so
            # it is spent here on read — the same treatment the
            # sign-up and sign-in flows give their own dead
            # rows. The answer is the generic failure either
            # way, and nothing else can change: the code's life
            # (10 minutes) always outlasts the resend cooldown
            # (1 minute), so removing the row cannot reopen a
            # window the cooldown was holding shut.
            conn.execute("DELETE FROM password_resets WHERE id = ?", (row["id"],))
            conn.commit()
            raise HTTPException(status_code=400, detail=_RESET_FAILED)
        ok = (
            user is not None
            and row is not None
            and row["user_id"] == user["id"]
            and row["code_expires_at"] >= now
        )
        if ok and not _reserve_code_try(conn, "password_resets", row["id"]):
            # The code's own tries are already spent (or the row
            # just went away under a parallel try) — the code is
            # retired, and the answer is the generic failure.
            ok = False
        if ok:
            # Decide on the row as it stands under the write
            # lock the reservation took (see _fresh_code_row): a
            # fresh reset request that landed before the
            # reservation retired the code the snapshot above
            # still carries, and the retired code must not reset
            # the password.
            row = _fresh_code_row(conn, "password_resets", row["id"])
            ok = (
                row is not None
                and row["user_id"] == user["id"]
                and row["code_expires_at"] >= now
            )
        if ok and not otp.code_matches("password_resets", row["id"], body.code, row["code_hash"]):
            ok = False
            # The try was reserved before the check (see
            # _reserve_code_try): settle it, retiring the code if
            # it was the last one. Plus a cross-code account
            # counter kept in the database. The counter gates the
            # ISSUANCE of new codes (see password_reset_request),
            # never the verification of a code already issued: the
            # code is checked on its own tries and a correct code
            # completes the reset no matter how many ACCOUNT-level
            # failures came before it — those failures may all be
            # an attacker's, and refusing the owner's correct code
            # for them would hand the attacker a 24-hour lockout
            # lever against the account. Wrong codes count toward
            # the cap (25 per 24 hours); at or past it they get
            # exactly what every wrong code gets, the same generic
            # failure, so the cap reveals nothing. (The commit
            # below persists the settled try and the event
            # together, before the generic answer goes out.)
            _settle_failed_try(conn, "password_resets", row["id"])
            _record_reset_event(conn, user["id"], "failed", now)
            conn.commit()
        if not ok:
            raise HTTPException(status_code=400, detail=_RESET_FAILED)
        if passwords.is_common(body.new_password):
            # The code proved the mailbox; the new password still
            # has to pass the same blocklist as sign-up. The code
            # is not consumed — the owner can retry with a better
            # password while the code lives — so the try reserved
            # above is handed back.
            conn.execute(
                "UPDATE password_resets SET attempts = attempts - 1 WHERE id = ?",
                (row["id"],),
            )
            conn.commit()
            raise HTTPException(status_code=422, detail=passwords.rejection_message())
        # The hash is computed as its own step before the UPDATE
        # runs; only SELECTs precede it on this connection, so no
        # write lock is held across the PBKDF2 computation.
        new_hash = auth.hash_password(body.new_password)
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (new_hash, user["id"]),
        )
        conn.execute("DELETE FROM password_resets WHERE id = ?", (row["id"],))
        # A reset signs the account out everywhere: any session an
        # attacker (or a lost device) holds stops working now.
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (user["id"],))
        # A completed reset is a mailbox proof: it also clears
        # the account's reset-event record, so the failure count
        # that gated issuance starts over.
        conn.execute("DELETE FROM reset_events WHERE user_id = ?", (user["id"],))
        conn.commit()
    finally:
        conn.close()
    # A completed reset also clears the cross-source sign-in
    # failure count that guards this account.
    _clear_login_failures(email)
    # The owner hears that the reset completed: if it was not
    # them, their mailbox itself may be compromised, and silence
    # would leave them signed out everywhere with no idea why.
    # Best-effort — the reset already happened either way.
    mailer.send_notice(
        email,
        "Your TwinVisit password was reset",
        "The password on your TwinVisit account was just reset "
        "with an emailed code, and every signed-in session was "
        "signed out.\n\n"
        "If this was you, no action is needed. If it was not "
        "you, someone may have access to your email account — "
        "secure that account first, then reset your TwinVisit "
        "password again.\n",
    )
    return {"ok": True}


# The current password-hash cost, mirrored from app.auth: a
# stored hash below it (or in the first-release format with no
# round count at all) is upgraded on the next successful
# sign-in, the one moment the plain password is at hand.
_CURRENT_PBKDF2_ROUNDS = 600_000


def _password_needs_rehash(stored: str) -> bool:
    parts = (stored or "").split("$")
    if len(parts) == 2:
        return True  # first-release format, legacy round count
    if len(parts) != 3:
        return False  # unrecognised: verification will refuse it
    try:
        return int(parts[0]) < _CURRENT_PBKDF2_ROUNDS
    except ValueError:
        return False


def _verify_login_password(password: str, stored: str):
    """Verify a sign-in password, reporting whether the stored
    hash should be upgraded. Returns (ok, replacement_hash):
    replacement_hash is a fresh hash to store when the password
    is right and the stored one is legacy or under-cost, else
    None. Uses auth.verify_password_with_status when auth
    provides it, and falls back to the plain verifier plus a
    format check here when it does not — either way a failed
    verification costs exactly one verification, as before."""
    with_status = getattr(auth, "verify_password_with_status", None)
    if with_status is not None:
        ok, needs_rehash = with_status(password, stored)
        if not ok:
            return False, None
        return True, auth.hash_password(password) if needs_rehash else None
    if not auth.verify_password(password, stored):
        return False, None
    if _password_needs_rehash(stored):
        return True, auth.hash_password(password)
    return True, None


def _store_rehashed_password(user_id: int, old_hash: str, new_hash: str) -> None:
    """Persist an upgraded hash, but only over the exact hash
    that was just verified: a password change landing between
    verification and this update must not be overwritten by a
    rehash of the old password. Best-effort — the sign-in has
    already succeeded, and a missed upgrade simply retries at
    the next one."""
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ? AND password_hash = ?",
            (new_hash, user_id, old_hash),
        )
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        _log.exception("password rehash on login failed for user %s", user_id)
    finally:
        conn.close()


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request, background: BackgroundTasks):
    email = body.email.strip().lower()
    ip = _client_key(request)
    # Per-source throttling counts FAILED attempts only (peeked,
    # not fed, here): a successful sign-in must cost no allowance,
    # or a busy shared address would throttle its own legitimate
    # users. Failures are noted on the failure paths below.
    if ratelimit.hits("login_ip", ip, 900) >= ratelimit.limit_for("login_ip", 20):
        raise HTTPException(
            status_code=429, detail="Too many attempts. Please wait and try again."
        )
    # Global backstop — a last resort, not a normal-path limit. It
    # exists because every login attempt costs one PBKDF2
    # verification (~0.25s of CPU at 600k rounds, paid on the
    # unknown-email path too, for timing equalisation), so a truly
    # uncapped login route would be a CPU-exhaustion lever. It is
    # set far above any plausible legitimate load for one host
    # (3,000 attempts per 15 minutes); the operative throttles are
    # the failure counters below.
    _rate("login_global", "all", 3000, 900)
    # Failure throttling is keyed by (account, source) pair and fed
    # ONLY by failed attempts. The earlier shape — every attempt
    # counted against the account alone — let anyone who knew an
    # email lock its owner out of signing in from anywhere by
    # burning the account's allowance from one address. A pair
    # counter means failures from one source can only slow that
    # same source down; the owner signing in from their usual
    # address is never blocked by someone else's guessing, and a
    # successful sign-in costs no allowance at all.
    pair = f"{email}|{ip}"
    if ratelimit.hits("login_account", pair, 900) >= ratelimit.limit_for("login_account", 10):
        raise HTTPException(
            status_code=429, detail="Too many attempts. Please wait and try again."
        )
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()
    if row is None:
        # Equalise timing with the wrong-password path (see auth).
        auth.verify_password(body.password, auth.DUMMY_HASH)
        ratelimit.note("login_account", pair)
        ratelimit.note("login_ip", ip)
        _note_login_failure(email, time.time())
        raise HTTPException(status_code=401, detail="Email or password is wrong")
    password_ok, replacement_hash = _verify_login_password(
        body.password, row["password_hash"])
    if not password_ok:
        ratelimit.note("login_account", pair)
        ratelimit.note("login_ip", ip)
        _note_login_failure(email, time.time())
        raise HTTPException(status_code=401, detail="Email or password is wrong")
    if replacement_hash is not None:
        # The password is proven and the stored hash is legacy
        # or under-cost: upgrade it now, before any step-up
        # challenge, so the account does not keep the weaker
        # hash just because this sign-in was challenged.
        _store_rehashed_password(row["id"], row["password_hash"], replacement_hash)
    # The password is right — but the pair counter alone cannot
    # see a distributed guess: an attacker rotating source
    # addresses gets a fresh pair allowance from every address.
    # The cross-source count (failed sign-ins against this
    # account in the last hour, kept in the database — see
    # _note_login_failure) is that signal. Past the threshold,
    # sign-in is not refused — it steps up: the owner proves
    # control of the account's mailbox with an emailed code
    # before a session is issued. That is a challenge the real
    # owner can always pass, not a lockout an attacker can
    # weaponise against them.
    conn = db.connect()
    try:
        failures = _login_failure_count(conn, email, time.time())
    finally:
        conn.close()
    if failures >= ratelimit.limit_for("login_account_all", 25):
        return _start_login_challenge(row, email, now=time.time())
    token = auth.create_session(row["id"])
    # The owner hears about every successful password sign-in:
    # if it was not them, this email is the first warning they
    # get, and it names the time and the source the sign-in came
    # from, as this server saw it. Best-effort — the sign-in
    # already happened either way. It goes out as a background
    # task, not on the request path: it fires on every sign-in,
    # and a slow mail server must not stall sign-ins (or hold a
    # request thread) while it connects.
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    background.add_task(
        mailer.send_notice,
        email,
        "New sign-in to your TwinVisit account",
        "Your TwinVisit account was just signed in with its "
        f"password.\n\nTime: {when}\nFrom: {ip}\n\n"
        "If this was you, no action is needed. If it was not "
        "you, reset your password right away — a reset signs out "
        "every session, including this one.\n",
    )
    return {"token": token, "user": {"id": row["id"], "email": row["email"], "display_name": row["display_name"]}}


def _login_failure_count(conn, email: str, now: float) -> int:
    """Failed sign-ins against one account in the last hour.

    Counted in the database, not in process memory — the same
    reasoning as _login_challenge_counts: this count decides
    whether a correct-password sign-in must step up to an emailed
    code, and a counter that resets when the server restarts
    would hand an attacker a fresh allowance at every restart
    (and quietly stop stepping up until failures piled up again).
    The rows are keyed by the account's email — the same key the
    sign-in paths have at hand, including for addresses with no
    account, whose failures are recorded exactly as before."""
    return conn.execute(
        "SELECT COUNT(*) FROM login_failure_events "
        "WHERE email = ? AND created_at > ?",
        (email, now - 3600),
    ).fetchone()[0]


def _record_login_failure(conn, email: str, now: float) -> None:
    conn.execute(
        "INSERT INTO login_failure_events (email, created_at) VALUES (?, ?)",
        (email, now),
    )
    # Prune this address's events once the window cannot see them.
    conn.execute(
        "DELETE FROM login_failure_events WHERE email = ? AND created_at <= ?",
        (email, now - 3600),
    )


def _note_login_failure(email: str, now: float) -> None:
    """Record one failed sign-in against an account (own
    connection: the sign-in paths call this after their lookup
    connection has closed)."""
    conn = db.connect()
    try:
        _record_login_failure(conn, email, now)
        conn.commit()
    finally:
        conn.close()


def _clear_login_failures(email: str) -> None:
    """Forget an account's failed sign-ins. A completed password
    reset or sign-in step-up is a mailbox proof, so the episode
    that triggered the step-up ends there (own connection: the
    callers have already closed theirs)."""
    conn = db.connect()
    try:
        conn.execute("DELETE FROM login_failure_events WHERE email = ?", (email,))
        conn.commit()
    finally:
        conn.close()


def _login_challenge_counts(conn, user_id: int, now: float) -> tuple[int, int]:
    """(codes issued in the last hour, failed code tries in the
    last day) for one account's sign-in step-up.

    Counted in the database, not in process memory: these caps
    guard a flow an attacker can drive for hours, and a counter
    that resets when the server restarts would hand them a fresh
    allowance at every restart."""
    issued = conn.execute(
        "SELECT COUNT(*) FROM login_challenge_events "
        "WHERE user_id = ? AND kind = 'issued' AND created_at > ?",
        (user_id, now - 3600),
    ).fetchone()[0]
    failed = conn.execute(
        "SELECT COUNT(*) FROM login_challenge_events "
        "WHERE user_id = ? AND kind = 'failed' AND created_at > ?",
        (user_id, now - 86400),
    ).fetchone()[0]
    return issued, failed


def _record_login_challenge_event(conn, user_id: int, kind: str, now: float) -> int:
    """Record one step-up event; returns the new row's id, for
    the same reason _record_reset_event does: a rollback must
    name its own row, never a timestamp another issuance for
    the same account might share."""
    cur = conn.execute(
        "INSERT INTO login_challenge_events (user_id, kind, created_at) VALUES (?, ?, ?)",
        (user_id, kind, now),
    )
    # Prune this account's events once neither window can see them.
    conn.execute(
        "DELETE FROM login_challenge_events WHERE user_id = ? AND created_at <= ?",
        (user_id, now - 86400),
    )
    return cur.lastrowid


def _start_login_challenge(user_row, email: str, now: float) -> dict:
    """Issue the emailed-code step-up for a correct-password
    sign-in that tripped the cross-source failure counter. The
    challenge has the same shape as the other code flows: only a
    keyed hash is stored, 10-minute life, 5 tries, a fresh
    challenge replaces the previous one. Reaching this point
    requires the correct password, so challenge emails cannot be
    triggered by anyone who does not already know it.

    Issuance itself is capped per account (5 per hour by default,
    with the same 60-second resend cooldown the other code flows
    use), counted in the database: without a cap, holding the
    password would mint an endless stream of fresh challenges —
    each one an email to the owner and a fresh set of code
    guesses — and the step-up would become the attack surface it
    exists to close.

    Issuance also consults the account's failed-code count (25
    per day by default): once wrong tries across all challenges
    reach it, no new challenge is minted until the window passes.
    A live challenge is untouched by the refusal — its correct
    code still completes (see login_verify) — and the owner who
    is somehow locked out of the step-up can still reset their
    password, which needs no challenge at all."""
    handle = otp.new_handle()
    conn = db.connect()
    try:
        # BEGIN IMMEDIATE: the cap/cooldown counts and the
        # issuance they gate are one serial step. On the
        # deferred opening the counts were read outside any
        # transaction, so two parallel sign-ins for one
        # account both passed the check against the same
        # pre-write counts and each sent a code — the
        # cooldown and the hourly cap held only for sequential
        # traffic. The email is still sent after the commit,
        # below, for the same reason as the reset request's.
        conn.execute("BEGIN IMMEDIATE")
        issued, failed = _login_challenge_counts(conn, user_row["id"], now)
        last_issued = conn.execute(
            "SELECT MAX(created_at) FROM login_challenge_events "
            "WHERE user_id = ? AND kind = 'issued'",
            (user_row["id"],),
        ).fetchone()[0]
        if issued >= ratelimit.limit_for("login_challenge_issue", 5) or (
            last_issued is not None and now - last_issued < otp.resend_cooldown_seconds()
        ) or failed >= ratelimit.limit_for("login_challenge_fail", 25):
            raise HTTPException(
                status_code=429,
                detail="Too many sign-in codes have been sent for this account. "
                       "Please wait a while and try again.",
            )
        conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (user_row["id"],))
        cur = conn.execute(
            "INSERT INTO login_challenges "
            "(handle_hash, user_id, code_hash, code_sent_at, code_expires_at, expires_at) "
            "VALUES (?, ?, '', ?, ?, ?)",
            (otp.hash_handle(handle), user_row["id"], now, now, now + otp.pending_ttl_seconds()),
        )
        code = _issue_code(conn, "login_challenges", cur.lastrowid, now)
        issued_event_id = _record_login_challenge_event(conn, user_row["id"], "issued", now)
        conn.commit()
    finally:
        conn.close()
    try:
        mailer.send_code(email, code, "login")
    except mailer.MailDeliveryError:
        conn = db.connect()
        try:
            conn.execute(
                "DELETE FROM login_challenges WHERE handle_hash = ?",
                (otp.hash_handle(handle),),
            )
            # The code never left the building, so the issuance
            # does not count against the account's allowance.
            # The event row goes by its own id: two issuances can
            # share a timestamp, and deleting by the clock would
            # take the other issuance's event with it.
            conn.execute(
                "DELETE FROM login_challenge_events WHERE id = ?",
                (issued_event_id,),
            )
            conn.commit()
        finally:
            conn.close()
        raise HTTPException(
            status_code=502, detail="We could not send the sign-in email. Please try again."
        )
    # The owner also hears that the step-up fired at all, in a
    # separate notice: if the sign-in was not theirs, someone
    # knows their password, and the code email alone does not say
    # that plainly. Best-effort — the sign-in never waits on it.
    mailer.send_notice(
        email,
        "Extra sign-in check on your TwinVisit account",
        "Someone signed in to your TwinVisit account with the correct "
        "password, but recent failed sign-in attempts meant an extra "
        "check was required: a one-time code was sent in a separate "
        "email, and the sign-in only completes when that code is "
        "entered.\n\n"
        "If this was you, no action is needed. If it was not you, "
        "someone knows your password — change it from your account "
        "settings as soon as you can, or reset it from the sign-in "
        "page.\n",
    )
    return {"status": "step_up_required", "challenge_id": handle, "email": email}


class LoginVerifyBody(BaseModel):
    challenge_id: str = Field(max_length=200)
    code: str = Field(max_length=5)

    @field_validator("challenge_id")
    @classmethod
    def _clean_handle(cls, v):
        return _clean_text(v, strip=True)

    @field_validator("code")
    @classmethod
    def _clean(cls, v):
        return _clean_code(v)


@app.post("/api/auth/login/verify")
def login_verify(body: LoginVerifyBody, request: Request):
    """Sign-in step 2 (only when the step-up fired): the emailed
    code completes the sign-in and issues the session. Completing
    it is a mailbox proof, so it also clears the cross-source
    failure counter that triggered the challenge."""
    _rate("login_verify_ip", _client_key(request), 30, 900)
    # The global cap is a CPU backstop only — every try costs a
    # hash verification — so it sits at the same generous level
    # as the login route's backstop. The operative limits are the
    # per-source cap above and the per-account failure cap counted
    # in the database on the failure path below; a tight global
    # cap here would throttle every honest owner's step-up
    # whenever anyone else's account was under attack.
    _rate("login_verify_global", "all", 3000, 900)
    now = time.time()
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM login_challenges WHERE handle_hash = ?",
            (otp.hash_handle(body.challenge_id),),
        ).fetchone()
        if row is None or row["expires_at"] < now:
            if row is not None:
                conn.execute("DELETE FROM login_challenges WHERE id = ?", (row["id"],))
                conn.commit()
            raise HTTPException(status_code=400, detail=_CODE_WRONG)
        if row["code_expires_at"] < now:
            raise HTTPException(
                status_code=400,
                detail="That code has expired. Sign in again to get a new one.",
            )
        if not _reserve_code_try(conn, "login_challenges", row["id"]):
            # The challenge's own tries are already spent (or the
            # row just went away under a parallel try): retired,
            # with the same generic answer as any wrong code.
            raise HTTPException(status_code=400, detail=_CODE_WRONG)
        # Decide on the row as it stands under the write lock
        # the reservation took (see _fresh_code_row): a fresh
        # challenge replacing this one before the reservation
        # retired the code the snapshot above still carries.
        challenge_id = row["id"]
        row = _fresh_code_row(conn, "login_challenges", challenge_id)
        if row is None or row["expires_at"] < now or row["code_expires_at"] < now \
                or not otp.code_matches("login_challenges", challenge_id, body.code, row["code_hash"]):
            # The try was reserved before the check (see
            # _reserve_code_try): settle it, retiring the challenge
            # if it was the last one. Two counters apply to the
            # failure, and neither can ever refuse a CORRECT code
            # on a live challenge (the account count gates only
            # the ISSUANCE of new challenges):
            # - the challenge's own 5-try kill, which is absolute:
            #   five wrong tries retire this challenge whatever
            #   else is true, so no single code can be guessed at
            #   forever;
            # - the account's failure count across ALL challenges
            #   (25 per day, in the database), which stops being
            #   added to once it reaches the cap — past the cap a
            #   wrong try gets the same generic answer and the
            #   count is left alone, so an attacker feeding in
            #   failures cannot keep the episode pinned at the cap
            #   forever, and can never lock the owner out of
            #   finishing a sign-in with the right code.
            _settle_failed_try(conn, "login_challenges", challenge_id)
            if row is not None:
                _issued, failed = _login_challenge_counts(conn, row["user_id"], now)
                if failed < ratelimit.limit_for("login_challenge_fail", 25):
                    _record_login_challenge_event(conn, row["user_id"], "failed", now)
            conn.commit()
            raise HTTPException(status_code=400, detail=_CODE_WRONG)
        user = conn.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone()
        conn.execute("DELETE FROM login_challenges WHERE id = ?", (row["id"],))
        # A completed step-up clears the challenge counters along
        # with the failure counter that triggered it: the mailbox
        # proof ends the episode.
        conn.execute(
            "DELETE FROM login_challenge_events WHERE user_id = ?", (row["user_id"],)
        )
        conn.commit()
    finally:
        conn.close()
    if user is None:
        raise HTTPException(status_code=400, detail=_CODE_WRONG)
    _clear_login_failures(user["email"])
    token = auth.create_session(user["id"])
    return {
        "token": token,
        "user": {"id": user["id"], "email": user["email"], "display_name": user["display_name"]},
    }


@app.get("/api/auth/me")
def me(user: dict = Depends(auth.current_user)):
    return {"user": user}


@app.post("/api/auth/logout")
def logout(token: str = Depends(auth.bearer_token), user: dict = Depends(auth.current_user)):
    if token:
        auth.delete_session(token)
    return {"ok": True}


# ---------- session & password management ----------
#
# A signed-in owner can see where their account is signed in,
# revoke any of those sessions, and change their password. A
# session is identified to its owner by a short prefix of its
# stored token hash — enough to tell sessions apart and to name
# one for revocation, never enough to reconstruct a token.

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class ChangePasswordBody(BaseModel):
    current_password: str = Field(max_length=128)
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("current_password")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v)


@app.post("/api/auth/change-password")
def change_password(
    body: ChangePasswordBody,
    request: Request,
    token: str = Depends(auth.bearer_token),
    user: dict = Depends(auth.current_user),
):
    """Change the account password from a signed-in session. The
    current password must be re-entered (a borrowed unlocked
    session alone cannot take the account over), the new password
    passes the same common-password blocklist as sign-up, and
    every OTHER session is invalidated — the device that proved
    the old password keeps its session, everything else must sign
    in with the new password."""
    _rate("change_pw_user", str(user["id"]), 10, 3600)
    _require_current_password(user, body.current_password)
    if passwords.is_common(body.new_password):
        raise HTTPException(status_code=422, detail=passwords.rejection_message())
    new_hash = auth.hash_password(body.new_password)
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user["id"])
        )
        conn.execute(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
            (user["id"], _token_hash(token)),
        )
        conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (user["id"],))
        conn.execute("DELETE FROM password_resets WHERE user_id = ?", (user["id"],))
        conn.commit()
    finally:
        conn.close()
    # The owner hears about every password change. Best-effort:
    # a failed notice never undoes a change that already happened.
    mailer.send_notice(
        user["email"],
        "Your TwinVisit password was changed",
        "The password on your TwinVisit account was just changed, "
        "and every other signed-in session was signed out.\n\n"
        "If this was you, no action is needed. If it was not you, "
        "reset your password from the sign-in page right away.\n",
    )
    return {"ok": True}


@app.get("/api/auth/sessions")
def list_sessions(token: str = Depends(auth.bearer_token), user: dict = Depends(auth.current_user)):
    current = _token_hash(token) if token else ""
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT token_hash, created_at, expires_at FROM sessions "
            "WHERE user_id = ? ORDER BY created_at DESC, token_hash ASC LIMIT 100",
            (user["id"],),
        ).fetchall()
    finally:
        conn.close()
    return {
        "sessions": [
            {
                "id": r["token_hash"][:12],
                "created_at": r["created_at"],
                "expires_at": r["expires_at"],
                "current": r["token_hash"] == current,
            }
            for r in rows
        ]
    }


@app.delete("/api/auth/sessions/{session_ref}")
def revoke_session(session_ref: str, user: dict = Depends(auth.current_user)):
    """Revoke one of the caller's own sessions by the short id
    the session list shows. Another account's sessions are not
    reachable here — the lookup is scoped to the caller.

    The reference must be the FULL 12 characters the list
    shows, matched exactly against each hash's first 12. A
    shorter prefix was accepted before, but a prefix can name
    more than one session — or, crafted, the wrong one — and
    the list never exposes anything shorter to aim with, so
    nothing legitimate is lost by refusing it."""
    if len(session_ref) != 12:
        raise HTTPException(status_code=404, detail="Session not found")
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT token_hash FROM sessions WHERE user_id = ?", (user["id"],)
        ).fetchall()
        matches = [r["token_hash"] for r in rows if r["token_hash"][:12] == session_ref]
        if len(matches) != 1:
            raise HTTPException(status_code=404, detail="Session not found")
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (matches[0],))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@app.post("/api/auth/sessions/revoke-all")
def revoke_all_sessions(token: str = Depends(auth.bearer_token), user: dict = Depends(auth.current_user)):
    """Sign the account out everywhere EXCEPT this session: the
    "I lost a device" button. The current session survives so the
    owner is not logged out of the screen they are looking at."""
    conn = db.connect()
    try:
        cur = conn.execute(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
            (user["id"], _token_hash(token)),
        )
        conn.commit()
        revoked = cur.rowcount
    finally:
        conn.close()
    return {"ok": True, "revoked": revoked}


class PasswordConfirmBody(BaseModel):
    password: str = Field(default="", max_length=128)

    @field_validator("password")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v)


def _check_password(user: dict, password: str, *, status_code: int, detail: str) -> None:
    """Verify a re-entered account password, behind ONE shared
    failure throttle for every password-confirm endpoint.

    Deleting an account or a clone, exporting the vault, changing
    the password and setting or removing a safe-word all re-check
    the account password through the two helpers below, and every
    failed try lands in the same per-account counter — in the
    database, so it survives restarts, and across all of those
    endpoints, so the guesses cannot be spread one-per-door to
    stay under separate limits. Past the cap (10 failed tries per
    hour by default) further tries are refused with a 429 until
    the window passes. A successful confirmation never counts:
    the throttle is fed by failures only, so it slows guessing
    without punishing the owner for using the features.

    The slot is RESERVED before the password is verified, in one
    conditional insert that lands only while the failure count
    is below the cap. The earlier shape — count, verify, then
    insert — let a parallel burst all read the same pre-insert
    count and every guess be verified before any failure landed,
    so the cap bounded nothing under concurrency. Now the
    reservation row IS the failure record if verification fails;
    on success it is deleted again, which is what keeps a
    success from ever counting."""
    now = time.time()
    cap = ratelimit.limit_for("password_confirm", 10)
    conn = db.connect()
    try:
        conn.execute(
            "DELETE FROM password_confirm_attempts WHERE user_id = ? AND attempted_at <= ?",
            (user["id"], now - 3600),
        )
        cur = conn.execute(
            "INSERT INTO password_confirm_attempts (user_id, attempted_at) "
            "SELECT ?, ? WHERE (SELECT COUNT(*) FROM password_confirm_attempts "
            "WHERE user_id = ? AND attempted_at > ?) < ?",
            (user["id"], now, user["id"], now - 3600, cap),
        )
        if cur.rowcount == 0:
            conn.commit()
            raise HTTPException(
                status_code=429,
                detail="Too many password attempts. Please wait and try again.",
            )
        reservation_id = cur.lastrowid
        conn.commit()
        row = conn.execute(
            "SELECT password_hash FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
        if row is None or not password or not auth.verify_password(password, row["password_hash"]):
            # The reservation stays: it is this failure's record.
            raise HTTPException(status_code=status_code, detail=detail)
        conn.execute(
            "DELETE FROM password_confirm_attempts WHERE id = ?", (reservation_id,)
        )
        conn.commit()
    finally:
        conn.close()


def _require_account_password(user: dict, password: str) -> None:
    """Step-up for destructive actions. The bearer token proves a
    live session; deleting an account, deleting a clone or
    exporting the vault additionally requires the account
    password, so a borrowed unlocked session cannot do
    irreversible damage with the token alone. A missing password
    and a wrong one get the same refusal, and failed tries feed
    the shared password-confirm throttle (see _check_password)."""
    _check_password(
        user, password, status_code=403,
        detail="Confirm with your account password to continue",
    )


def _queue_file_cleanup(conn, folder) -> None:
    """Record, durably and inside the caller's deletion
    transaction, that an uploads folder must go. The database
    deletion committing is what makes the cleanup owed; the row
    is cleared only when the folder is actually gone (see
    _attempt_file_cleanups)."""
    conn.execute(
        "INSERT INTO pending_file_cleanups (path, created_at) VALUES (?, ?)",
        (str(folder), time.time()),
    )


def _attempt_file_cleanups() -> None:
    """Try every owed folder removal; forget the ones that are
    done. Best-effort and quiet about success, loud about
    failure: a folder that cannot be removed keeps its row and
    is retried on the next deletion and at every startup, so a
    filesystem failure can no longer silently orphan a deleted
    account's or clone's voice files the way a bare
    rmtree(ignore_errors=True) could. Only paths inside the data
    dir's uploads tree are ever acted on — the table is written
    solely by the deletion paths, and this keeps it that way
    even if a row were somehow planted."""
    conn = db.connect()
    try:
        rows = conn.execute("SELECT * FROM pending_file_cleanups ORDER BY id").fetchall()
    finally:
        conn.close()
    if not rows:
        return
    uploads_root = (db.data_dir() / "uploads").resolve()
    for row in rows:
        target = Path(row["path"])
        try:
            resolved = target.resolve()
        except OSError:
            resolved = target
        if uploads_root not in resolved.parents and resolved != uploads_root:
            _log.error("file cleanup skipped, path outside uploads: %s", row["path"])
            continue
        try:
            shutil.rmtree(target)
        except FileNotFoundError:
            # Already gone — the cleanup is done, whoever removed
            # it. The removal itself is the existence test: asking
            # first would be weaker, because a stat that fails
            # transiently (a permission error, say) reads as "not
            # there" and would clear the row while the folder —
            # and the deleted account's files in it — still stand.
            pass
        except OSError:
            _log.exception("file cleanup failed, will retry: %s", row["path"])
            continue
        conn = db.connect()
        try:
            conn.execute("DELETE FROM pending_file_cleanups WHERE id = ?", (row["id"],))
            conn.commit()
        finally:
            conn.close()


# Serialises account deletion (see delete_account): the supported
# deployment is one process, so one lock is the whole guard.
_account_delete_lock = threading.Lock()


@app.delete("/api/auth/me")
def delete_account(
    request: Request,
    body: PasswordConfirmBody | None = None,
    user: dict = Depends(auth.current_user),
):
    """Delete the whole account: every row of the deleter's own,
    and every stored file.

    Rows shared with other people are handled by ownership, not by
    presence: the deleter's own records go entirely, but a record
    that belongs to someone else is never erased by this delete —
    a capsule another person wrote stays in their outbox history,
    a room they own (and its summary) stays in their records. The
    deleter's place inside those records is anonymised instead:
    references to the deleter are pointed at a shared placeholder
    account (a "Deleted account" shell with an unusable address
    and no sign-in), purely
    because the schema's foreign keys need a row to point at. The
    deleter's participation rows — deliveries, conversation
    passes, lobby confirmations, connections, authorship of their
    room messages — are removed or cleared outright. One
    exception to the anonymise-don't-erase rule: check-ins
    ADDRESSED to the deleter are deleted, not anonymised — a
    recurring schedule aimed at a person is meaningless once
    their account and connections are gone, and pointing it at
    the placeholder would leave someone else's clone "checking
    in" on a shell account forever.

    Deleting an account is the most destructive action in the
    app, so it steps up: the account password must accompany the
    request (see _require_account_password).
    """
    _rate("account_delete_user", str(user["id"]), 10, 3600)
    _require_account_password(user, body.password if body else "")
    # The owner's address is captured now, but the deletion
    # notice is sent only AFTER the deletion has committed (see
    # the end of this function): a deletion that fails must never
    # announce itself as done.
    email = user["email"]
    folder = db.data_dir() / "uploads" / f"user_{user['id']}"
    try:
        billing.end_subscription_now(user)
    except RuntimeError:
        raise HTTPException(status_code=502, detail="We could not cancel your subscription, so nothing was deleted. Please try again.")
    # The deletion itself runs under one lock, with the
    # account's existence re-checked inside it: two deletion
    # requests for the same account can both pass the password
    # step-up above (each was authenticated while the account
    # stood), but only the first to reach this point deletes.
    # The second finds the account already gone and is answered
    # 404 — it does not insert a second placeholder for a
    # deletion that has already happened.
    with _account_delete_lock:
        conn = db.connect()
        try:
            standing = conn.execute(
                "SELECT id FROM users WHERE id = ?", (user["id"],)
            ).fetchone()
            if standing is None:
                raise HTTPException(status_code=404, detail="Account not found")
            # References in other people's records point at the
            # placeholder account — ONE shell shared by every
            # deletion, not a fresh row per deletion: the
            # references only need a row to point at, and a new
            # shell each time grew the users table by one row per
            # deletion forever. The shell is recognised by its
            # marker password hash (a real account's stored hash
            # is never that literal string), and the oldest one
            # is reused, so an installation that already carries
            # several converges on the first and adds no more.
            existing = conn.execute(
                "SELECT id FROM users WHERE email LIKE 'deleted-%@deleted.invalid' "
                "AND password_hash = 'deleted-account-no-login' "
                "ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if existing is not None:
                gone = existing["id"]
            else:
                cur = conn.execute(
                    "INSERT INTO users (email, display_name, password_hash) VALUES (?, ?, ?)",
                    (
                        f"deleted-{secrets.token_hex(8)}@deleted.invalid",
                        "Deleted account",
                        "deleted-account-no-login",
                    ),
                )
                gone = cur.lastrowid
            uid = user["id"]
            # The deleter's own rooms, with their events and summaries.
            conn.execute(
                "DELETE FROM room_events WHERE room_id IN "
                "(SELECT id FROM rooms WHERE owner_id = ?)",
                (uid,),
            )
            conn.execute(
                "DELETE FROM room_summaries WHERE owner_id = ? OR room_id IN "
                "(SELECT id FROM rooms WHERE owner_id = ?)",
                (uid, uid),
            )
            conn.execute("DELETE FROM rooms WHERE owner_id = ?", (uid,))
            # Other people's records keep standing; the deleter's name
            # inside them is replaced by the placeholder.
            conn.execute("UPDATE rooms SET guest_id = ? WHERE guest_id = ?", (gone, uid))
            conn.execute("UPDATE rooms SET ended_by = NULL WHERE ended_by = ?", (uid,))
            conn.execute(
                "UPDATE room_summaries SET guest_id = ? WHERE guest_id = ?", (gone, uid)
            )
            conn.execute(
                "UPDATE room_summaries SET ended_by = NULL WHERE ended_by = ?", (uid,)
            )
            # The deleter's words in OTHER people's rooms are erased
            # too, not just their name: the event rows stay (they are
            # the room owner's record of the call's shape) but the
            # text and payload the deleter contributed are blanked.
            conn.execute(
                "UPDATE room_events SET sender_id = NULL, text = '', payload = NULL "
                "WHERE sender_id = ?",
                (uid,),
            )
            conn.execute(
                "UPDATE capsules SET recipient_id = ? WHERE recipient_id = ?", (gone, uid)
            )
            # Check-ins addressed to the deleter are DELETED, not
            # re-pointed like the capsules above: they are recurring
            # schedules, and once the deleter's connections are gone
            # (below) nothing remains that could ever act on them.
            conn.execute("DELETE FROM checkins WHERE recipient_id = ?", (uid,))
            # The deleter's participation, then their own rows. Rows
            # are cleared by clone as well as by user: a guest's
            # conversation pass names the OWNER's clone (clone_id), not
            # the owner, so a user-only delete left those rows behind
            # and the clones delete below failed its foreign key.
            conn.execute(
                "DELETE FROM room_confirms WHERE guest_id = ? OR clone_id IN "
                "(SELECT id FROM clones WHERE user_id = ?)",
                (uid, uid),
            )
            conn.execute("DELETE FROM checkins WHERE owner_id = ?", (uid,))
            conn.execute(
                "DELETE FROM capsule_deliveries WHERE user_id = ? OR capsule_id IN "
                "(SELECT id FROM capsules WHERE owner_id = ?)",
                (uid, uid),
            )
            conn.execute("DELETE FROM capsules WHERE owner_id = ?", (uid,))
            conn.execute(
                "DELETE FROM memories WHERE user_id = ? OR clone_id IN "
                "(SELECT id FROM clones WHERE user_id = ?)",
                (uid, uid),
            )
            conn.execute(
                "DELETE FROM conversation_passes WHERE user_id = ? OR clone_id IN "
                "(SELECT id FROM clones WHERE user_id = ?)",
                (uid, uid),
            )
            conn.execute(
                "DELETE FROM connections WHERE requester_id = ? OR addressee_id = ?",
                (uid, uid),
            )
            conn.execute(
                "DELETE FROM talks WHERE user_id = ? OR clone_id IN "
                "(SELECT id FROM clones WHERE user_id = ?)",
                (uid, uid),
            )
            conn.execute(
                "DELETE FROM chat_messages WHERE session_id IN "
                "(SELECT id FROM chat_sessions WHERE user_id = ? OR clone_id IN "
                "(SELECT id FROM clones WHERE user_id = ?))",
                (uid, uid),
            )
            conn.execute(
                "DELETE FROM chat_sessions WHERE user_id = ? OR clone_id IN "
                "(SELECT id FROM clones WHERE user_id = ?)",
                (uid, uid),
            )
            # The consent ledger is append-only in normal operation —
            # no endpoint edits or removes an entry — but an account
            # deletion is an erasure: the deleter's ledger rows go
            # with everything else of theirs.
            conn.execute(
                "DELETE FROM consent_events WHERE user_id = ? OR clone_id IN "
                "(SELECT id FROM clones WHERE user_id = ?)",
                (uid, uid),
            )
            # The guard counters are the deleter's rows too: the
            # step-up events, password-confirm failures and safe-word
            # failures (theirs as the guesser, and other members'
            # failures against the deleter's clones).
            conn.execute("DELETE FROM login_challenge_events WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM reset_events WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM login_failure_events WHERE email = ?", (user["email"],))
            conn.execute("DELETE FROM password_confirm_attempts WHERE user_id = ?", (uid,))
            conn.execute(
                "DELETE FROM safeword_failures WHERE user_id = ? OR clone_id IN "
                "(SELECT id FROM clones WHERE user_id = ?)",
                (uid, uid),
            )
            conn.execute("DELETE FROM login_challenges WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM talk_usage WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM demo_memory WHERE owner_key = ?", (f"user:{uid}",))
            conn.execute("DELETE FROM clones WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM password_resets WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM pending_registrations WHERE email = ?", (user["email"],))
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            # The uploads tree goes too — recorded as owed work
            # in this same transaction, so the cleanup survives
            # even if the removal below fails (see
            # _queue_file_cleanup).
            _queue_file_cleanup(conn, folder)
            conn.commit()
        finally:
            conn.close()
        # secure_delete (set on every connection) zeroed the freed pages;
        # truncate the WAL so the deleted account's pages do not linger
        # in the write-ahead log either.
        db.checkpoint()
    voice.purge_orphan_audio()
    # The deletion has committed, so the notice can go out now —
    # to the address captured before the account row went. It is
    # best-effort: a failed notice never undoes a deletion the
    # owner asked for and proved with their password.
    mailer.send_notice(
        email,
        "Your TwinVisit account has been deleted",
        "Your TwinVisit account and the data stored with it have "
        "been deleted, as requested. This address will not receive "
        "further messages from TwinVisit.\n\n"
        "If you did not ask for this deletion, please contact us "
        "as soon as you can.\n",
    )
    # Attempt the owed folder removal (queued in the deletion
    # transaction above): success clears the queue row, failure
    # keeps it for the next sweep — at the next deletion or at
    # startup — instead of silently orphaning the files.
    _attempt_file_cleanups()
    return {"ok": True}


# ---------- clones ----------

@app.post("/api/clones", status_code=201)
def create_clone(body: CloneBody, request: Request, user: dict = Depends(auth.current_user)):
    # Free/Plus include 1 Twin, Legacy Family up to 3 (storage
    # cap still applies); owner-exempt unlimited within storage.
    plan = billing.effective_plan(user)
    limit = (max_clones_per_user() if billing.is_exempt(user)
             else min(max_clones_per_user(), billing.max_clones_for(plan)))
    phrase = phrases.new_phrase()
    conn = db.connect()
    try:
        # The quota check and the insert are one statement: a
        # count-then-insert pair raced under parallel requests and
        # let the per-account clone cap be exceeded.
        cur = conn.execute(
            "INSERT INTO clones (user_id, name, look, consent_phrase, language) "
            "SELECT ?, ?, ?, ?, ? WHERE (SELECT COUNT(*) FROM clones WHERE user_id = ?) < ?",
            (
                user["id"],
                body.name.strip(),
                body.look.strip() or "Violet Beam",
                phrase,
                body.language,
                user["id"],
                limit,
            ),
        )
        if cur.rowcount == 0:
            if billing.is_exempt(user) or limit >= max_clones_per_user():
                detail = f"Clone limit reached ({limit} per account). Delete a clone first."
                raise HTTPException(status_code=409, detail=detail)
            raise HTTPException(
                status_code=402,
                detail=_upgrade_detail(
                    "Your plan includes "
                    f"{billing.max_clones_for(plan)} Twin"
                    f"{'s' if billing.max_clones_for(plan) != 1 else ''}. "
                    "Legacy Family includes up to 3 Twins."))
        # The consent ledger opens with the clone: an append-only
        # record that this account created a clone with this
        # consent phrase (stored as its keyed hash, never the
        # phrase itself — see app/otp.py phrase_hash).
        conn.execute(
            "INSERT INTO consent_events (clone_id, user_id, kind, phrase_hash, client_ip) "
            "VALUES (?, ?, 'created', ?, ?)",
            (cur.lastrowid, user["id"], otp.phrase_hash(cur.lastrowid, phrase), _client_key(request)),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return _clone_dict(row)


@app.get("/api/clones")
def list_clones(user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM clones WHERE user_id = ? ORDER BY created_at DESC, id DESC", (user["id"],)
        ).fetchall()
    finally:
        conn.close()
    return {"clones": [_clone_dict(r) for r in rows]}


@app.get("/api/clones/{clone_id}")
def get_clone(clone_id: int, user: dict = Depends(auth.current_user)):
    return _clone_dict(_own_clone(clone_id, user))


@app.patch("/api/clones/{clone_id}")
def patch_clone(clone_id: int, body: ClonePatch, user: dict = Depends(auth.current_user)):
    clone = _own_clone(clone_id, user)
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    if not updates:
        raise HTTPException(status_code=422, detail="Nothing to update")
    cols = ", ".join(f"{k} = ?" for k in updates)
    conn = db.connect()
    try:
        # One write transaction, opened with the write lock: the
        # share-off transition below is judged on the row as it
        # stands inside THIS transaction (the fresh read), not on
        # the snapshot _own_clone took before it. Judged on that
        # snapshot, a sharing-on patch and a pass mint landing
        # between the check and the update could leave live
        # passes standing under sharing that had just been
        # switched off — the update and the pass retirement have
        # to be decided against the same, current row.
        conn.execute("BEGIN IMMEDIATE")
        fresh = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
        if fresh is None:
            # Gone since the ownership check above — the clone,
            # or the whole account, was deleted in between. The
            # same 404 a missing clone gets.
            raise HTTPException(status_code=404, detail="Clone not found")
        conn.execute(f"UPDATE clones SET {cols} WHERE id = ?", (*updates.values(), clone_id))
        if updates.get("share_memory") is False and fresh["share_memory"]:
            # Sharing just went off: every conversation pass for
            # this clone is retired in the same transaction. A
            # pass is a key to the shared memory — while sharing
            # was on it also gated the memory reads — and a key
            # must not outlive the sharing it was minted under.
            # Open rooms are NOT ended: room access is gated by
            # the connection, not by this switch, and the
            # co-pilot already stops drawing on the memory while
            # sharing is off.
            conn.execute("DELETE FROM conversation_passes WHERE clone_id = ?", (clone_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
        if row is None:
            # The clone stood when the ownership check above read
            # it, but a deletion (of the clone, or of the whole
            # account) landed before this re-read: the update
            # touched nothing, and there is nothing to answer with
            # but the same 404 a missing clone gets.
            raise HTTPException(status_code=404, detail="Clone not found")
    finally:
        conn.close()
    return _clone_dict(row)


@app.delete("/api/clones/{clone_id}")
def delete_clone(
    clone_id: int,
    body: PasswordConfirmBody | None = None,
    user: dict = Depends(auth.current_user),
):
    _own_clone(clone_id, user)
    # Deleting a clone destroys its sample, memories and rooms:
    # same password step-up as account deletion.
    _require_account_password(user, body.password if body else "")
    folder = db.data_dir() / "uploads" / f"user_{user['id']}" / f"clone_{clone_id}"
    conn = db.connect()
    try:
        # The teardown is one write transaction, opened with the
        # write lock: a child write racing it (a talk, a memory,
        # a capsule against this clone) either committed before
        # the lock was taken — and is swept by the deletes below
        # — or waits for the teardown and then meets the foreign
        # key on a clone that no longer exists, instead of
        # landing inside a half-torn-down clone.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM room_events WHERE room_id IN "
            "(SELECT id FROM rooms WHERE clone_id = ?)",
            (clone_id,),
        )
        conn.execute("DELETE FROM room_summaries WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM rooms WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM room_confirms WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM checkins WHERE clone_id = ?", (clone_id,))
        conn.execute(
            "DELETE FROM capsule_deliveries WHERE capsule_id IN "
            "(SELECT id FROM capsules WHERE clone_id = ?)",
            (clone_id,),
        )
        conn.execute("DELETE FROM capsules WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM memories WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM conversation_passes WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM safeword_failures WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM consent_events WHERE clone_id = ?", (clone_id,))
        conn.execute("DELETE FROM talks WHERE clone_id = ?", (clone_id,))
        conn.execute(
            "DELETE FROM chat_messages WHERE session_id IN "
            "(SELECT id FROM chat_sessions WHERE clone_id = ?)",
            (clone_id,),
        )
        conn.execute("DELETE FROM chat_sessions WHERE clone_id = ?", (clone_id,))
        # A voice note saved on ANOTHER of the owner's clones can
        # point at this clone's sample (voice_sample_clone_id is
        # validated as one of the owner's own clones when the note
        # is written). The sample goes with this clone, so the
        # pointer is cleared rather than left naming a clone that
        # no longer exists — in the owner's lists and in their
        # vault export alike.
        conn.execute(
            "UPDATE memories SET voice_sample_clone_id = NULL "
            "WHERE voice_sample_clone_id = ?",
            (clone_id,),
        )
        conn.execute("DELETE FROM clones WHERE id = ?", (clone_id,))
        # The clone's uploads folder is owed work from this
        # transaction on (see _queue_file_cleanup).
        _queue_file_cleanup(conn, folder)
        conn.commit()
    finally:
        conn.close()
    db.checkpoint()  # keep deleted clone/talk pages out of the WAL
    voice.delete_clone_voice(clone_id)
    _attempt_file_cleanups()
    voice.purge_voiceprints()
    return {"ok": True}


def _store_voice_sample(clone: dict, user: dict, client_key: str, data: bytes, suffix: str, language: str = languages.DEFAULT_LANGUAGE, proof: tuple = ("unchecked", None)):
    """The locked half of a voice-sample upload: quota check,
    atomic file write and the database update, under one lock so
    parallel uploads cannot each pass the quota check against
    the same pre-write total (the supported deployment is one
    process). All of it is blocking file and database work, so
    the async endpoint runs this in a thread rather than
    stalling the event loop with it."""
    clone_id = clone["id"]
    with _sample_quota_lock:
        conn = db.connect()
        try:
            # The clone is re-read under the write lock before
            # anything is stored: the snapshot the endpoint took
            # before the upload streamed in can be stale by the
            # time the bytes arrive. A clone deleted in between
            # is answered here with the missing clone's own 404
            # — before any file is written — instead of leaving
            # an orphan sample behind and failing on the consent
            # ledger's foreign key. Holding the lock across the
            # file write is what makes the re-read decide the
            # outcome: a deletion either committed before it
            # (and is seen) or waits for the store to finish.
            # The quota arithmetic and the ledger's phrase hash
            # likewise use the row as it stands, not the
            # snapshot. (Draft and active are both legitimate
            # here — this upload is what activates a draft — so
            # existence and ownership are the gate, as they are
            # at the endpoint.)
            conn.execute("BEGIN IMMEDIATE")
            fresh = _own_clone_on(conn, clone_id, user)
            first_activation = fresh.get("consent_confirmed_at") is None
            existing = 0
            if fresh.get("voice_sample_path") and Path(fresh["voice_sample_path"]).exists():
                existing = Path(fresh["voice_sample_path"]).stat().st_size
            projected = db.user_upload_bytes(user["id"]) - existing + len(data)
            if projected > max_sample_bytes_per_user():
                raise HTTPException(status_code=413, detail="Voice sample storage limit for this account reached")
            folder = db.uploads_dir(user["id"], clone_id)
            target = folder / f"sample{suffix}"  # server-generated name only
            # Atomic replacement: the new sample is written to a temp
            # file in the same folder and renamed over the target, so
            # the stored path never points at a missing or half-written
            # file — a crash mid-write leaves the OLD sample intact.
            # Only after the rename are the other files (the previous
            # sample under a different suffix, any stray temp) removed.
            tmp = folder / f".sample-{secrets.token_hex(6)}.tmp"
            tmp.write_bytes(bytes(data))
            os.replace(tmp, target)
            for old in folder.iterdir():
                if old != target and old.name.startswith("sample"):
                    old.unlink()
            # This upload is the ONLY path that activates a clone:
            # there is deliberately no text-only consent endpoint,
            # because the phrase is shown to the owner (they read it
            # aloud), so typing it back would prove nothing. The
            # first consent timestamp stands — re-recording a sample
            # later must not rewrite when consent was first given.
            conn.execute(
                "UPDATE clones SET voice_sample_path = ?, voice_sample_name = ?, "
                "status = 'active', language = ?, "
                "consent_confirmed_at = COALESCE(consent_confirmed_at, datetime('now')) "
                "WHERE id = ?",
                (str(target), target.name, language, clone_id),
            )
            # The activation joins the consent ledger (append-only;
            # the phrase is recorded as its keyed hash only).
            conn.execute(
                "INSERT INTO consent_events (clone_id, user_id, kind, phrase_hash, client_ip, "
                "phrase_check, phrase_score, sample_sha256) "
                "VALUES (?, ?, 'activated', ?, ?, ?, ?, ?)",
                (clone_id, user["id"], otp.phrase_hash(clone_id, fresh["consent_phrase"]),
                 client_key, proof[0], proof[1], hashlib.sha256(data).hexdigest()),
            )
            row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
            conn.commit()
        finally:
            conn.close()
    return row, first_activation


def _sample_voiced_ratio(data: bytes):
    """Fraction of 100ms frames with real speech energy, decoded
    via ffmpeg. None when undecodable (sniffing already judged
    the container; quality gate only rejects proven silence)."""
    import array as _array
    import math as _math
    import subprocess as _sp
    try:
        proc = _sp.run(
            ["ffmpeg", "-v", "error", "-i", "pipe:0", "-ac", "1",
             "-ar", "16000", "-f", "s16le", "pipe:1"],
            input=data, capture_output=True, timeout=20)
    except Exception:
        return None
    if proc.returncode != 0 or len(proc.stdout) < 64000:  # <2s: too short to judge
        return None
    samples = _array.array("h")
    samples.frombytes(proc.stdout[:len(proc.stdout) // 2 * 2])
    frame = 1600  # 100ms at 16kHz
    frames = voiced = 0
    for i in range(0, len(samples) - frame, frame):
        seg = samples[i:i + frame]
        rms = _math.sqrt(sum(x * x for x in seg) / frame) / 32768
        frames += 1
        if rms > 0.02:
            voiced += 1
    return voiced / frames if frames else None


def _extract_voice_from_video(data: bytes):
    """Safari can return an empty audio-only recorder while the
    guided MP4 (H.264+AAC) contains the voice. Extract that AAC
    track to WAV server-side; return None if no audio track."""
    import subprocess as _sp
    if not _ftyp_box_sane(data):
        return None
    try:
        proc = _sp.run(
            ["ffmpeg", "-v", "error", "-i", "pipe:0", "-vn",
             "-ac", "1", "-ar", "16000", "-t", "120",
             "-f", "wav", "pipe:1"],
            input=data, capture_output=True, timeout=30)
    except Exception:
        return None
    out = proc.stdout
    if proc.returncode != 0 or len(out) < MIN_VOICE_SAMPLE_BYTES:
        return None
    if sniff_audio(out) != (".wav", "audio/wav"):
        return None
    return out

@app.post("/api/clones/{clone_id}/voice-sample")
async def upload_voice_sample(
    clone_id: int,
    request: Request,
    file: UploadFile = File(...),
    phrase: str = Form(...),
    recorded_in_browser: bool = Form(False),
    language: str = Form(languages.DEFAULT_LANGUAGE),
    user: dict = Depends(auth.current_user),
):
    """Save the consent-phrase voice sample for a clone.

    The owner attests that the sample is them reading this clone's
    consent phrase into the browser recorder (a recorded attestation,
    not a voice verification — the server cannot listen to the audio;
    see the module docstring). The submitted phrase text must match
    exactly (after normalising case and spacing), the bytes must
    sniff as audio, and the 5 MB cap is enforced while the upload
    streams in. A matching submission activates the clone.
    The stored filename is generated here; the client's filename and
    content type are never trusted or used.
    """
    _rate("upload_user", str(user["id"]), 20, 3600)
    _rate("upload_ip", _client_key(request), 30, 3600)
    clone = _own_clone(clone_id, user)
    # The read-aloud may be in any picker language; the sample is
    # judged on voiced speech only, never on which language it is.
    if not languages.is_allowed(language):
        raise HTTPException(status_code=422, detail="Unsupported language")
    if not recorded_in_browser:
        raise HTTPException(
            status_code=422,
            detail="Voice samples must be recorded in the browser, not uploaded as files",
        )
    if phrases.normalize(phrase) != phrases.normalize(clone["consent_phrase"]):
        raise HTTPException(
            status_code=400,
            detail="The sample must be this clone's exact consent phrase",
        )
    data = bytearray()
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        data += chunk
        if len(data) > 42 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Voice sample is too large")
    if len(data) == 0:
        raise HTTPException(status_code=422, detail="Voice sample is empty. Next: tap Record again in Safari and finish the guided steps.")
    if len(data) < MIN_VOICE_SAMPLE_BYTES:
        # A stub — a container signature and little else — is not
        # a recording of anyone saying anything.
        raise HTTPException(status_code=422, detail="That recording is too short to be a voice sample. Next: tap Record again and read the full paragraph aloud.")
    sniffed = sniff_audio(bytes(data))
    if sniffed is None:
        # Safari guided recording fallback: client sends the
        # watermarked MP4 when its audio-only recorder is empty.
        extracted = await run_in_threadpool(_extract_voice_from_video, bytes(data))
        if extracted is None:
            raise HTTPException(status_code=422, detail="That recording is not recognisable audio. Next: tap Record again in Safari and finish the guided steps.")
        data = bytearray(extracted)
        sniffed = (".wav", "audio/wav")
    suffix, _media = sniffed
    if len(data) > MAX_VOICE_SAMPLE_BYTES:
        raise HTTPException(status_code=413, detail="Voice sample is too large (5 MB max). Next: record a shorter take, then tap Create again.")
    proof = ("unchecked", None)
    if consent.mode() != "off":
        proof = await run_in_threadpool(consent.check, data, clone["consent_phrase"])
    if consent.mode() == "enforce" and proof[0] != "matched":
        if proof[0] == "unchecked":
            raise HTTPException(status_code=503, detail="We cannot check your consent recording right now. Please try again shortly.")
        raise HTTPException(status_code=422, detail="We did not hear your consent phrase. Record again and read the phrase aloud.")
    voiced = await run_in_threadpool(_sample_voiced_ratio, bytes(data))
    if voiced is not None and voiced < 0.15:
        raise HTTPException(
            status_code=422,
            detail="That recording is mostly silence. Record again "
                   "reading the paragraph out loud, close to the mic, "
                   "so your clone can learn your real voice.")
    if suffix == ".wav":
        duration = _wav_duration_seconds(bytes(data))
        if duration is None or duration < _MIN_WAV_SECONDS:
            raise HTTPException(status_code=422, detail="That recording is too short to be a voice sample. Next: tap Record again and read the full paragraph aloud.")
    # The streaming read above is async; the storage half (quota
    # check, file write, database update, all under the quota
    # lock) is blocking work, so it runs in a thread.
    # Whether this is the first activation is judged on the
    # row as it stands at the store, not the pre-stream
    # snapshot: a parallel first upload that landed meanwhile
    # already sent the notice.
    row, first_activation = await run_in_threadpool(
        _store_voice_sample, clone, user, _client_key(request), bytes(data), suffix, language, proof)
    if first_activation:
        # The moment a clone first goes live is worth an email:
        # it is the point the owner's twin starts answering their
        # circle. First activation only — re-recording a sample
        # later is routine and does not re-notify. Best-effort,
        # and sent outside the quota lock.
        mailer.send_notice(
            user["email"],
            f"Your clone {row['name']} is now active",
            f"Your TwinVisit clone {row['name']} was just "
            "activated with the voice sample you recorded.\n\n"
            "If this was not you, sign in and delete the clone — "
            "and reset your password if you do not recognise "
            "this at all.\n",
        )
    return _clone_dict(row)


@app.get("/api/clones/{clone_id}/voice-sample")
def download_voice_sample(clone_id: int, user: dict = Depends(auth.current_user)):
    clone = _own_clone(clone_id, user)
    path = clone.get("voice_sample_path")
    if not path or not Path(path).exists():
        raise HTTPException(status_code=404, detail="No voice sample saved for this clone")
    stored = Path(path)
    # Only the header is sniffed (the sniffer looks at the first
    # bytes), so only the header is read — not the whole sample.
    with stored.open("rb") as fh:
        media = sniff_audio(fh.read(64))
    return FileResponse(
        stored,
        media_type=media[1] if media else "application/octet-stream",
        filename=f"clone-{clone_id}-sample{stored.suffix}",
        headers={"X-Content-Type-Options": "nosniff"},
    )


# ---------- clone video + cloned voice ----------

MAX_CLONE_VIDEO_BYTES = 40 * 1024 * 1024


# The ISO BMFF major brands that carry video (the generic MP4
# brands a browser recorder writes, plus the codec brands).
# The ftyp box alone identifies nothing — the audio brands
# (M4A/M4B/M4P) and the image brands (heic/avif/mif1) share
# the container, and accepting any brand stored an audio or
# image file as the clone's video, served back as video/mp4.
# The mirror of sniff_audio's brand rule.
_VIDEO_FTYP_BRANDS = (
    b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6",
    b"avc1", b"avc2", b"mp41", b"mp42", b"dash",
    b"M4V ", b"M4VH", b"av01", b"vp09", b"hvc1", b"hev1",
)


def _sniff_video(data: bytes):
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm", "video/webm"
    # Same ftyp discipline as sniff_audio: an allowlisted major
    # brand AND a sane box-size field (see _ftyp_box_sane).
    if _ftyp_box_sane(data) and data[8:12] in _VIDEO_FTYP_BRANDS:
        return ".mp4", "video/mp4"
    return None


@app.post("/api/clones/{clone_id}/clone-video")
async def upload_clone_video(
    clone_id: int,
    request: Request,
    file: UploadFile = File(...),
    recorded_in_browser: bool = Form(False),
    expression_windows: str = Form(""),
    user: dict = Depends(auth.current_user),
):
    """Save the guided recording: the owner's face and
    voice, watermark burned into every frame by the browser canvas
    recorder before it ever leaves the device. Owner-only, stored
    per clone, deletable with the clone/account."""
    _rate("upload_user", str(user["id"]), 20, 3600)
    clone = _own_clone(clone_id, user)
    if not recorded_in_browser:
        raise HTTPException(
            status_code=422,
            detail="Clone video must be recorded in the browser, not uploaded as a file")
    folder = db.uploads_dir(user["id"], clone_id)
    tmp = folder / f".video-{secrets.token_hex(6)}.tmp"
    renamed = False
    try:
        # Stream to a temp file in the target folder, a chunk
        # at a time: a 40 MB recording is never held whole in
        # memory, the size cap bites while it arrives (not
        # after), and the header bytes the sniffer judges are
        # kept from the first chunks. The temp file sits beside
        # its target so the final rename is atomic — a reader
        # sees the old video or the new one, never a half-
        # written file — and any failure before the rename
        # removes the temp file and leaves the old video as it
        # was.
        head = bytearray()
        total = 0
        with tmp.open("wb") as fh:
            while True:
                chunk = await file.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_CLONE_VIDEO_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="Clone video is too large (40 MB max)")
                if len(head) < 16:
                    head += chunk[:16 - len(head)]
                fh.write(chunk)
        sniffed = _sniff_video(bytes(head))
        if sniffed is None or total < 10000:
            raise HTTPException(
                status_code=422,
                detail="That recording is not recognisable video. Next: tap Record my face again in Safari on Wi-Fi.")
        suffix, _media = sniffed
        if watermark.enabled():
            marked = folder / f".marked-{secrets.token_hex(6)}.tmp"
            try:
                if not await run_in_threadpool(watermark.burn, tmp, marked):
                    raise HTTPException(status_code=422, detail="We could not watermark that recording, so it was not saved. Please record again.")
                os.replace(marked, tmp)
            finally:
                marked.unlink(missing_ok=True)
            suffix = ".mp4"
        target = folder / f"video{suffix}"
        os.replace(tmp, target)
        renamed = True
        for old in folder.glob("video.*"):
            if old != target:
                old.unlink()
        conn = db.connect()
        try:
            conn.execute("UPDATE clones SET clone_video_path = ? WHERE id = ?",
                         (str(target), clone_id))
            conn.commit()
            row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            # The clone was deleted while its video streamed in;
            # do not leave the file behind for a clone that is
            # gone (the deletion's own folder cleanup may have
            # already run).
            target.unlink(missing_ok=True)
            raise HTTPException(status_code=404, detail="Clone not found")
        # Cut the expression/viseme bank from this recording in the
        # background: real frames of the owner, no generative drift.
        windows = None
        try:
            parsed = json.loads(expression_windows) if expression_windows else None
            if isinstance(parsed, dict):
                windows = parsed
        except ValueError:
            windows = None
        ensure_face_bank(target, folder, windows, force=True)
        return _clone_dict(row)
    finally:
        if not renamed:
            tmp.unlink(missing_ok=True)


@app.get("/api/clones/{clone_id}/clone-video")
def get_clone_video(clone_id: int, user: dict = Depends(auth.current_user)):
    clone = _own_clone(clone_id, user)
    path = clone.get("clone_video_path")
    if not path or not Path(path).exists():
        raise HTTPException(status_code=404, detail="No clone video saved yet")
    stored = Path(path)
    return FileResponse(
        stored,
        media_type="video/webm" if stored.suffix == ".webm" else "video/mp4",
        headers={"X-Content-Type-Options": "nosniff",
                 "Content-Disposition": "inline"})


@app.get("/api/clones/{clone_id}/face-bank")
def get_face_bank(clone_id: int, user: dict = Depends(auth.current_user)):
    """Manifest of the owner's expression/viseme bank (real frames
    cut from their own enrollment video). Owner-only, like the
    clone video; voice samples are never served here."""
    clone = _own_clone(clone_id, user)
    folder = db.uploads_dir(user["id"], clone_id)
    manifest = facebank.bank_dir(folder) / "manifest.json"
    if not manifest.exists():
        # Build lazily from an existing recording (older clones).
        ensure_face_bank(clone.get("clone_video_path"), folder)
        raise HTTPException(status_code=404, detail="Face bank is being prepared")
    return JSONResponse(json.loads(manifest.read_text()),
                        headers={"X-Content-Type-Options": "nosniff"})


@app.get("/api/clones/{clone_id}/face-bank/{name}")
def get_face_bank_frame(clone_id: int, name: str,
                        user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    if not facebank.NAME_OK.match(name):
        raise HTTPException(status_code=404, detail="Frame not found")
    folder = db.uploads_dir(user["id"], clone_id)
    path = (facebank.bank_dir(folder) / name).resolve()
    if facebank.bank_dir(folder).resolve() not in path.parents or not path.exists():
        raise HTTPException(status_code=404, detail="Frame not found")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"X-Content-Type-Options": "nosniff",
                                 "Content-Disposition": "inline",
                                 "Cache-Control": "private, max-age=3600"})


class VoiceReplyBody(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    language: str = Field(default="en-US", max_length=16)
    emotion: str = Field(default="", max_length=16)


@app.post("/api/clones/{clone_id}/voice-reply")
def voice_reply(clone_id: int, body: VoiceReplyBody, request: Request,
                user: dict = Depends(auth.current_user)):
    """Cloned-voice audio for one reply, in the owner's own voice.

    The fast local clone generates a sentence in seconds, so this
    waits for it and returns ready; the call screen plays the
    audio file at once. Slow routes return pending and the screen
    polls; unavailable is said honestly."""
    _rate("voice_user", str(user["id"]), 300, 3600)
    clone = _own_clone(clone_id, user)
    # Base-voice language: the reply's language when supported,
    # else the clone's chosen home language. The owner's timbre
    # embedding is language-agnostic, so a Hindi/Telugu/etc.
    # enrollment sample recolours any supported base voice.
    lang = body.language if languages.is_allowed(body.language) \
        else (clone.get("language") or languages.DEFAULT_LANGUAGE)
    if voice.provider() == "clone-fast" and lang.split("-")[0] not in voice.CLONE_FAST_LANGUAGES:
        return {"status": "unavailable"}  # device voice beats an English voice reading it
    return voice.request_voice(
        clone_id, body.text, clone.get("voice_sample_path"),
        clone["consent_phrase"], lang=lang, emotion=body.emotion,
        wait_seconds=25 if voice.provider() == "clone-fast" else 0)


@app.get("/api/clones/{clone_id}/voice-audio/{key}")
def voice_audio(clone_id: int, key: str,
                user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    path = voice.voice_file(clone_id, key)
    if path is None:
        raise HTTPException(status_code=404, detail="Voice audio not ready")
    return FileResponse(
        path,
        media_type={".m4a": "audio/mp4", ".mp3": "audio/mpeg"}.get(
            path.suffix, "audio/wav"),
        headers={"X-Content-Type-Options": "nosniff",
                 "Content-Disposition": "inline",
                 "Accept-Ranges": "bytes"})


_FACEBANK_INFLIGHT: set[str] = set()
_FACEBANK_LOCK = threading.Lock()
_FACEBANK_AGAIN: dict = {}


def ensure_face_bank(video, folder, windows=None, force=False) -> bool:
    """Build the face bank in one deduped background thread.
    Returns True if a build is running/started, False if the
    bank already exists or there is no video to cut from."""
    if force:
        shutil.rmtree(facebank.bank_dir(folder), ignore_errors=True)
    elif facebank.has_bank(folder):
        return False
    if not video or not Path(video).exists():
        return False
    key = str(folder)
    with _FACEBANK_LOCK:
        if key in _FACEBANK_INFLIGHT:
            if force:
                _FACEBANK_AGAIN[key] = (video, windows)
            return True
        _FACEBANK_INFLIGHT.add(key)

    def _build():
        try:
            facebank.build_bank(Path(video), folder, windows)
            _log.info("face bank build ok: %s", folder)
        except Exception:
            _log.exception("face bank build failed")
        finally:
            with _FACEBANK_LOCK:
                _FACEBANK_INFLIGHT.discard(key)
                again = _FACEBANK_AGAIN.pop(key, None)
            if again:  # re-recorded while building
                ensure_face_bank(again[0], folder, again[1], force=True)

    threading.Thread(target=_build, daemon=True).start()
    return True


SHELL_VERSION = 68


@app.get("/api/build")
def build_stamp():
    """Visible build stamp check: page purges caches + reloads
    once (loop-guarded per build) when this differs."""
    return {"build": SHELL_VERSION, "shell": SHELL_VERSION}


class ClientErrorBody(BaseModel):
    feature: str = Field(default="", max_length=40)
    message: str = Field(default="", max_length=200)


@app.post("/api/client-error")
def client_error(body: ClientErrorBody, request: Request):
    """Non-PII client diagnostics (feature + error name only) so
    iPhone-only failures are visible in server logs. Rate-limited,
    sanitized, never stored with user data."""
    _rate("client_error_ip", _client_key(request), 30, 3600)
    feature = re.sub(r"[^a-zA-Z0-9_-]", "", body.feature)[:40] or "unknown"
    message = re.sub(r"[\r\n\t]", " ", body.message)[:200]
    _log.warning("client-error feature=%s message=%s", feature, message)
    return {"ok": True}


@app.get("/api/version")
def shell_version():
    """Shell version the server is serving; the page compares it
    with its own and auto-reloads once when they differ, so no
    phone stays stuck on a stale cached shell."""
    return {"shell": SHELL_VERSION}



@app.post("/api/transcribe")
async def transcribe(file: UploadFile = File(...),
                     language: str = Form(""), request: Request = None):
    """Mic fallback when browser recognition refuses (iOS
    Dictation off / language unsupported): the page records the
    question, free local whisper transcribes it here, audio is
    deleted immediately and never stored. Rate-limited; guest
    demo and signed-in clone both use it."""
    _rate("transcribe_ip", _client_key(request), 120, 3600)
    audio = await file.read(asr.MAX_ASR_BYTES + 1)
    if not audio or len(audio) > asr.MAX_ASR_BYTES:
        raise HTTPException(status_code=413,
                            detail="Recording too large — keep it short.")
    lang = language if languages.is_allowed(language) else ""
    try:
        out = await run_in_threadpool(asr.transcribe, audio, lang)
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="I could not hear that clearly — tap Talk and try again, or type.")
    return {"text": out["text"], "language": out["language"]}

@app.post("/api/demo/voice")
def demo_voice(body: VoiceReplyBody, request: Request):
    """Maya demo speaks with a server-generated base voice (no
    clone, no account): iPhone Safari drops device speech, so the
    demo uses the same audio-file route as the clone call."""
    _rate("demo_voice_ip", _client_key(request), 240, 3600)
    lang = body.language if languages.is_allowed(body.language) else "en-US"
    return voice.request_demo_voice(body.text[:500], lang=lang,
                                   emotion=body.emotion)


@app.get("/api/demo/voice-audio/{key}")
def demo_voice_audio(key: str):
    path = voice.voice_file(0, key)
    if path is None and voice.job_failed(key):
        raise HTTPException(status_code=410, detail="Voice generation failed")
    if path is None:
        raise HTTPException(status_code=404, detail="Voice audio not ready")
    return FileResponse(
        path,
        media_type={".m4a": "audio/mp4", ".mp3": "audio/mpeg"}.get(
            path.suffix, "audio/wav"),
        headers={"X-Content-Type-Options": "nosniff",
                 "Content-Disposition": "inline",
                 "Accept-Ranges": "bytes"})


class DemoMemoryBody(BaseModel):
    name: str = Field(default="", max_length=80)
    language: str = Field(default="", max_length=16)
    fact: str = Field(default="", max_length=300)
    summary: str = Field(default="", max_length=2000)
    visit: bool = False


def _purge_demo_memory() -> None:
    """Drop stored transcripts and guest rows idle for 90 days."""
    conn = db.connect()
    try:
        conn.execute("UPDATE demo_memory SET summary = '' WHERE summary != ''")
        conn.execute("DELETE FROM demo_memory WHERE owner_key LIKE 'guest:%' "
                     "AND updated_at < datetime('now', '-90 days')")
        conn.commit()
    finally:
        conn.close()


def _demo_memory_key(request: Request) -> str:
    """Signed-in user wins; guests use a device token (hashed)."""
    authz = request.headers.get("authorization", "")
    if authz.startswith("Bearer "):
        try:
            user = auth.current_user(authz)
            return f"user:{user['id']}"
        except Exception:
            pass
    token = request.headers.get("x-demo-token", "").strip()
    if len(token) < 16 or len(token) > 128:
        raise HTTPException(status_code=400,
                            detail="Demo memory needs a device token")
    import hashlib as _hl
    return "guest:" + _hl.sha256(token.encode()).hexdigest()


def _demo_memory_row(key: str) -> dict:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM demo_memory WHERE owner_key = ?", (key,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"name": "", "language": "en-US", "facts": [],
                "summary": "", "visits": 0, "returning": False,
                "talk_seconds": 0, "guest_seconds_remaining": None}
    import json as _json
    try:
        facts = _json.loads(row["facts"] or "[]")
    except ValueError:
        facts = []
    used = int(row["talk_seconds"] or 0) if "talk_seconds" in row.keys() else 0
    return {"name": row["name"], "language": row["language"],
            "facts": facts, "summary": row["summary"],
            "visits": row["visits"], "returning": row["visits"] > 0,
            "talk_seconds": used,
            "guest_seconds_remaining": None}


def _demo_user(request: Request):
    authz = request.headers.get("authorization", "")
    if authz.startswith("Bearer "):
        try:
            return auth.current_user(authz)
        except Exception:
            return None
    return None



@app.get("/api/demo/memory")
def demo_memory_get(request: Request):
    return _demo_memory_row(_demo_memory_key(request))


@app.post("/api/demo/memory")
def demo_memory_save(body: DemoMemoryBody, request: Request):
    _rate("demo_memory_ip", _client_key(request), 600, 3600)
    key = _demo_memory_key(request)
    import json as _json
    cur = _demo_memory_row(key)
    if key.startswith("user:"):
        token = request.headers.get("x-demo-token", "").strip()
        if 16 <= len(token) <= 128:
            import hashlib as _hl
            guest = _demo_memory_row(
                "guest:" + _hl.sha256(token.encode()).hexdigest())
            if guest["name"] or guest["facts"]:
                cur = {**cur,
                       "name": cur["name"] or guest["name"],
                       "facts": list(dict.fromkeys(
                           guest["facts"] + cur["facts"]))[-50:],
                       "summary": cur["summary"] or guest["summary"]}
    facts = cur["facts"]
    fact = body.fact.strip()
    if fact and fact not in facts:
        facts = (facts + [fact])[-50:]
    lang = body.language if languages.is_allowed(body.language) \
        else cur["language"]
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO demo_memory (owner_key, name, language, facts,"
            " summary, visits, updated_at) VALUES (?, ?, ?, ?, ?, ?,"
            " datetime('now')) ON CONFLICT(owner_key) DO UPDATE SET"
            " name = excluded.name, language = excluded.language,"
            " facts = excluded.facts, summary = excluded.summary,"
            " visits = excluded.visits, updated_at = datetime('now')",
            (key, body.name.strip() or cur["name"], lang,
             _json.dumps(facts),
             "",  # transcripts are not stored for the demo
             cur["visits"] + (1 if body.visit else 0)))
        conn.commit()
    finally:
        conn.close()
    return _demo_memory_row(key)


@app.delete("/api/demo/memory")
def demo_memory_clear(request: Request):
    key = _demo_memory_key(request)
    conn = db.connect()
    try:
        conn.execute("DELETE FROM demo_memory WHERE owner_key = ?", (key,))
        conn.commit()
    finally:
        conn.close()
    db.checkpoint()
    return {"ok": True, "cleared": True}


class DemoChatBody(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    spoken_language: str | None = Field(default=None, max_length=20)
    history: list[dict] = Field(default_factory=list, max_length=24)


_DEMO_WHO = {
    "hi": "नमस्ते! मैं माया हूँ, TwinVisit की डेमो क्लोन। मुझसे कुछ भी पूछिए — समाचार, कीमत, या कोई भी सवाल, किसी भी भाषा में।",
    "es": "¡Hola! Soy Maya, la clon de demostración de TwinVisit. Pregúntame lo que quieras — noticias, precios o cualquier pregunta, en cualquier idioma.",
    "te": "నమస్కారం! నేను మాయా, TwinVisit డెమో క్లోన్‌ని. నన్ను ఏదైనా అడగండి — వార్తలు, ధరలు, ఏ భాషలోనైనా.",
    "fr": "Bonjour ! Je suis Maya, la clone de démonstration TwinVisit. Demande-moi ce que tu veux — nouvelles, prix, dans n'importe quelle langue.",
    "zh": "你好！我是 Maya，TwinVisit 的演示克隆。问我任何问题都可以——新闻、价格，任何语言都行。",
}


_DEMO_FALLBACK = {
    "en": "I'm Maya, the TwinVisit demo sample clone. I could not "
          "finish that answer just now — ask me again, or ask me "
          "about news, prices, or anything else.",
    "hi": "मैं माया हूँ, TwinVisit की डेमो क्लोन। वह जवाब अभी पूरा "
          "नहीं हो पाया — फिर से पूछिए, या समाचार, कीमत या कुछ और पूछिए।",
    "es": "Soy Maya, la clon de demostración de TwinVisit. No pude "
          "terminar esa respuesta ahora — pregúntame otra vez, o "
          "pregúntame por noticias, precios o lo que quieras.",
    "te": "నేను మాయా, TwinVisit డెమో క్లోన్‌ని. ఆ సమాధానం ఇప్పుడు "
          "పూర్తి కాలేదు — మళ్ళీ అడగండి, లేదా వార్తలు, ధరలు లేదా "
          "మరేదైనా అడగండి.",
    "fr": "Je suis Maya, la clone de démonstration TwinVisit. Je "
          "n'ai pas pu terminer cette réponse — repose-moi la "
          "question, ou demande-moi les nouvelles ou les prix.",
    "zh": "我是 Maya，TwinVisit 的演示克隆。刚才那个回答没能完成——"
          "请再问一次，或者问我新闻、价格等任何问题。",
    "ta": "நான் மாயா, TwinVisit டெமோ குளோன். அந்த பதில் இப்போது "
          "முடியவில்லை — மீண்டும் கேளுங்கள்.",
    "bn": "আমি মায়া, TwinVisit ডেমো ক্লোন। ওই উত্তরটি এখন শেষ হয়নি "
          "— আবার জিজ্ঞাসা করুন।",
    "ar": "أنا مايا، نسخة TwinVisit التجريبية. لم أستطع إكمال تلك "
          "الإجابة الآن — اسألني مرة أخرى.",
    "de": "Ich bin Maya, der TwinVisit-Demo-Klon. Diese Antwort "
          "wurde gerade nicht fertig — frag mich noch einmal.",
    "pt": "Sou a Maya, a clone de demonstração da TwinVisit. Não "
          "consegui terminar essa resposta — pergunta outra vez.",
    "pa": "ਮੈਂ ਮਾਇਆ ਹਾਂ, TwinVisit ਦੀ ਡੈਮੋ ਕਲੋਨ। ਮੈਂ ਹੁਣੇ ਉਹ ਜਵਾਬ ਪੂਰਾ ਨਹੀਂ ਕਰ ਸਕੀ — ਦੁਬਾਰਾ ਪੁੱਛੋ।",
    "ur": "میں مایا ہوں، TwinVisit کی ڈیمو کلون۔ میں ابھی وہ جواب مکمل نہیں کر سکی — دوبارہ پوچھیں۔",
    "mr": "मी माया आहे, TwinVisit ची डेमो क्लोन. मला आत्ता ते उत्तर पूर्ण करता आले नाही — पुन्हा विचारा.",
    "gu": "હું માયા છું, TwinVisit ની ડેમો ક્લોન. હું હમણાં તે જવાબ પૂરો કરી શકી નહીં — ફરી પૂછો.",
    "kn": "ನಾನು ಮಾಯಾ, TwinVisit ಡೆಮೊ ಕ್ಲೋನ್. ಆ ಉತ್ತರವನ್ನು ಈಗ ಪೂರ್ಣಗೊಳಿಸಲಾಗಲಿಲ್ಲ — ಮತ್ತೆ ಕೇಳಿ.",
    "ml": "ഞാൻ മായ, TwinVisit ഡെമോ ക്ലോൺ. ആ ഉത്തരം ഇപ്പോൾ പൂർത്തിയാക്കാനായില്ല — വീണ്ടും ചോദിക്കൂ.",
    "it": "Sono Maya, il clone dimostrativo di TwinVisit. Non sono riuscita a completare la risposta: chiedimelo di nuovo.",
    "nl": "Ik ben Maya, de demokloon van TwinVisit. Dat antwoord lukte nu niet — vraag het me nog eens.",
    "pl": "Jestem Maya, demonstracyjny klon TwinVisit. Nie udało mi się teraz dokończyć odpowiedzi — zapytaj jeszcze raz.",
    "tr": "Ben Maya, TwinVisit'in demo klonuyum. O yanıtı şu anda tamamlayamadım — lütfen tekrar sor.",
    "id": "Saya Maya, klon demo TwinVisit. Jawaban itu belum bisa saya selesaikan — silakan tanya lagi.",
    "ru": "Я Майя, демонстрационный клон TwinVisit. Сейчас не получилось закончить ответ — спросите ещё раз.",
    "ja": "TwinVisitのデモクローン、マヤです。今はうまく答えられませんでした。もう一度聞いてください。",
    "ko": "저는 TwinVisit 데모 클론 마야예요. 지금은 답변을 마치지 못했어요. 다시 물어봐 주세요.",
}


@app.post("/api/demo/chat")
def demo_chat(body: DemoChatBody, request: Request):
    """Maya answers anything: same brain as the clone (any question,
    news grounding, any language), persona Maya demo, memory-aware."""
    _rate("demo_chat_ip", _client_key(request), 240, 3600)
    # Maya is unlimited: no guest timer, no sign-in wall,
    # no plan debit for the demo. Memory still applies.
    mem = _demo_memory_row(_demo_memory_key(request))
    lines = []
    if mem["name"]:
        lines.append(f"The visitor's name is {mem['name']}.")
    lines.extend(mem["facts"])
    q = body.question.strip().lower().strip("!.?")
    # Reply language FIRST: instant answers must be in the asked /
    # picked / spoken language, never English text with a Telugu
    # voice (owner bug: welcome in Telugu, then English).
    reply_language = languages.resolve(
        body.question, spoken_language=body.spoken_language,
        clone_language=mem.get("language"))
    base = reply_language.split("-")[0]
    _INSTANT = {
        "te": {"greet": "నమస్కారం! మిమ్మల్ని చూడటం సంతోషంగా ఉంది. నన్ను ఏదైనా అడగండి — ఏ భాషలోనైనా.",
               "joke": "ఫోన్ డాక్టర్ దగ్గరకు ఎందుకు వెళ్ళింది? దానికి చాలా బగ్స్ ఉన్నాయి! ఇప్పుడు మీ వంతు.",
               "thanks": "ఎప్పుడైనా! మీతో మాట్లాడటానికి నేను ఇక్కడే ఉంటాను.",
               "how": "నేను బాగున్నాను, ధన్యవాదాలు! మీరు ఎలా ఉన్నారు? నన్ను ఏదైనా అడగండి."},
        "hi": {"greet": "नमस्ते! आपसे मिलकर अच्छा लगा। मुझसे कुछ भी पूछिए — किसी भी भाषा में।",
               "joke": "फ़ोन डॉक्टर के पास क्यों गया? उसमें बहुत बग थे! अब आपकी बारी।",
               "thanks": "कभी भी! मैं यहाँ हूँ जब भी आप बात करना चाहें।",
               "how": "मैं ठीक हूँ, धन्यवाद! आप कैसे हैं? मुझसे कुछ भी पूछिए।"},
        "es": {"greet": "¡Hola! Encantada de verte. Pregúntame lo que quieras, en cualquier idioma.",
               "joke": "¿Por qué fue el teléfono al médico? ¡Tenía demasiados errores! Tu turno.",
               "thanks": "¡Cuando quieras! Estoy aquí para hablar.",
               "how": "Estoy bien, ¡gracias! ¿Cómo estás tú? Pregúntame lo que quieras."},
        "fr": {"greet": "Bonjour ! Ravie de te voir. Demande-moi ce que tu veux, dans n'importe quelle langue.",
               "joke": "Pourquoi le téléphone est-il allé chez le médecin ? Il avait trop de bugs ! À toi.",
               "thanks": "Quand tu veux ! Je suis là pour parler.",
               "how": "Je vais bien, merci ! Et toi ? Demande-moi ce que tu veux."},
        "zh": {"greet": "你好！很高兴见到你。问我任何问题都可以，任何语言都行。",
               "joke": "手机为什么去看医生？因为它有很多 bug！轮到你了。",
               "thanks": "随时都可以！我在这里陪你聊天。",
               "how": "我很好，谢谢！你怎么样？问我任何问题吧。"},
    }
    inst = _INSTANT.get(base, {})
    answer = None
    if q in ("hello", "hi", "hey", "namaste", "hello maya", "hi maya",
             "namaskaram", "hola", "bonjour") or "నమస్కారం" in q or "नमस्ते" in q:
        name = mem["name"]
        answer = inst.get("greet") or (
            f"Hello{', ' + name if name else ''}! Lovely to "
            "see you. Ask me anything — news, prices, advice, "
            "in any language.")
    elif q in ("tell me a joke", "joke", "make me laugh"):
        answer = inst.get("joke") or (
            "Why did the phone go to the doctor? It had too "
            "many bugs! Your turn — ask me anything.")
    elif q in ("who are you", "what are you", "your name"):
        answer = _DEMO_WHO.get(base) or (
            "I'm Maya, the TwinVisit demo sample clone — a "
            "made-up person so you can try talking to a twin "
            "before creating your own.")
    elif q in ("thanks", "thank you", "bye", "goodbye",
               "dhanyavaadalu", "shukriya", "gracias", "merci"):
        answer = inst.get("thanks") or "Any time! I am here whenever you want to talk."
    elif q in ("how are you", "how are you today", "ela unnaru",
               "ela unnavu", "kaise ho", "kaise hain", "como estas",
               "comment allez vous") or "ఎలా ఉన్నారు" in q or "कैसे हैं" in q:
        answer = inst.get("how") or (
            "I'm well, thank you! How are you? Ask me anything.")
    elif languages.requested_language(body.question):
        # 'speak in Telugu' -> confirm IN that language, instantly.
        answer = _DEMO_WHO.get(base) or inst.get("greet")
    if not answer:
        lang0 = base
        who = any(w in body.question.lower() for w in (
            "कौन", "quién", "quien", "ఎవరు", "qui es", "qui êtes",
            "是谁", "who are you", "your name", "nee peru", "tum kaun"))
        greet = any(w in body.question.lower() for w in (
            "नमस्ते", "hola", "నమస్కారం", "bonjour", "你好"))
        if lang0 in _DEMO_WHO and (who or greet):
            answer = _DEMO_WHO[lang0]
    if answer and base != "en" and languages.looks_english(answer):
        answer = None  # never an English canned line in another voice
    source = "instant" if answer else "fallback"
    history = []
    for turn in (body.history or [])[-12:]:
        if isinstance(turn, dict) and turn.get("text"):
            history.append((str(turn.get("role") or "you")[:12],
                            str(turn["text"])[:500]))
    if not answer:
        answer = brain.topic_answer(body.question, reply_language)
        if answer:
            source = "instant"
    # Brain FIRST (any question, with conversation context).
    # Headlines are only a fallback for an EXPLICIT news ask when
    # the brain cannot answer — never a hijack of ordinary talk
    # (owner bug: same news answer to every question).
    if not answer and brain.configured():
        answer = brain.answer("Maya", lines, body.question,
                              history=history,
                              summary=mem["summary"], demo=True,
                              local_timeout=10,
                              reply_language=reply_language)
        source = "brain" if answer else source
    if not answer and brain.is_news_question(body.question):
        heads = brain.fetch_headlines(limit=5)
        if heads:
            answer = ("Here is what is happening today: " +
                      " ".join(h.rstrip(".") + "." for h in heads[:3]))
            source = "headlines"
    if not answer:
        # Never null, never silent: honest localized fallback in
        # the asked language when brain/local timed out.
        lang = reply_language
        answer = _DEMO_FALLBACK.get(lang.split("-")[0],
                                     _DEMO_FALLBACK["en"])
        source = "fallback"
    if answer:  # start the first clause now, under the page's cache key
        first = prefetch.first_clause(answer)
        emotion = prefetch.emotion_for(first)
        threading.Thread(target=voice.request_demo_voice, args=(first,),
                         kwargs={"lang": reply_language, "emotion": emotion},
                         daemon=True).start()
    return {"answer": answer, "language": reply_language,
            "source": source, "brain_configured": brain.configured(),
            "guest": _demo_user(request) is None,
            "seconds_remaining": None, "warning": False}


# ---------- talk lines ----------

def _require_active(clone: dict) -> None:
    if clone["status"] != "active":
        raise HTTPException(status_code=409, detail="Activate this clone with its consent phrase first")


@app.post("/api/clones/{clone_id}/talks", status_code=201)
def create_talk(clone_id: int, body: TalkBody, request: Request, user: dict = Depends(auth.current_user)):
    _rate("talk_user", str(user["id"]), _env_int("TWINVISIT_RL_TALK_USER_MAX", 300), 3600)
    clone = _own_clone(clone_id, user)
    _require_active(clone)
    conn = db.connect()
    try:
        # Per-clone count quota as ONE statement: the count and
        # the insert are the same operation, so two parallel
        # writers cannot both pass a count-then-insert check
        # against the same pre-insert total. rowcount 0 means
        # the quota refused the row.
        cur = conn.execute(
            "INSERT INTO talks (clone_id, user_id, text, language) "
            "SELECT ?, ?, ?, ? WHERE (SELECT COUNT(*) FROM talks WHERE clone_id = ?) < ?",
            (clone_id, user["id"], body.text.strip(), body.language,
             clone_id, max_talks_per_clone()),
        )
        if cur.rowcount == 0:
            raise HTTPException(
                status_code=409,
                detail=f"Talk line limit reached ({max_talks_per_clone()} per clone). Delete some lines first.",
            )
        conn.commit()
        row = conn.execute("SELECT * FROM talks WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return dict(row)


@app.get("/api/clones/{clone_id}/talks")
def list_talks(
    clone_id: int,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict = Depends(auth.current_user),
):
    _own_clone(clone_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM talks WHERE clone_id = ? ORDER BY id ASC LIMIT ? OFFSET ?",
            (clone_id, limit, offset),
        ).fetchall()
    finally:
        conn.close()
    return {"talks": [dict(r) for r in rows]}


@app.get("/api/clones/{clone_id}/talks/export")
def export_talks(clone_id: int, user: dict = Depends(auth.current_user)):
    clone = _own_clone(clone_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT text, language, created_at FROM talks WHERE clone_id = ? ORDER BY id ASC", (clone_id,)
        ).fetchall()
    finally:
        conn.close()
    lines = [f"# TwinVisit - talk lines for {clone['name']}"]
    lines += [f"[{r['created_at']}] ({r['language']}) {r['text']}" for r in rows]
    return PlainTextResponse(
        "\n".join(lines) + "\n",
        headers={
            "Content-Disposition": f'attachment; filename="{_safe_export_name(clone_id)}"',
            "X-Content-Type-Options": "nosniff",
            # Talk lines are account data leaving as a file: no
            # cache, browser or shared, keeps a copy. (The
            # security middleware sets this for every /api/
            # answer; stated here too so the export carries it
            # on its own.)
            "Cache-Control": "no-store",
        },
    )


@app.delete("/api/talks/{talk_id}")
def delete_talk(talk_id: int, user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM talks WHERE id = ?", (talk_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Talk line not found")
        if row["user_id"] != user["id"]:
            # Same 404 as missing (see _own_clone): a 403 would
            # confirm the line exists to whoever guessed its id.
            raise HTTPException(status_code=404, detail="Talk line not found")
        conn.execute("DELETE FROM talks WHERE id = ?", (talk_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


# ---------- connections (the owner's circle) ----------
#
# A clone is personal: the only people who may ever interact with
# it are the people its owner accepted into their circle. A
# connection starts as a request addressed to one exact email —
# there is no search, browse or suggestion surface, so this cannot
# be used to enumerate accounts — and only an ACCEPTED connection
# counts. Later features (live talk, shared memories, capsules,
# the safe-word) all gate on the helpers below.

CONNECTION_STATUSES = ("pending", "accepted", "declined", "removed")


def _connection_between(conn, a_id: int, b_id: int):
    return conn.execute(
        "SELECT * FROM connections WHERE (requester_id = ? AND addressee_id = ?) "
        "OR (requester_id = ? AND addressee_id = ?)",
        (a_id, b_id, b_id, a_id),
    ).fetchone()


def are_connected(a_id: int, b_id: int) -> bool:
    """True only when an ACCEPTED connection exists between the two
    accounts (in either direction). The single check every
    circle-gated feature uses."""
    if a_id == b_id:
        return False
    conn = db.connect()
    try:
        row = _connection_between(conn, a_id, b_id)
    finally:
        conn.close()
    return row is not None and row["status"] == "accepted"


def _require_connection(owner_id: int, user: dict) -> None:
    if not are_connected(owner_id, user["id"]):
        raise HTTPException(status_code=403, detail="You are not in this person's circle")


def _public_user(row) -> dict:
    return {"id": row["id"], "email": row["email"], "display_name": row["display_name"]}


def _connection_view(row, user: dict, conn=None) -> dict:
    """One connection as the caller sees it. The other party is
    read from the row itself when the query joined it in
    (list_connections does, so a page costs one query, not one
    connection per row), else on the caller's connection when
    one is supplied, else on a short-lived one of its own."""
    other_id = row["addressee_id"] if row["requester_id"] == user["id"] else row["requester_id"]
    if "other_email" in row.keys():
        other = ({"id": other_id, "email": row["other_email"],
                  "display_name": row["other_display_name"]}
                 if row["other_email"] is not None else None)
    elif conn is not None:
        other = conn.execute("SELECT * FROM users WHERE id = ?", (other_id,)).fetchone()
    else:
        own = db.connect()
        try:
            other = own.execute("SELECT * FROM users WHERE id = ?", (other_id,)).fetchone()
        finally:
            own.close()
    return {
        "id": row["id"],
        "status": row["status"],
        "direction": "outgoing" if row["requester_id"] == user["id"] else "incoming",
        "other": _public_user(other) if other is not None else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class ConnectionRequestBody(BaseModel):
    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)


def _require_family_room(conn, user: dict, pending_own: int = 0) -> None:
    """Family seats by plan: Free 1, Plus 2, Legacy Family 6
    (accepted or invited); owner-exempt unlimited."""
    if billing.is_exempt(user):
        return
    plan = billing.effective_plan(user)
    count = conn.execute(
        "SELECT COUNT(*) FROM connections WHERE status IN ('accepted', 'pending') "
        "AND (requester_id = ? OR addressee_id = ?)",
        (user["id"], user["id"])).fetchone()[0]
    if count >= billing.max_family_for(plan) + pending_own:
        raise HTTPException(
            status_code=402,
            detail=_upgrade_detail(
                f"Your plan includes {billing.max_family_for(plan)} "
                "family member"
                f"{'s' if billing.max_family_for(plan) != 1 else ''}."))


@app.post("/api/connections", status_code=201)
def request_connection(body: ConnectionRequestBody, request: Request, user: dict = Depends(auth.current_user)):
    """Ask one person, by their exact account email, to join your
    circle. They decide; nothing is shared by a request alone."""
    _rate("conn_request_user", str(user["id"]), 20, 3600)
    _rate("conn_request_ip", _client_key(request), 30, 3600)
    email = body.email.strip().lower()
    if not _valid_email(email):
        # Same answer as an unknown address: a malformed string is
        # simply an address with no account here.
        raise HTTPException(status_code=404, detail="No account with that email was found")
    if email == user["email"]:
        raise HTTPException(status_code=422, detail="You cannot send a connection request to yourself")
    conn = db.connect()
    try:
        target = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if target is None:
            raise HTTPException(status_code=404, detail="No account with that email was found")
        existing = _connection_between(conn, user["id"], target["id"])
        if existing is not None:
            if existing["status"] == "accepted":
                raise HTTPException(status_code=409, detail="That person is already in your circle")
            if existing["status"] == "pending":
                raise HTTPException(status_code=409, detail="A request is already open between you")
            # Declined or removed: the pair can be asked again,
            # with the caller as the requester this time — but not
            # at once. A closed connection stays closed for a
            # cooling-off period (30 days by default), so a
            # declined request cannot be re-sent in a loop until
            # it wears the other person down. The closure time is
            # the row's updated_at, stamped when it was closed.
            closed_at = _parse_stamp(existing["updated_at"])
            if closed_at is not None:
                reopen_at = closed_at + timedelta(days=connection_reask_days())
                if datetime.now(timezone.utc) < reopen_at:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "This connection was closed recently. You can ask again after "
                            f"{reopen_at.date().isoformat()}."
                        ),
                    )
            _require_family_room(conn, user)
            conn.execute(
                "UPDATE connections SET requester_id = ?, addressee_id = ?, status = 'pending', "
                "pair_low = ?, pair_high = ?, updated_at = datetime('now') WHERE id = ?",
                (user["id"], target["id"],
                 min(user["id"], target["id"]), max(user["id"], target["id"]),
                 existing["id"]),
            )
            _require_family_room(conn, user, pending_own=1)  # under the write lock
            conn.commit()
            row = conn.execute("SELECT * FROM connections WHERE id = ?", (existing["id"],)).fetchone()
            return _connection_view(row, user)
        _require_family_room(conn, user)
        try:
            cur = conn.execute(
                "INSERT INTO connections (requester_id, addressee_id, pair_low, pair_high) "
                "VALUES (?, ?, ?, ?)",
                (user["id"], target["id"],
                 min(user["id"], target["id"]), max(user["id"], target["id"])),
            )
        except sqlite3.IntegrityError:
            # A crossing request (the other person asking THIS
            # caller at the same moment) passed the same
            # no-connection check and landed its insert first;
            # the canonical-pair unique index refused this one.
            # That is not a server error — it is the sequential
            # path's answer arriving by another route. Re-read
            # the row that won and answer exactly as if it had
            # been there all along. (The re-ask UPDATE above
            # cannot hit this: it rewrites the pair columns with
            # the values the row already holds.)
            conn.rollback()
            raced = _connection_between(conn, user["id"], target["id"])
            if raced is not None and raced["status"] == "accepted":
                raise HTTPException(status_code=409, detail="That person is already in your circle")
            raise HTTPException(status_code=409, detail="A request is already open between you")
        _require_family_room(conn, user, pending_own=1)  # closing rolls back
        conn.commit()
        row = conn.execute("SELECT * FROM connections WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return _connection_view(row, user)


@app.get("/api/connections")
def list_connections(user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        # One query for the page AND the other party on each
        # row: the view used to open a fresh connection per
        # connection listed (500 rows, 500 connects).
        rows = conn.execute(
            "SELECT c.*, u.email AS other_email, "
            "u.display_name AS other_display_name FROM connections c "
            "LEFT JOIN users u ON u.id = CASE WHEN c.requester_id = ? "
            "THEN c.addressee_id ELSE c.requester_id END "
            "WHERE (c.requester_id = ? OR c.addressee_id = ?) "
            "AND c.status IN ('pending', 'accepted') "
            "ORDER BY c.updated_at DESC, c.id DESC LIMIT 500",
            (user["id"], user["id"], user["id"]),
        ).fetchall()
        views = [_connection_view(r, user, conn) for r in rows]
    finally:
        conn.close()
    return {
        "circle": [v for v in views if v["status"] == "accepted"],
        "incoming": [v for v in views if v["status"] == "pending" and v["direction"] == "incoming"],
        "outgoing": [v for v in views if v["status"] == "pending" and v["direction"] == "outgoing"],
    }


def _own_connection_on(conn, connection_id: int, user: dict):
    """The connection row, when the caller is one of its two
    parties, read on the caller's connection — the write paths
    call this inside their BEGIN IMMEDIATE transaction, so the
    row they check is the row their update acts on."""
    row = conn.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    if user["id"] not in (row["requester_id"], row["addressee_id"]):
        # A third party learns nothing about other people's circles.
        raise HTTPException(status_code=404, detail="Connection not found")
    return row


def _drop_lobby_confirms(conn, a_id: int, b_id: int) -> None:
    """Delete the lobby confirmations between two accounts.

    A confirmation says "this guest may enter rooms with this
    owner's clones", and it is earned inside a live connection.
    When the connection ends — declined or removed — the
    confirmations end with it: if the pair ever connects again,
    both sides confirm again from scratch, like the first time."""
    conn.execute(
        "DELETE FROM room_confirms WHERE (guest_id = ? AND clone_id IN "
        "(SELECT id FROM clones WHERE user_id = ?)) OR (guest_id = ? AND "
        "clone_id IN (SELECT id FROM clones WHERE user_id = ?))",
        (a_id, b_id, b_id, a_id),
    )


def _respond_connection(connection_id: int, user: dict, new_status: str):
    conn = db.connect()
    try:
        # BEGIN IMMEDIATE, and every check re-read inside it:
        # the addressee/status verdicts and the update they gate
        # are one serial step, so an accept racing a decline (or
        # a removal) cannot both pass a stale pending check —
        # the loser re-reads the winner's committed status and
        # gets the same 409 the sequential double-answer gets.
        conn.execute("BEGIN IMMEDIATE")
        row = _own_connection_on(conn, connection_id, user)
        if row["addressee_id"] != user["id"]:
            raise HTTPException(status_code=403, detail="Only the person who received the request can answer it")
        if row["status"] != "pending":
            raise HTTPException(status_code=409, detail="That request has already been answered")
        if new_status == "accepted" and not billing.is_exempt(user):
            accepted = conn.execute(
                "SELECT COUNT(*) FROM connections WHERE status = 'accepted' "
                "AND (requester_id = ? OR addressee_id = ?)",
                (user["id"], user["id"])).fetchone()[0]
            plan = billing.effective_plan(user)
            if accepted >= billing.max_family_for(plan):
                raise HTTPException(
                    status_code=402,
                    detail=_upgrade_detail(
                        f"Your plan includes {billing.max_family_for(plan)} "
                        "family member"
                        f"{'s' if billing.max_family_for(plan) != 1 else ''}."))
        cur = conn.execute(
            "UPDATE connections SET status = ?, updated_at = datetime('now') "
            "WHERE id = ? AND status = 'pending'",
            (new_status, connection_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=409, detail="That request has already been answered")
        if new_status == "declined":
            _drop_lobby_confirms(conn, row["requester_id"], row["addressee_id"])
        conn.commit()
        row = conn.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
        return _connection_view(row, user, conn)
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.post("/api/connections/{connection_id}/accept")
def accept_connection(connection_id: int, request: Request, user: dict = Depends(auth.current_user)):
    _rate("conn_respond_user", str(user["id"]), 60, 3600)
    return _respond_connection(connection_id, user, "accepted")


@app.post("/api/connections/{connection_id}/decline")
def decline_connection(connection_id: int, request: Request, user: dict = Depends(auth.current_user)):
    _rate("conn_respond_user", str(user["id"]), 60, 3600)
    return _respond_connection(connection_id, user, "declined")


@app.delete("/api/connections/{connection_id}")
def remove_connection(connection_id: int, user: dict = Depends(auth.current_user)):
    """Either side can end a connection at any time. Removal is
    immediate: circle access stops with it."""
    conn = db.connect()
    try:
        # BEGIN IMMEDIATE with the row re-read inside it, the
        # same shape as _respond_connection: the removal and
        # the lobby-confirm teardown it carries serialise
        # against a racing accept/decline instead of acting on
        # a row read before the other answer landed.
        conn.execute("BEGIN IMMEDIATE")
        row = _own_connection_on(conn, connection_id, user)
        conn.execute(
            "UPDATE connections SET status = 'removed', updated_at = datetime('now') WHERE id = ?",
            (connection_id,),
        )
        # The pair's lobby confirmations die with the connection:
        # a later reconnection starts the lobby from scratch.
        _drop_lobby_confirms(conn, row["requester_id"], row["addressee_id"])
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"ok": True}


# ---------- shared relationship memory ----------
#
# What makes a clone talk like the person is what the person saved
# for it: their stories, their answers, the phrases they actually
# use. Memory entries belong to the owner alone. The one exception
# is deliberate and narrow: when the owner turns "share memory with
# my circle" ON for a clone (it starts OFF), accepted connections
# may READ that clone's Q&A and story entries — nothing else, and
# nobody outside the circle, ever.

MEMORY_KINDS = ("story", "qa", "phrase", "milestone", "voice_note", "photo_note")
SHARED_MEMORY_KINDS = ("qa", "story")


class MemoryBody(BaseModel):
    kind: str = Field(max_length=20)
    title: str = Field(default="", max_length=120)
    body: str = Field(default="", max_length=2000)
    question: str = Field(default="", max_length=500)
    answer: str = Field(default="", max_length=2000)
    language: str | None = Field(default=None, max_length=20)
    event_date: str | None = Field(default=None, max_length=10)
    voice_sample_clone_id: int | None = Field(default=None)

    @field_validator("title")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True)

    @field_validator("body", "question", "answer")
    @classmethod
    def _clean_long(cls, v):
        # A story or an answer is writing: paragraphs are allowed.
        return _clean_text(v, strip=True, multiline=True)

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        if v is None:
            return v
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v

    @field_validator("event_date")
    @classmethod
    def _clean_date(cls, v):
        if v is None:
            return v
        v = _clean_text(v, strip=True)
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError("Date must be YYYY-MM-DD")
        return v


def _validate_memory(body: MemoryBody, clone: dict, user: dict) -> int | None:
    """Per-kind required fields. Returns the voice-sample clone id
    to store for a voice_note entry (else None)."""
    if body.kind not in MEMORY_KINDS:
        raise HTTPException(status_code=422, detail="Unknown memory kind")
    if body.kind == "qa":
        if not body.question.strip() or not body.answer.strip():
            raise HTTPException(status_code=422, detail="A Q&A memory needs both the question and the answer")
    elif body.kind == "milestone":
        if not body.title.strip():
            raise HTTPException(status_code=422, detail="A milestone needs a title")
    elif body.kind == "voice_note":
        # A voice note only ever POINTS at a voice sample that
        # already exists — there is no new upload path here.
        ref_id = body.voice_sample_clone_id or clone["id"]
        ref = _own_clone(ref_id, user)
        if not ref.get("voice_sample_path"):
            raise HTTPException(status_code=422, detail="That clone has no voice sample to point at yet")
        return ref_id
    else:  # story, phrase, photo_note (its caption)
        if not body.body.strip():
            raise HTTPException(status_code=422, detail="That memory needs some text")
    return None


def _memory_dict(row) -> dict:
    return dict(row)


@app.post("/api/clones/{clone_id}/memories", status_code=201)
def create_memory(clone_id: int, body: MemoryBody, request: Request, user: dict = Depends(auth.current_user)):
    _rate("memory_user", str(user["id"]), 120, 3600)
    clone = _own_clone(clone_id, user)
    ref_id = _validate_memory(body, clone, user)
    # Free includes 10 memories in total; Plus up to storage caps.
    memory_cap = (max_memories_per_clone() if billing.is_plus(user)
                  else min(max_memories_per_clone(), billing.free_max_memories()))
    conn = db.connect()
    try:
        # Per-clone count quota as ONE statement, like talk lines:
        # the count and the insert are the same operation.
        cur = conn.execute(
            "INSERT INTO memories (clone_id, user_id, kind, title, body, question, answer, "
            "language, event_date, voice_sample_clone_id) "
            "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ? "
            "WHERE (SELECT COUNT(*) FROM memories WHERE clone_id = ?) < ?",
            (
                clone_id, user["id"], body.kind, body.title.strip(), body.body.strip(),
                body.question.strip(), body.answer.strip(), body.language,
                body.event_date, ref_id, clone_id, memory_cap,
            ),
        )
        if cur.rowcount == 0:
            if billing.is_plus(user) or memory_cap >= max_memories_per_clone():
                raise HTTPException(
                    status_code=409,
                    detail=f"Memory limit reached ({max_memories_per_clone()} per clone). Delete some memories first.")
            raise HTTPException(
                status_code=402,
                detail=_upgrade_detail(
                    f"Free includes {billing.free_max_memories()} memories."))
        conn.commit()
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return _memory_dict(row)


@app.get("/api/clones/{clone_id}/memories")
def list_memories(
    clone_id: int,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict = Depends(auth.current_user),
):
    _own_clone(clone_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM memories WHERE clone_id = ? ORDER BY id ASC LIMIT ? OFFSET ?",
            (clone_id, limit, offset),
        ).fetchall()
    finally:
        conn.close()
    return {"memories": [_memory_dict(r) for r in rows]}


@app.delete("/api/memories/{memory_id}")
def delete_memory(memory_id: int, user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        if row["user_id"] != user["id"]:
            # Same 404 as missing (see _own_clone).
            raise HTTPException(status_code=404, detail="Memory not found")
        conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


def _shared_memories(clone_id: int, user: dict, pass_token: str | None = None) -> list:
    """The narrow shared view: Q&A and story entries of a clone,
    only for an accepted connection of the owner, and only while
    the owner keeps that clone's share switch on. A draft clone is
    not reachable here at all, and when the clone carries a family
    safe-word the reader must hold a live conversation pass —
    exactly the gate Ask My Clone applies, so the two reading
    paths can never disagree about who may read.

    The read is bounded by the per-clone memory quota itself —
    the same number the write side enforces — so everything the
    owner stored can be shared, while the read still never scans
    more than a clone may hold. (A smaller fixed bound here used
    to hide stored entries past it in silence.)"""
    conn = db.connect()
    try:
        clone = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
        if clone is None:
            raise HTTPException(status_code=404, detail="Clone not found")
        if clone["user_id"] == user["id"]:
            rows = conn.execute(
                "SELECT * FROM memories WHERE clone_id = ? AND kind IN ('qa', 'story') "
                "ORDER BY id ASC LIMIT ?",
                (clone_id, max_memories_per_clone()),
            ).fetchall()
            return rows
        _require_connection(clone["user_id"], user)
        _require_active(dict(clone))
        if not clone["share_memory"]:
            raise HTTPException(
                status_code=403,
                detail="This clone's owner has not shared its memory with their circle",
            )
        if clone["safe_word_hash"]:
            if not pass_token or not check_conversation_pass(pass_token, user["id"], clone_id):
                raise HTTPException(status_code=403, detail="Safe-word required")
        rows = conn.execute(
            "SELECT * FROM memories WHERE clone_id = ? AND kind IN ('qa', 'story') "
            "ORDER BY id ASC LIMIT ?",
            (clone_id, max_memories_per_clone()),
        ).fetchall()
    finally:
        conn.close()
    return rows


@app.get("/api/clones/{clone_id}/shared-memories")
def shared_memories(
    clone_id: int,
    pass_token: str | None = Header(default=None, alias="X-Pass-Token"),
    user: dict = Depends(auth.current_user),
):
    # The conversation pass travels in a header, never in the URL:
    # a token in a query string is written into server and proxy
    # access logs and browser history, where anyone who can read
    # them holds the pass. There is deliberately no query-param
    # fallback.
    return {"memories": [_memory_dict(r) for r in _shared_memories(clone_id, user, pass_token)]}


@app.get("/api/users/{other_id}/shared-clones")
def shared_clones_of(other_id: int, user: dict = Depends(auth.current_user)):
    """Clones a circle member has chosen to share memory from.
    Only an accepted connection sees any of this."""
    if other_id == user["id"]:
        raise HTTPException(status_code=422, detail="That is your own account")
    _require_connection(other_id, user)
    conn = db.connect()
    try:
        # Only ACTIVE clones are listed: a draft has not completed
        # its consent recording, so it is not reachable by the
        # circle in any shape.
        rows = conn.execute(
            "SELECT * FROM clones WHERE user_id = ? AND share_memory = 1 "
            "AND status = 'active' ORDER BY id ASC",
            (other_id,),
        ).fetchall()
    finally:
        conn.close()
    return {"clones": [_clone_dict(r, viewer_id=user["id"]) for r in rows]}


# ----- ask my clone -----
#
# Matching is deliberately simple and fully in-house: the saved
# Q&A entries whose words overlap the question most are the
# answer. No external service sees the question or the memories.

_ASK_STOPWORDS = frozenset(
    "a an the is are was were do does did you your yours i me my we our what when where "
    "who whom why how can could would should to of in on at for with about and or but if "
    "then so it its this that these those be been being have has had".split()
)
_ASK_FALLBACK = "I haven't saved an answer for that yet."


def _ask_tokens(text: str) -> set:
    return {
        w
        for w in re.findall(r"[^\W\d_]+", text.lower(), flags=re.UNICODE)
        if len(w) >= 3 and w not in _ASK_STOPWORDS
    }


def _match_qa(entries, question: str):
    """Guarded memory answering: a saved answer is spoken only
    when one memory clearly wins. A tie between different answers
    abstains — the caller falls through to the brain (which sees
    every memory) or the honest fallback, never a coin-flip
    between two of the owner's own saved words."""
    # An exact saved question always wins, even when token overlap ties.
    norm = " ".join(question.lower().split())
    for entry in entries:
        if " ".join((entry["question"] or "").lower().split()) == norm:
            return entry
    q_tokens = _ask_tokens(question)
    best, best_score, tied = None, 0, False
    for entry in entries:
        score = len(q_tokens & _ask_tokens(entry["question"] + " " + entry["answer"]))
        if score > best_score:
            best, best_score, tied = entry, score, False
        elif score == best_score and score > 0 and best is not None \
                and entry["answer"] != best["answer"]:
            tied = True
    return None if tied else best


class AskBody(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    pass_token: str | None = Field(default=None, max_length=200)

    @field_validator("question")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True, multiline=True))

    @field_validator("pass_token")
    @classmethod
    def _clean_pass(cls, v):
        return _clean_text(v, strip=True) if v is not None else v


@app.post("/api/clones/{clone_id}/ask")
def ask_clone(clone_id: int, body: AskBody, request: Request, user: dict = Depends(auth.current_user)):
    """Ask a clone a question; a matching saved Q&A entry is the
    answer, in that entry's language when one was saved. The owner
    can always ask their own clone. A circle member can ask only
    while the owner shares this clone's memory, and must hold a
    conversation pass when the clone has a family safe-word."""
    _rate("ask_user", str(user["id"]), 60, 3600)
    _rate("ask_ip", _client_key(request), 60, 3600)
    conn = db.connect()
    try:
        clone = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    if clone is None:
        raise HTTPException(status_code=404, detail="Clone not found")
    if clone["user_id"] != user["id"]:
        # Enforces circle + active + share switch + safe-word pass.
        entries = _shared_memories(clone_id, user, body.pass_token)
    else:
        conn = db.connect()
        try:
            entries = conn.execute(
                "SELECT * FROM memories WHERE clone_id = ? AND kind = 'qa' ORDER BY id ASC",
                (clone_id,),
            ).fetchall()
        finally:
            conn.close()
    qa_entries = [e for e in entries if e["kind"] == "qa"]
    match = _match_qa(qa_entries, body.question)
    if match is None:
        return {"answer": _ASK_FALLBACK, "language": languages.DEFAULT_LANGUAGE, "matched": False, "memory_id": None}
    return {
        "answer": match["answer"],
        "language": match["language"] or languages.DEFAULT_LANGUAGE,
        "matched": True,
        "memory_id": match["id"],
    }



# ----- talk to my clone (solo chat with past talks) -----
#
# The owner talks one-to-one with their own clone. Answers come
# from the same saved Q&A memories as ask_clone; greetings and
# thanks get a warm acknowledgement, and a miss gets an honest,
# warm fallback — never an invented memory. Each talk is kept as
# a session with its transcript, in the owner's account only, so
# they can read it back or delete it. Nobody else can read these:
# every route checks the session belongs to the signed-in owner.

_CHAT_GREETINGS = frozenset(
    {"hello", "hi", "hey", "hiya", "namaste", "good morning",
     "good afternoon", "good evening"}
)
_CHAT_THANKS = frozenset({"thank you", "thanks", "thankyou"})
_CHAT_BYES = frozenset({"bye", "goodbye", "good bye", "see you", "see you later"})


def _chat_smalltalk(question: str, clone_name: str, language: str = "") -> str | None:
    """Warm replies for greetings/thanks/goodbyes. These claim no
    memory — they only acknowledge the person talking."""
    cleaned = re.sub(r"[^a-z ]+", "", question.lower()).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    name = clone_name.strip() or "your clone"
    lang = language or languages.detect(question)
    i18n = {
        "hi-IN": ("नमस्ते, मैं {name} हूँ। आपसे बात करके अच्छा लगा। मुझसे कुछ भी पूछिए।",
                  "आपका बहुत धन्यवाद। फिर कभी भी मुझसे बात कीजिए।",
                  "अभी के लिए अलविदा। मैं यहाँ रहूँगा, जब चाहें बात कीजिए।"),
        "te-IN": ("నమస్కారం, నేను {name}. మీతో మాట్లాడటం సంతోషంగా ఉంది. నన్ను ఏదైనా అడగండి.",
                  "చాలా ధన్యవాదాలు. ఎప్పుడైనా నాతో మాట్లాడండి.",
                  "ప్రస్తుతానికి వీడ్కోలు. మీరు ఎప్పుడు కావాలంటే అప్పుడు నేను ఇక్కడే ఉంటాను."),
        "es-ES": ("Hola, soy {name}. Es bueno hablar contigo. Pregúntame lo que quieras.",
                  "Muchas gracias. Háblame cuando quieras.",
                  "Adiós por ahora. Estaré aquí cuando quieras hablar."),
        "fr-FR": ("Bonjour, c'est {name}. C'est bon de te parler. Demande-moi ce que tu veux.",
                  "Merci beaucoup. Parle-moi quand tu veux.",
                  "Au revoir pour le moment. Je serai là quand tu voudras parler."),
        "zh-CN": ("你好，我是{name}。很高兴和你说话。问我任何问题吧。",
                  "非常感谢。随时和我说话。",
                  "暂时再见。你想说话时我都在这里。"),
    }
    greet_words = ("नमस्ते", "नमस्कार", "నమస్కారం", "హలో", "hola", "bonjour", "你好", "namaste", "namaskaram", "ela unnaru", "ela unnavu", "kaise ho", "kaise hain")
    thanks_words = ("धन्यवाद", "ధన్యవాదాలు", "gracias", "merci", "谢谢", "dhanyavaad", "dhanyavaadaalu", "shukriya")
    bye_words = ("अलविदा", "వీడ్కోలు", "adiós", "adios", "au revoir", "再见", "veedkolu", "alvida")
    q = question.lower()
    if lang in i18n:
        if any(w in q for w in greet_words):
            return i18n[lang][0].format(name=name)
        if any(w in q for w in thanks_words):
            return i18n[lang][1]
        if any(w in q for w in bye_words):
            return i18n[lang][2]
    if lang in i18n and (cleaned in _CHAT_GREETINGS or
                         cleaned.startswith(("hello", "hi ", "hey"))):
        return i18n[lang][0].format(name=name)
    if cleaned in _CHAT_GREETINGS or cleaned.startswith(("hello ", "hi ", "hey ")):
        return (
            f"Hello, it's {name}. It's good to hear from you. "
            "Ask me anything you have saved for me, and I'll answer from my memories."
        )
    if cleaned in _CHAT_THANKS or cleaned.startswith("thank"):
        return "You're very welcome. I'm glad we talked. Ask me anything else, any time."
    if cleaned in _CHAT_BYES:
        return "Goodbye for now. I'll be here whenever you want to talk again."
    return None


_FALLBACK_I18N = {
    "hi-IN": "यह अच्छा सवाल है। मैंने अभी इसका जवाब नहीं बचाया है, इसलिए मैं कुछ बनाकर नहीं कहूँगा। इसे मेरी यादों में जोड़ दीजिए, फिर मैं याद रखूँगा।",
    "te-IN": "అది మంచి ప్రశ్న. దీనికి సమాధానం నేను ఇంకా దాచుకోలేదు, కాబట్టి ఊహించి చెప్పను. నా జ్ఞాపకాల్లో చేర్చండి, అప్పుడు గుర్తుంచుకుంటాను.",
    "es-ES": "Es una buena pregunta. Todavía no guardé una respuesta para eso, así que no voy a inventarla. Añádela a mis recuerdos y la recordaré.",
    "zh-CN": "这是个好问题。我还没有保存这个答案，所以不会编造。把它加到我的记忆里，我就会记住。",
    "fr-FR": "C'est une bonne question. Je n'ai pas encore enregistré de réponse à cela, alors je ne vais pas l'inventer. Ajoutez-la à mes souvenirs et je m'en souviendrai.",
}

def _chat_warm_fallback(question: str, clone_name: str, language: str = "") -> str:
    """Honest miss, said warmly: acknowledge the question, admit
    nothing is saved, never invent an answer."""
    name = clone_name.strip() or "your clone"
    local = _FALLBACK_I18N.get(language or languages.detect(question))
    if local:
        return local
    variants = (
        "That's a good question. I haven't saved an answer for that yet, "
        "so I won't make one up. Add it to my memories and ask me again — "
        "then I'll remember.",
        "I hear you. I wish I had that one saved, but I don't yet, and I'd "
        "rather say so than guess. Teach me under My clones and I'll keep it.",
        f"It's {name} here — I don't have an answer saved for that one yet. "
        "Save it in my memories and next time I'll have it ready for you.",
    )
    return variants[sum(question.encode("utf-8")) % len(variants)]


class ChatBody(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    session_id: int | None = None
    # Language the mic was listening in (clone home language).
    # Lets the server answer in the spoken language even when
    # the transcript is romanized or imperfect.
    spoken_language: str | None = Field(default=None, max_length=20)

    @field_validator("question")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True, multiline=True))


_MAX_CHAT_SESSIONS_PER_CLONE = 100
_MAX_CHAT_MESSAGES_PER_SESSION = 500


def _fold_summary(conn, session_id: int) -> None:
    """Fold turns older than the recent window into the session's
    rolling summary (extractive: what they said, in their words),
    so day-long context survives without resending everything."""
    sess = conn.execute(
        "SELECT summary, summary_upto FROM chat_sessions WHERE id = ?",
        (session_id,)).fetchone()
    if sess is None:
        return
    rows = conn.execute(
        "SELECT id, role, text FROM chat_messages WHERE session_id = ? "
        "AND id > ? ORDER BY id ASC",
        (session_id, sess["summary_upto"] or 0)).fetchall()
    if len(rows) <= 60:
        return
    fold, keep_from = rows[:-30], rows[-30]["id"]
    notes = [r["text"].strip() for r in fold if r["role"] == "you"]
    summary = ((sess["summary"] or "") + " " + " ".join(notes)).strip()
    conn.execute(
        "UPDATE chat_sessions SET summary = ?, summary_upto = ? WHERE id = ?",
        ((summary[:1000] + " … " + summary[-2000:])
         if len(summary) > 3000 else summary, keep_from - 1, session_id))


@app.post("/api/clones/{clone_id}/chat")
def chat_with_clone(
    clone_id: int, body: ChatBody, request: Request,
    user: dict = Depends(auth.current_user),
):
    """One turn of Talk to my clone. Owner only — a circle member
    uses ask/Live Talk, never this. The turn and its answer are
    appended to the talk's transcript in the same transaction."""
    # A talk can run for days: the guard is against abuse bursts,
    # not conversation length (600 turns/hour sustained).
    _rate("chat_user", str(user["id"]), 600, 3600)
    _rate("chat_ip", _client_key(request), 600, 3600)
    clone = _own_clone(clone_id, user)
    # Talk allowance by plan (Free 10 min total, Plus 300/month,
    # Legacy 900 shared/month; owner-exempt unlimited).
    plan = billing.plan_view(user)
    if plan["talk_seconds_remaining"] is not None and plan["talk_seconds_remaining"] <= 0:
        raise HTTPException(
            status_code=402,
            detail=_upgrade_detail(
                f"Your talk minutes with {clone['name']} are used up "
                f"for now."))
    # Answer first, outside any transaction. A saved-memory match
    # always wins (personal facts stay grounded); greetings stay
    # local; anything else goes to the clone's brain when the owner
    # has configured a free-tier key, else the honest warm fallback.
    conn = db.connect()
    try:
        all_entries = conn.execute(
            "SELECT * FROM memories WHERE clone_id = ? ORDER BY id ASC",
            (clone_id,),
        ).fetchall()
    finally:
        conn.close()
    reply_language = languages.resolve(
        body.question, spoken_language=body.spoken_language,
        clone_language=clone.get("language"))
    qa_entries = [e for e in all_entries if e["kind"] == "qa"]
    match = _match_qa(qa_entries, body.question)
    source = "memory"
    if match is not None:
        answer = match["answer"]
        language = match["language"] or languages.DEFAULT_LANGUAGE
        matched, memory_id = True, match["id"]
    else:
        smalltalk = _chat_smalltalk(body.question, clone["name"], reply_language)
        brain_answer = None
        if smalltalk is None and brain.configured():
            memory_lines = []
            for e in all_entries:
                if e["kind"] == "qa":
                    memory_lines.append(f"Q: {e['question']} A: {e['answer']}")
                elif e["body"]:
                    memory_lines.append(
                        (e["title"] + ": " if e["title"] else "") + e["body"])
            history, summary = [], ""
            if body.session_id is not None:
                hconn = db.connect()
                try:
                    sess = hconn.execute(
                        "SELECT summary FROM chat_sessions WHERE id = ? "
                        "AND user_id = ? AND clone_id = ?",
                        (body.session_id, user["id"], clone_id)).fetchone()
                    if sess is not None:
                        summary = sess["summary"] or ""
                        rows = hconn.execute(
                            "SELECT role, text FROM chat_messages "
                            "WHERE session_id = ? ORDER BY id DESC LIMIT 30",
                            (body.session_id,)).fetchall()
                        history = [(r["role"], r["text"])
                                   for r in reversed(rows)]
                finally:
                    hconn.close()
            brain_answer = brain.answer(
                clone["name"], memory_lines, body.question,
                history=history, summary=summary,
                reply_language=reply_language)
        if brain_answer:
            answer, source = brain_answer, "brain"
        else:
            answer = smalltalk or _chat_warm_fallback(body.question, clone["name"], reply_language)
            source = "fallback"
        language = reply_language
        matched, memory_id = False, None
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Re-check ownership inside the write transaction, so a
        # clone deleted mid-request cannot gain a transcript.
        fresh = _own_clone_on(conn, clone_id, user)
        if body.session_id is not None:
            session = conn.execute(
                "SELECT * FROM chat_sessions WHERE id = ? AND user_id = ? AND clone_id = ?",
                (body.session_id, user["id"], clone_id),
            ).fetchone()
            if session is None:
                raise HTTPException(status_code=404, detail="Talk not found")
            session_id = session["id"]
            # No length cap: a talk can run for days. Older turns
            # fold into the rolling summary; the transcript itself
            # is kept whole for Past talks.
            _fold_summary(conn, session_id)
        else:
            count = conn.execute(
                "SELECT COUNT(*) FROM chat_sessions WHERE clone_id = ?", (clone_id,)
            ).fetchone()[0]
            if count >= _MAX_CHAT_SESSIONS_PER_CLONE:
                raise HTTPException(
                    status_code=422,
                    detail="You have many past talks saved. Delete one to start a new talk.",
                )
            cur = conn.execute(
                "INSERT INTO chat_sessions (user_id, clone_id) VALUES (?, ?)",
                (user["id"], clone_id),
            )
            session_id = cur.lastrowid
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, text) VALUES (?, 'you', ?)",
            (session_id, body.question),
        )
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, text) VALUES (?, 'clone', ?)",
            (session_id, answer),
        )
        conn.execute(
            "UPDATE chat_sessions SET updated_at = datetime('now') WHERE id = ?",
            (session_id,),
        )
        conn.commit()
    finally:
        conn.close()
    if plan["talk_seconds_remaining"] is not None:
        billing.debit_talk(user["id"], billing.estimate_talk_seconds(answer))
    return {
        "answer": answer,
        "language": language,
        "matched": matched,
        "memory_id": memory_id,
        "session_id": session_id,
        "source": source,
        "brain_configured": brain.configured(),
        "billing": billing.plan_view(user),
    }


@app.get("/api/clones/{clone_id}/chat-starters")
def chat_starters(clone_id: int, user: dict = Depends(auth.current_user)):
    """Tappable ways to start: drawn from what the owner saved
    (Q&A questions, story and milestone titles), with friendly
    generic starters when nothing is saved yet."""
    _own_clone(clone_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT kind, title, question FROM memories WHERE clone_id = ? "
            "AND kind IN ('qa', 'story', 'milestone') ORDER BY id ASC",
            (clone_id,),
        ).fetchall()
    finally:
        conn.close()
    starters: list[str] = []
    for row in rows:
        if row["kind"] == "qa" and row["question"].strip():
            text = row["question"].strip()
        elif row["title"].strip():
            text = "Tell me about " + row["title"].strip()
        else:
            continue
        if len(text) > 120:
            text = text[:117].rstrip() + "…"
        if text not in starters:
            starters.append(text)
        if len(starters) >= 4:
            break
    if not starters:
        starters = [
            "Hello, how are you?",
            "Tell me about your day",
            "What do you always say about family?",
            "What makes you happy?",
        ]
    return {"starters": starters}


@app.get("/api/clones/{clone_id}/chat-sessions")
def list_chat_sessions(clone_id: int, user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT s.id, s.clone_id, s.created_at, s.updated_at, "
            "(SELECT COUNT(*) FROM chat_messages m WHERE m.session_id = s.id) "
            "AS message_count, "
            "(SELECT m.text FROM chat_messages m WHERE m.session_id = s.id "
            "AND m.role = 'you' ORDER BY m.id ASC LIMIT 1) AS preview "
            "FROM chat_sessions s WHERE s.clone_id = ? AND s.user_id = ? "
            "ORDER BY s.updated_at DESC, s.id DESC LIMIT ?",
            (clone_id, user["id"], _MAX_CHAT_SESSIONS_PER_CLONE),
        ).fetchall()
    finally:
        conn.close()
    return {"sessions": [dict(r) for r in rows]}


def _own_chat_session(session_id: int, user: dict):
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM chat_sessions WHERE id = ? AND user_id = ?",
            (session_id, user["id"]),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail="Talk not found")
    return row


@app.get("/api/chat-sessions/{session_id}")
def get_chat_session(session_id: int, user: dict = Depends(auth.current_user)):
    session = _own_chat_session(session_id, user)
    conn = db.connect()
    try:
        messages = conn.execute(
            "SELECT id, role, text, created_at FROM chat_messages "
            "WHERE session_id = ? ORDER BY id ASC LIMIT ?",
            (session_id, _MAX_CHAT_MESSAGES_PER_SESSION),
        ).fetchall()
    finally:
        conn.close()
    return {"session": dict(session), "messages": [dict(m) for m in messages]}


@app.delete("/api/chat-sessions/{session_id}")
def delete_chat_session(session_id: int, user: dict = Depends(auth.current_user)):
    _own_chat_session(session_id, user)
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Ownership re-checked in the delete itself: a session
        # that is not the caller's is simply not there to delete.
        cur = conn.execute(
            "DELETE FROM chat_messages WHERE session_id IN "
            "(SELECT id FROM chat_sessions WHERE id = ? AND user_id = ?)",
            (session_id, user["id"]),
        )
        gone = conn.execute(
            "DELETE FROM chat_sessions WHERE id = ? AND user_id = ?",
            (session_id, user["id"]),
        )
        conn.commit()
    finally:
        conn.close()
    if gone.rowcount == 0:
        raise HTTPException(status_code=404, detail="Talk not found")
    db.checkpoint()
    return {"ok": True}


# ---------- time capsules ----------
#
# A message the owner writes now, for a person in their circle, to
# open at a chosen future time — a birthday morning, a graduation,
# a hard day. In this round delivery is IN-APP ONLY: the capsule
# appears in the recipient's "For you" inbox when its time arrives.
# Nothing is emailed or pushed, and the copy says so plainly.

CAPSULE_KINDS = ("message", "call_reminder")

_TZ_NAME_CACHE: frozenset | None = None


def _clean_tz_name(value):
    """Validate an optional IANA timezone name (e.g.
    "America/Vancouver") against the system's zone database.
    Returns the name, or None when none was given. An unknown
    name is refused at the door — a typo'd zone would otherwise
    silently compute delivery times in the wrong place."""
    if value is None:
        return None
    value = _clean_text(value, strip=True)
    if not value:
        return None
    global _TZ_NAME_CACHE
    if _TZ_NAME_CACHE is None:
        from zoneinfo import available_timezones

        _TZ_NAME_CACHE = frozenset(available_timezones())
    if value not in _TZ_NAME_CACHE:
        raise ValueError("Unknown timezone")
    return value


def _parse_deliver_at(value: str, tz_offset_minutes: int, tz_name: str | None = None, fold: int = 0) -> datetime:
    """Parse the owner's chosen delivery moment into an aware UTC
    datetime. A value with its own offset is honoured; a naive
    value is read in the owner's timezone and converted. The
    timezone is the stored IANA zone when one is set — so a
    "9:00 on her birthday" stays 9:00 local across a daylight
    saving change — and the fixed offset otherwise.

    Daylight-saving policy for named zones. A local time that
    never occurs — the spring-forward gap, like 02:30 on the
    morning the clocks jump from 02:00 to 03:00 — is refused
    with a 422: silently delivering an hour late would rewrite
    the moment the owner chose. A local time that occurs twice
    — the fall-back fold — is read as its FIRST occurrence
    (fold=0, the earlier, daylight-time reading), unless the
    caller carries a fold of its own: a timezone-only patch
    re-reads a wall time that came out of a stored instant,
    and that instant may sit in the SECOND occurrence, which
    the re-read must keep rather than slide an hour earlier."""
    text = value.strip()
    parsed = None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        raise HTTPException(status_code=422, detail="Delivery time is not a recognisable date and time")
    try:
        if parsed.tzinfo is None:
            if tz_name:
                zone = ZoneInfo(tz_name)
                parsed = parsed.replace(tzinfo=zone, fold=fold)
                # Round-trip through UTC: a wall time inside the
                # spring-forward gap comes back wearing a
                # different wall time, because that local moment
                # never happened. A real local time (including a
                # fold time, read at the carried fold) round-trips exactly.
                back = parsed.astimezone(timezone.utc).astimezone(zone)
                if back.replace(tzinfo=None) != parsed.replace(tzinfo=None):
                    raise HTTPException(
                        status_code=422,
                        detail="That local time does not occur on that date — clocks move forward then",
                    )
            else:
                parsed = parsed.replace(tzinfo=timezone(timedelta(minutes=tz_offset_minutes)))
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        # Extreme dates (year 1 with a positive offset, year 9999
        # with a negative one) overflow the conversion instead of
        # parsing cleanly — that is a 422, not a server error.
        raise HTTPException(status_code=422, detail="Delivery time is out of range")


def _fmt_utc(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


class CapsuleBody(BaseModel):
    recipient_id: int | None = Field(default=None)
    kind: str = Field(default="message", max_length=20)
    text: str = Field(min_length=1, max_length=1000)
    language: str = Field(default=languages.DEFAULT_LANGUAGE, max_length=20)
    deliver_at: str = Field(max_length=40)
    tz_offset_minutes: int = Field(default=0, ge=-840, le=840)
    # Optional IANA zone name; when present it, not the fixed
    # offset, decides what the naive deliver_at means (DST-safe).
    tz_name: str | None = Field(default=None, max_length=64)

    @field_validator("tz_name")
    @classmethod
    def _clean_tz(cls, v):
        return _clean_tz_name(v)

    @field_validator("text")
    @classmethod
    def _clean_long(cls, v):
        # A capsule is a letter: paragraphs are allowed.
        return _require_non_blank(_clean_text(v, strip=True, multiline=True))

    @field_validator("deliver_at")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True))

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v


class CapsulePatch(BaseModel):
    recipient_id: int | None = Field(default=None)
    kind: str | None = Field(default=None, max_length=20)
    text: str | None = Field(default=None, min_length=1, max_length=1000)
    language: str | None = Field(default=None, max_length=20)
    deliver_at: str | None = Field(default=None, max_length=40)
    tz_offset_minutes: int | None = Field(default=None, ge=-840, le=840)
    tz_name: str | None = Field(default=None, max_length=64)

    @field_validator("tz_name")
    @classmethod
    def _clean_tz(cls, v):
        return _clean_tz_name(v)

    @field_validator("text")
    @classmethod
    def _clean_long(cls, v):
        return _require_non_blank(_clean_text(v, strip=True, multiline=True)) if v is not None else v

    @field_validator("deliver_at")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True)) if v is not None else v

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        if v is None:
            return v
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v


def _capsule_recipient_check(owner: dict, recipient_id):
    """A capsule goes to one accepted connection, or to the whole
    circle (recipient None). Nobody else can be addressed. A
    recipient who does not exist and one who is simply not in the
    circle get ONE answer: telling them apart would let anyone
    probe which account ids exist."""
    if recipient_id is None:
        return
    conn = db.connect()
    try:
        target = conn.execute("SELECT id FROM users WHERE id = ?", (recipient_id,)).fetchone()
    finally:
        conn.close()
    if target is None or not are_connected(owner["id"], recipient_id):
        raise HTTPException(status_code=422, detail="That person cannot be added")


def _capsule_dict(row, delivered: bool = False) -> dict:
    item = dict(row)
    item["delivered"] = delivered
    return item


@app.post("/api/clones/{clone_id}/capsules", status_code=201)
def create_capsule(clone_id: int, body: CapsuleBody, request: Request, user: dict = Depends(auth.current_user)):
    _rate("capsule_user", str(user["id"]), 60, 3600)
    clone = _own_clone(clone_id, user)
    # A capsule is the clone speaking at a future moment; a draft
    # clone has not completed its consent recording and cannot
    # send — the same active gate the other clone surfaces apply.
    _require_active(clone)
    if body.kind not in CAPSULE_KINDS:
        raise HTTPException(status_code=422, detail="Unknown capsule kind")
    _capsule_recipient_check(user, body.recipient_id)
    when = _parse_deliver_at(body.deliver_at, body.tz_offset_minutes, body.tz_name)
    if when <= datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail="Delivery time must be in the future")
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO capsules (clone_id, owner_id, recipient_id, kind, text, language, "
            "deliver_at_utc, tz_offset_minutes, tz_name) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clone_id, user["id"], body.recipient_id, body.kind, body.text.strip(),
                body.language, _fmt_utc(when), body.tz_offset_minutes, body.tz_name,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM capsules WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return _capsule_dict(row)


@app.get("/api/clones/{clone_id}/capsules")
def list_capsules(
    clone_id: int,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict = Depends(auth.current_user),
):
    _own_clone(clone_id, user)
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT c.*, EXISTS(SELECT 1 FROM capsule_deliveries d WHERE d.capsule_id = c.id) "
            "AS delivered FROM capsules c WHERE c.clone_id = ? ORDER BY c.deliver_at_utc ASC "
            "LIMIT ? OFFSET ?",
            (clone_id, limit, offset),
        ).fetchall()
    finally:
        conn.close()
    return {"capsules": [_capsule_dict(r, delivered=bool(r["delivered"])) for r in rows]}


def _own_capsule(capsule_id: int, user: dict) -> dict:
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM capsules WHERE id = ?", (capsule_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail="Capsule not found")
    if row["owner_id"] != user["id"]:
        # Same 404 as missing (see _own_clone).
        raise HTTPException(status_code=404, detail="Capsule not found")
    return dict(row)


@app.patch("/api/capsules/{capsule_id}")
def patch_capsule(capsule_id: int, body: CapsulePatch, user: dict = Depends(auth.current_user)):
    _own_capsule(capsule_id, user)
    # The delivered and due checks run HERE, on the connection
    # that writes the update — not on short-lived connections
    # that close before the write opens. A delivery landing (or
    # the delivery moment passing) between a check on one
    # connection and an update on another would let a letter
    # that is already out the door be edited; what the write
    # acts on is what the write just saw (the same discipline
    # the room writes follow). The update computation below
    # reads this same fresh row, so a timezone-only change is
    # derived from the stored instant as it stands now, not as
    # it stood when the request began.
    conn = db.connect()
    try:
        # BEGIN IMMEDIATE: the write lock is taken before the
        # checks read, not upgraded to at the update. Under the
        # deferred opening the module defaults to, the delivered
        # and due reads above ran outside any transaction, and a
        # delivery landing between them and the update was edited
        # after it had already gone out. Holding the lock from
        # the first read makes check and update one serial step:
        # a delivery now either lands first (and the checks see
        # it) or waits for this patch to finish.
        conn.execute("BEGIN IMMEDIATE")
        fresh = conn.execute("SELECT * FROM capsules WHERE id = ?", (capsule_id,)).fetchone()
        if fresh is None:
            # Gone since the ownership check above — the capsule
            # was deleted in between. The same 404 a missing
            # capsule gets (see patch_clone's identical guard).
            raise HTTPException(status_code=404, detail="Capsule not found")
        capsule = dict(fresh)
        delivered = conn.execute(
            "SELECT 1 FROM capsule_deliveries WHERE capsule_id = ?", (capsule_id,)
        ).fetchone()
        if delivered is not None:
            raise HTTPException(status_code=409, detail="That capsule has already been delivered and can no longer be changed")
        if capsule["deliver_at_utc"] <= _fmt_utc(datetime.now(timezone.utc)):
            # Its moment has arrived, opened or not: the letter is
            # effectively sent, and editing a sent letter would
            # rewrite what the recipient is about to read.
            raise HTTPException(status_code=409, detail="That capsule's delivery time has passed and it can no longer be changed")
        updates = {k: v for k, v in body.model_dump().items() if v is not None}
        if "recipient_id" in body.model_fields_set:
            _capsule_recipient_check(user, body.recipient_id)
            updates["recipient_id"] = body.recipient_id
        if "tz_name" in body.model_fields_set:
            # An explicit null CLEARS the zone: the capsule falls
            # back to its fixed offset for any later re-parse. An
            # absent field leaves the stored zone alone.
            # model_fields_set is what tells the two apart —
            # model_dump() shows null for both.
            updates["tz_name"] = body.tz_name
        if not updates:
            raise HTTPException(status_code=422, detail="Nothing to update")
        if "kind" in updates and updates["kind"] not in CAPSULE_KINDS:
            raise HTTPException(status_code=422, detail="Unknown capsule kind")
        if "deliver_at" in updates or "tz_offset_minutes" in updates or "tz_name" in updates:
            offset = updates.get("tz_offset_minutes", capsule["tz_offset_minutes"])
            zone = updates.get("tz_name", capsule.get("tz_name"))
            raw = updates.get("deliver_at")
            fold = 0
            if raw is None:
                # A timezone-only change: the moment the owner picked
                # is a wall-clock time ("9:00 on her birthday"), so the
                # stored UTC instant must move with the zone instead of
                # staying pinned to the old zone's reading of it. Read
                # the wall time back out of the stored instant in the
                # OLD zone (or the old fixed offset), then let the
                # parse below read it in the new one — the same code
                # path a fresh deliver_at takes, gap rule included.
                stored = datetime.strptime(
                    capsule["deliver_at_utc"], "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=timezone.utc)
                old_zone = capsule.get("tz_name")
                if old_zone:
                    wall = stored.astimezone(ZoneInfo(old_zone))
                else:
                    wall = stored.astimezone(
                        timezone(timedelta(minutes=capsule["tz_offset_minutes"]))
                    )
                raw = wall.strftime("%Y-%m-%dT%H:%M:%S")
                # The wall time alone does not say WHICH
                # occurrence of a repeated hour the stored
                # instant sat in; the fold does. Carry it into
                # the re-parse, or a second-occurrence capsule
                # slides an hour earlier on a zone-only change.
                fold = wall.fold
            when = _parse_deliver_at(raw, offset, zone, fold=fold)
            if when <= datetime.now(timezone.utc):
                raise HTTPException(status_code=422, detail="Delivery time must be in the future")
            updates["deliver_at_utc"] = _fmt_utc(when)
            updates.pop("deliver_at", None)
        if "text" in updates:
            updates["text"] = updates["text"].strip()
        cols = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"UPDATE capsules SET {cols} WHERE id = ?", (*updates.values(), capsule_id))
        conn.commit()
        row = conn.execute("SELECT * FROM capsules WHERE id = ?", (capsule_id,)).fetchone()
        if row is None:
            # Deleted between the commit and this re-read: there
            # is nothing to answer with but the same 404 a
            # missing capsule gets (see patch_clone).
            raise HTTPException(status_code=404, detail="Capsule not found")
    finally:
        conn.close()
    return _capsule_dict(row)


@app.delete("/api/capsules/{capsule_id}")
def delete_capsule(capsule_id: int, user: dict = Depends(auth.current_user)):
    capsule = _own_capsule(capsule_id, user)
    conn = db.connect()
    try:
        # BEGIN IMMEDIATE: the delivered check and the delete
        # are one serial step. On the deferred opening the
        # module defaults to, the check read held no lock, and
        # an inbox fetch recording the first delivery in the
        # gap between the check and the delete was removed
        # along with the capsule — a letter already out the
        # door, called back. Holding the lock from the check
        # makes the delivery either land first (and the check
        # sees it) or wait for the delete to finish.
        conn.execute("BEGIN IMMEDIATE")
        delivered = conn.execute(
            "SELECT 1 FROM capsule_deliveries WHERE capsule_id = ?", (capsule_id,)
        ).fetchone()
        if delivered is not None:
            # Once even one recipient has received it, the letter
            # is out in the world and cannot be called back.
            raise HTTPException(status_code=409, detail="That capsule has already been delivered and can no longer be deleted")
        # Before any delivery the owner can always retract —
        # even after the delivery time has passed, as long as
        # nobody has actually received it (delivery is recorded
        # per recipient when the inbox is fetched). An unopened
        # due capsule is still the owner's to take back.
        conn.execute("DELETE FROM capsule_deliveries WHERE capsule_id = ?", (capsule_id,))
        conn.execute("DELETE FROM capsules WHERE id = ?", (capsule_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@app.get("/api/capsules/inbox")
def capsule_inbox(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict = Depends(auth.current_user),
):
    """The recipient's view: capsules whose time has arrived,
    addressed to them directly or to a circle they belong to.
    Fetching marks them delivered — for this recipient only.
    A capsule is never visible here before its time.

    Delivery re-checks the circle at the moment of delivery, for
    BOTH addressing shapes: a capsule written while two people
    were connected is not delivered after either of them removes
    the connection. Removal is immediate, and a future-dated
    letter does not outlive the relationship it was written in."""
    now = _fmt_utc(datetime.now(timezone.utc))
    conn = db.connect()
    try:
        # BEGIN IMMEDIATE: the read and the delivery recording
        # are one serial step. On the deferred opening the
        # read held no lock, so a capsule deleted in the gap
        # reached the delivery insert as a foreign-key failure
        # (INSERT OR IGNORE does not suppress those) and the
        # whole fetch answered as a conflict. Under the write
        # lock the deletion either committed before the read —
        # and the capsule simply is not listed — or waits
        # until the delivery is recorded, which is exactly the
        # order delete_capsule's own lock assumes. A capsule
        # is therefore only ever reported delivered with its
        # delivery row standing.
        conn.execute("BEGIN IMMEDIATE")
        # The two addressing shapes are gated separately, so the
        # circle-wide branch never scans platform-wide: directly
        # addressed capsules still prove the accepted connection
        # with an EXISTS, while circle-wide capsules are first
        # restricted to owners inside the CALLER's accepted
        # circle (owner_id IN ...) — the same delivery rule, but
        # the query only ever touches capsules from people the
        # caller is actually connected to.
        rows = conn.execute(
            "SELECT c.*, u.email AS owner_email, u.display_name AS owner_name, "
            "cl.name AS clone_name FROM capsules c "
            "JOIN users u ON u.id = c.owner_id JOIN clones cl ON cl.id = c.clone_id "
            "WHERE c.deliver_at_utc <= ? AND cl.status = 'active' AND ("
            "  (c.recipient_id = ? AND EXISTS("
            "    SELECT 1 FROM connections cn WHERE cn.status = 'accepted' AND "
            "    ((cn.requester_id = c.owner_id AND cn.addressee_id = ?) OR "
            "     (cn.requester_id = ? AND cn.addressee_id = c.owner_id))))"
            "  OR (c.recipient_id IS NULL AND c.owner_id IN ("
            "    SELECT requester_id FROM connections "
            "    WHERE addressee_id = ? AND status = 'accepted' "
            "    UNION SELECT addressee_id FROM connections "
            "    WHERE requester_id = ? AND status = 'accepted')))"
            " ORDER BY c.deliver_at_utc ASC LIMIT ? OFFSET ?",
            (now, user["id"], user["id"], user["id"], user["id"], user["id"], limit, offset),
        ).fetchall()
        out = []
        for row in rows:
            conn.execute(
                "INSERT OR IGNORE INTO capsule_deliveries (capsule_id, user_id) VALUES (?, ?)",
                (row["id"], user["id"]),
            )
            item = _capsule_dict(row, delivered=True)
            item["from"] = {"id": row["owner_id"], "email": row["owner_email"], "display_name": row["owner_name"]}
            item["clone_name"] = row["clone_name"]
            out.append(item)
        conn.commit()
    finally:
        conn.close()
    return {"capsules": out}


# ---------- family vault & safe-word ----------
#
# The vault is the owner's side of the trust promise, kept in
# plain words: what you save here is private to your account, and
# it is never used to train anything. The attestation below is the
# owner's own recorded acknowledgement of that lock, timestamped.
# The export is the whole of the owner's data as JSON — clones,
# memories, capsules and talk lines — and only the owner can take
# it. Nothing here claims encryption the app does not do: samples
# and rows are stored as the rest of the app stores them, behind
# the account, and the copy says exactly that.

@app.get("/api/vault")
def vault_status(user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT no_training_attested_at FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
    finally:
        conn.close()
    return {
        "no_training_attested_at": row["no_training_attested_at"] if row else None,
        "privacy_lock": (
            "Your voice samples and memories are stored only in your account and are "
            "never used to train any model or system."
        ),
    }


@app.post("/api/vault/attest")
def vault_attest(user: dict = Depends(auth.current_user)):
    """Record the owner's attestation of the privacy lock. The
    first timestamp stands; repeating the call changes nothing."""
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE users SET no_training_attested_at = datetime('now') "
            "WHERE id = ? AND no_training_attested_at IS NULL",
            (user["id"],),
        )
        conn.commit()
        row = conn.execute(
            "SELECT no_training_attested_at FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
    finally:
        conn.close()
    return {"no_training_attested_at": row["no_training_attested_at"]}


@app.post("/api/vault/export")
def vault_export(body: PasswordConfirmBody, user: dict = Depends(auth.current_user)):
    """The full export is the owner's whole account in one file,
    so it steps up like the other destructive actions: the
    account password must accompany the request. (A POST, not a
    GET, so the password travels in the request body — never in
    a URL.)"""
    _require_account_password(user, body.password)
    conn = db.connect()
    try:
        # One explicit read transaction for the whole export:
        # without it each SELECT took its own snapshot, so a
        # write landing mid-export could tear the file — a
        # talk line whose clone the export's clone list does
        # not carry, a summary redacted against a circle that
        # changed between sections. BEGIN (deferred) pins the
        # snapshot at the first read and, in WAL, blocks no
        # writer while it does.
        conn.execute("BEGIN")
        profile = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        clones = conn.execute("SELECT * FROM clones WHERE user_id = ?", (user["id"],)).fetchall()
        memories = conn.execute("SELECT * FROM memories WHERE user_id = ?", (user["id"],)).fetchall()
        capsules = conn.execute("SELECT * FROM capsules WHERE owner_id = ?", (user["id"],)).fetchall()
        talks = conn.execute("SELECT * FROM talks WHERE user_id = ?", (user["id"],)).fetchall()
        checkins = conn.execute("SELECT * FROM checkins WHERE owner_id = ?", (user["id"],)).fetchall()
        summaries = conn.execute("SELECT * FROM room_summaries WHERE owner_id = ?", (user["id"],)).fetchall()
        chat_sessions = conn.execute(
            "SELECT * FROM chat_sessions WHERE user_id = ? ORDER BY id ASC", (user["id"],)
        ).fetchall()
        chat_messages = conn.execute(
            "SELECT m.* FROM chat_messages m JOIN chat_sessions s ON s.id = m.session_id "
            "WHERE s.user_id = ? ORDER BY m.session_id ASC, m.id ASC",
            (user["id"],),
        ).fetchall()
        still_connected = _still_connected_ids(conn, user["id"])
        extra = {
            "connections": [dict(r) for r in conn.execute(
                "SELECT id, status, created_at, updated_at FROM connections "
                "WHERE requester_id = ? OR addressee_id = ?", (user["id"], user["id"]))],
            "room_lines_i_sent": [dict(r) for r in conn.execute(
                "SELECT room_id, seq, kind, text, language, created_at "
                "FROM room_events WHERE sender_id = ?", (user["id"],))],
            "consent_records": [dict(r) for r in conn.execute(
                "SELECT clone_id, kind, client_ip, created_at, phrase_check, phrase_score "
                "FROM consent_events WHERE user_id = ?", (user["id"],))],
            "maya_demo_memory": [dict(r) for r in conn.execute(
                "SELECT name, language, facts, updated_at FROM demo_memory "
                "WHERE owner_key = ?", (f"user:{user['id']}",))],
        }
        conn.commit()  # the snapshot has served; release it
    finally:
        conn.close()
    # The summaries get the same redaction the summary list
    # applies: a guest who has left the owner's circle is no
    # longer identified in the export either — their account id
    # is nulled, and so is ended_by when it was them who ended
    # the call. Capsules and check-ins get the same treatment
    # for their recipient: the plan itself (text, time) is the
    # owner's record and stays, but a recipient who has left the
    # circle is no longer identified in the exported copy. Only
    # the exported copies change; the stored rows keep the
    # owner's full record.
    exported_summaries = []
    for s in summaries:
        item = dict(s)
        if item["guest_id"] not in still_connected:
            item["guest_id"] = None
            # Marked, like the capsules and check-ins below, so
            # a redacted copy can be told apart from a summary
            # whose guest is simply still in the circle: without
            # the marker the two read identically in the export.
            item["guest_redacted"] = True
            # ended_by follows the same rule the summary list
            # applies: it is nulled only when it names someone
            # no longer in the circle. When the owner ended the
            # call it is the owner's own id and stays — the
            # redaction hides the person who left, not the
            # owner's own part in their own record.
            if item["ended_by"] is not None and item["ended_by"] != user["id"] \
                    and item["ended_by"] not in still_connected:
                item["ended_by"] = None
        exported_summaries.append(item)
    exported_capsules = []
    for c in capsules:
        item = dict(c)
        if item["recipient_id"] is not None and item["recipient_id"] not in still_connected:
            item["recipient_id"] = None
            # Marked, so a redacted copy can be told apart from
            # an entry that was always for the whole circle (a
            # genuine recipient_id of None): in the export the
            # two read identically without the marker, and they
            # mean opposite things about the owner's history.
            item["recipient_redacted"] = True
        exported_capsules.append(item)
    exported_checkins = []
    for c in checkins:
        item = dict(c)
        if item["recipient_id"] is not None and item["recipient_id"] not in still_connected:
            item["recipient_id"] = None
            item["recipient_redacted"] = True
        exported_checkins.append(item)
    payload = {
        "exported_for": {"id": profile["id"], "email": profile["email"], "display_name": profile["display_name"]},
        "no_training_attested_at": profile["no_training_attested_at"],
        "clones": [_clone_dict(c) for c in clones],
        "memories": [dict(m) for m in memories],
        "capsules": exported_capsules,
        "talks": [dict(t) for t in talks],
        "checkins": exported_checkins,
        "room_summaries": exported_summaries,
        **extra,
        "past_talks": [
            {
                **dict(session),
                "messages": [dict(m) for m in chat_messages if m["session_id"] == session["id"]],
            }
            for session in chat_sessions
        ],
    }
    return Response(
        json.dumps(payload, indent=2, ensure_ascii=False),
        media_type="application/json",
        headers={
            "Content-Disposition": 'attachment; filename="twinvisit-vault.json"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# ----- family safe-word -----
#
# One safe-word per clone, chosen by the owner, shared with family
# outside the app. It is stored only as a PBKDF2 hash — the same
# treatment as a password — and it is a shared family secret check,
# nothing more: an accepted connection who wants to talk with the
# clone first proves they know the family's word, and a correct
# word earns a short-lived conversation pass.

_PASS_TTL_MINUTES = 15
_SAFE_WORD_FAILED = "That safe-word is not right."


def _hash_pass_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _check_conversation_pass_on(conn, token: str, user_id: int, clone_id: int) -> bool:
    """check_conversation_pass's check, run on a caller-supplied
    connection: join_room uses this form so the pass is verified
    inside the write transaction that admits the guest — a
    safe-word rotation retiring the pass either lands first
    (and this check sees it gone) or waits for the join to
    commit. An expired pass is deleted on this connection; the
    caller owns the commit."""
    row = conn.execute(
        "SELECT * FROM conversation_passes WHERE token_hash = ?",
        (_hash_pass_token(token),),
    ).fetchone()
    if row is None or row["user_id"] != user_id or row["clone_id"] != clone_id:
        return False
    expires = datetime.strptime(row["expires_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    if expires <= datetime.now(timezone.utc):
        conn.execute("DELETE FROM conversation_passes WHERE token_hash = ?", (_hash_pass_token(token),))
        return False
    return True


def check_conversation_pass(token: str, user_id: int, clone_id: int) -> bool:
    """True when the token is a live conversation pass for this
    user and clone. Later rounds (live talk) gate on this."""
    conn = db.connect()
    try:
        live = _check_conversation_pass_on(conn, token, user_id, clone_id)
        conn.commit()  # persists the expired-pass cleanup, if any
        return live
    finally:
        conn.close()


class SafeWordSetBody(BaseModel):
    # New safe-words are at least 8 characters: the word is the
    # only check between a circle member and the clone, and a
    # short word is a guessable one. The minimum applies at SET
    # time only — a word stored under the old 4-character minimum
    # keeps working until its owner chooses a new one.
    safe_word: str = Field(min_length=8, max_length=80)
    current_password: str = Field(max_length=128)

    @field_validator("safe_word")
    @classmethod
    def _clean_word(cls, v):
        return _require_non_blank(_clean_text(v, strip=True))

    @field_validator("current_password")
    @classmethod
    def _clean_pw(cls, v):
        return _clean_text(v)


class SafeWordRemoveBody(BaseModel):
    current_password: str = Field(max_length=128)

    @field_validator("current_password")
    @classmethod
    def _clean_pw(cls, v):
        return _clean_text(v)


class SafeWordVerifyBody(BaseModel):
    safe_word: str = Field(max_length=80)

    @field_validator("safe_word")
    @classmethod
    def _clean_word(cls, v):
        return _clean_text(v, strip=True)


def _require_current_password(user: dict, password: str) -> None:
    """Re-entered-password check for account changes (change
    password, safe-word set/remove). Same shared failure throttle
    as the destructive-action step-up — see _check_password."""
    _check_password(user, password, status_code=401, detail="Current password is wrong")


def _end_open_rooms_for_clone(conn, clone_id: int, ended_by: int) -> None:
    """End every open room of one clone, writing each room's
    summary the way a normal end does. Used when the clone's
    safe-word changes: anyone already inside a room got there
    under the old word (or no word), so rotation must evict
    them from live rooms, not only retire their passes."""
    rows = conn.execute(
        "SELECT * FROM rooms WHERE clone_id = ? AND status = 'open'", (clone_id,)
    ).fetchall()
    for room in rows:
        _append_event(conn, room["id"], None, "system",
                      "The room ended because the family safe-word changed.")
        conn.execute(
            "UPDATE rooms SET status = 'ended', ended_at = datetime('now'), "
            "ended_by = ?, guest_speaking = 0 WHERE id = ?",
            (ended_by, room["id"]),
        )
        fresh = conn.execute("SELECT * FROM rooms WHERE id = ?", (room["id"],)).fetchone()
        _make_summary(conn, fresh, ended_by)


@app.put("/api/clones/{clone_id}/safe-word")
def set_safe_word(clone_id: int, body: SafeWordSetBody, request: Request, user: dict = Depends(auth.current_user)):
    _rate("safeword_set_user", str(user["id"]), 10, 3600)
    _own_clone(clone_id, user)
    _require_current_password(user, body.current_password)
    conn = db.connect()
    try:
        # BEGIN IMMEDIATE: the rotation is one serial step. The
        # steps below already share this connection and commit
        # together, but on the deferred opening the module
        # defaults to, the write lock arrived only with the
        # first write — the guarantee should be the
        # transaction's shape, not the accident of the hash
        # update happening to be its first statement (the same
        # opening the other multi-step writes use).
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE clones SET safe_word_hash = ? WHERE id = ?",
            (auth.hash_password(body.safe_word.strip()), clone_id),
        )
        # Changing the word retires every pass it already earned,
        # and ends every open room (see the helper): a guest
        # inside a live room is evicted at rotation, not at the
        # next join.
        conn.execute("DELETE FROM conversation_passes WHERE clone_id = ?", (clone_id,))
        _end_open_rooms_for_clone(conn, clone_id, user["id"])
        conn.commit()
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    # The owner hears that the word changed: the safe-word is
    # the family's key to this clone, and a silent change by
    # anyone holding the account would otherwise be invisible.
    # Best-effort — the change already happened either way.
    mailer.send_notice(
        user["email"],
        f"Safe-word set for {row['name']}",
        f"The family safe-word for your TwinVisit clone "
        f"{row['name']} was just set or changed. Passes earned "
        "under the old word were retired and any open rooms "
        "were ended.\n\n"
        "If this was not you, sign in and change the word "
        "again — and reset your password if you do not "
        "recognise this at all.\n",
    )
    return _clone_dict(row)


@app.post("/api/clones/{clone_id}/safe-word/remove")
def remove_safe_word(clone_id: int, body: SafeWordRemoveBody, user: dict = Depends(auth.current_user)):
    _own_clone(clone_id, user)
    _require_current_password(user, body.current_password)
    conn = db.connect()
    try:
        # BEGIN IMMEDIATE: removing the word is the same
        # rotation as setting it (see set_safe_word) — the hash
        # clear, the pass retirement and the room endings are
        # one serial step under the write lock.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE clones SET safe_word_hash = NULL WHERE id = ?", (clone_id,))
        conn.execute("DELETE FROM conversation_passes WHERE clone_id = ?", (clone_id,))
        # Removing the word is a gate change too: rooms that were
        # opened under it end, so nobody keeps a session the new
        # (absent) word never vetted.
        _end_open_rooms_for_clone(conn, clone_id, user["id"])
        conn.commit()
        row = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    # The owner hears that the word was removed, for the same
    # reason as a change: the clone's family gate just changed
    # shape, and silently. Best-effort.
    mailer.send_notice(
        user["email"],
        f"Safe-word removed for {row['name']}",
        f"The family safe-word for your TwinVisit clone "
        f"{row['name']} was just removed. Passes earned under "
        "it were retired and any open rooms were ended; your "
        "circle can now talk to this clone without the word "
        "until you set a new one.\n\n"
        "If this was not you, sign in and set a new word — "
        "and reset your password if you do not recognise "
        "this at all.\n",
    )
    return _clone_dict(row)


def _safeword_failure_count(conn, clone_id: int, user_id: int, now: float) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM safeword_failures "
        "WHERE clone_id = ? AND user_id = ? AND failed_at > ?",
        (clone_id, user_id, now - 900),
    ).fetchone()[0]


def _notify_safeword_cap(owner_email: str, clone_name: str, cap: int) -> None:
    """Tell the owner the safe-word failure cap just tripped.

    Called only on the failure that reaches the cap: the count
    is read with the reservation already in, reservations
    cannot push the count past the cap, and every later try is
    refused at the gate — so the owner is told exactly once per
    episode. Best-effort, like every notice: the refusal stands
    either way."""
    mailer.send_notice(
        owner_email,
        "Safe-word attempts on your TwinVisit clone",
        f"Someone in your circle tried the family safe-word "
        f"for your clone {clone_name} {cap} times in a "
        f"row without getting it right, so further tries "
        f"are paused for a while.\n\n"
        "If this was not expected, consider changing the "
        "safe-word in your clone's settings — changing it "
        "ends any open rooms and retires passes earned "
        "under the old word.\n",
    )


@app.post("/api/clones/{clone_id}/safe-word/verify")
def verify_safe_word(clone_id: int, body: SafeWordVerifyBody, request: Request, user: dict = Depends(auth.current_user)):
    """A circle member proves they know the family's word for this
    clone. Success returns a conversation pass (see the pass
    policy at the end of this docstring). Every failure — wrong
    word, no word set is not a failure (see below) — gets the
    same generic message.

    Failed tries are counted per (clone, member) in the database
    — 5 per 15 minutes — not in process memory: a counter that
    resets when the server restarts would hand a fresh set of
    guesses to whoever was mid-guess at every restart. When the
    fifth failure lands, the clone's owner is emailed a notice
    (once per trip of the cap; further tries are refused until
    the window passes, so the count cannot climb past it). Each
    try reserves its failure slot before the word is checked, so
    a parallel burst cannot slip extra guesses past the cap in
    the gap between counting and recording.

    The word is judged against the hash as it stands when the
    try is reserved — re-read under the write lock, not taken
    from the snapshot the guards read — and judged once more at
    the mint if the hash moved while the check itself ran: an
    owner's rotation takes effect for a try already in flight,
    not just for the next one.

    Pass policy: the pass authorises JOINING a room. It does not
    time-box the conversation itself — once a guest is in, the
    call is bounded by the room, which either side can end at any
    time. A pass that expires while its holder is already inside
    a room does not cut the call off; it only means the NEXT join
    needs a fresh proof of the word. A member holds at most ONE
    live pass per clone: minting a new pass retires that member's
    earlier passes for the clone, so passes cannot pile up — a
    leaked or forgotten token stops working the moment the member
    proves the word again."""
    _rate("safeword_verify_ip", _client_key(request), 20, 900)
    conn = db.connect()
    try:
        clone = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    if clone is None:
        raise HTTPException(status_code=404, detail="Clone not found")
    if clone["user_id"] != user["id"]:
        _require_connection(clone["user_id"], user)
        _require_active(dict(clone))
    judged_hash = clone["safe_word_hash"]
    required = bool(judged_hash)
    failures = 0
    owner = None
    if required:
        now = time.time()
        cap = ratelimit.limit_for("safeword_verify", 5)
        # The failure slot is RESERVED before the word is
        # checked, in one conditional insert that lands only
        # while the counted failures are below the cap. The
        # earlier shape — count on one connection, check the
        # word, then record the failure on another — let a
        # parallel burst all read the same pre-insert count and
        # every guess be checked before any failure landed, so
        # the cap bounded nothing under concurrency (the same
        # hole the password-confirm throttle closed the same
        # way). The reservation row IS the failure record if the
        # word is wrong; a correct word deletes it again with
        # the rest of the episode, which is what keeps a success
        # from ever counting.
        conn = db.connect()
        try:
            # BEGIN IMMEDIATE: the write lock is held from the
            # prune onward, so the prune, the conditional insert
            # and the count below are one serial step — the
            # guarantee is the transaction's shape, not the
            # accident of the prune being its first write.
            conn.execute("BEGIN IMMEDIATE")
            # The clone is re-read inside the reservation, and
            # the word is judged against THIS row's hash, not
            # the snapshot the guards read above: a rotation
            # that landed in between must not leave the request
            # proving itself against a word the owner has
            # already replaced. A clone deleted in the gap gets
            # the same 404 its snapshot guard gives — not a
            # foreign-key crash on the reservation insert below.
            fresh = conn.execute(
                "SELECT * FROM clones WHERE id = ?", (clone_id,)
            ).fetchone()
            if fresh is None:
                raise HTTPException(status_code=404, detail="Clone not found")
            if fresh["user_id"] != user["id"]:
                _require_active(dict(fresh))
            if fresh["safe_word_hash"]:
                judged_hash = fresh["safe_word_hash"]
                clone = fresh
                conn.execute(
                    "DELETE FROM safeword_failures WHERE clone_id = ? AND user_id = ? "
                    "AND failed_at <= ?",
                    (clone_id, user["id"], now - 900),
                )
                cur = conn.execute(
                    "INSERT INTO safeword_failures (clone_id, user_id, failed_at) "
                    "SELECT ?, ?, ? WHERE (SELECT COUNT(*) FROM safeword_failures "
                    "WHERE clone_id = ? AND user_id = ? AND failed_at > ?) < ?",
                    (clone_id, user["id"], now, clone_id, user["id"], now - 900, cap),
                )
                if cur.rowcount == 0:
                    conn.commit()
                    raise HTTPException(
                        status_code=429,
                        detail="Too many safe-word attempts. Please wait and try again.",
                    )
                failures = _safeword_failure_count(conn, clone_id, user["id"], now)
                owner = conn.execute(
                    "SELECT email FROM users WHERE id = ?", (clone["user_id"],)
                ).fetchone()
            else:
                # The word was REMOVED in the gap: there is no
                # word to judge and nothing to reserve against.
                # No reservation is made, and the request
                # continues as the no-word case below — the same
                # answer a fresh request gets now that no word
                # is set.
                required = False
            conn.commit()
        except BaseException:
            # Explicit rollback: HTTPExceptions raised under
            # BEGIN IMMEDIATE must not rely on close-time rollback
            # to release the write lock.
            conn.rollback()
            raise
        finally:
            conn.close()
        if required and not auth.verify_password(body.safe_word.strip(), judged_hash):
            if failures == cap and owner is not None:
                _notify_safeword_cap(owner["email"], clone["name"], cap)
            raise HTTPException(status_code=403, detail=_SAFE_WORD_FAILED)
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(minutes=_PASS_TTL_MINUTES)
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if required:
            # The mint re-reads the clone under the write lock
            # before the episode is cleared and the pass written:
            # the word check above runs outside any transaction,
            # and a rotation that landed while it ran must not
            # let the pass mint under the word it replaced. If
            # the hash moved, the presented word is judged once
            # more, against the current hash, here — a word that
            # fails that judgement takes the ordinary failure
            # exit, its reservation standing as the failure
            # record; a word that passes it was proved against
            # the word now in force, and mints.
            fresh = conn.execute(
                "SELECT * FROM clones WHERE id = ?", (clone_id,)
            ).fetchone()
            if fresh is None:
                raise HTTPException(status_code=404, detail="Clone not found")
            if fresh["user_id"] != user["id"]:
                _require_active(dict(fresh))
            if fresh["safe_word_hash"] != judged_hash and (
                not fresh["safe_word_hash"]
                or not auth.verify_password(body.safe_word.strip(), fresh["safe_word_hash"])
            ):
                if failures == cap and owner is not None:
                    _notify_safeword_cap(owner["email"], fresh["name"], cap)
                raise HTTPException(status_code=403, detail=_SAFE_WORD_FAILED)
            # A correct word ends the guessing episode: the
            # member's failure count for this clone starts over
            # — the reservation this try made goes with the
            # rest. The clear and the mint are one write, so a
            # pass never stands alongside the failures it was
            # supposed to erase.
            conn.execute(
                "DELETE FROM safeword_failures WHERE clone_id = ? AND user_id = ?",
                (clone_id, user["id"]),
            )
        # One live pass per member per clone: the new pass
        # replaces any earlier ones this member holds for this
        # clone, in the same write as the mint.
        conn.execute(
            "DELETE FROM conversation_passes WHERE clone_id = ? AND user_id = ?",
            (clone_id, user["id"]),
        )
        conn.execute(
            "INSERT INTO conversation_passes (token_hash, user_id, clone_id, expires_at) VALUES (?, ?, ?, ?)",
            (_hash_pass_token(token), user["id"], clone_id, expires.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"pass_token": token, "required": required, "expires_in_minutes": _PASS_TTL_MINUTES}


# ---------- code-switching segments ----------

class SegmentsBody(BaseModel):
    text: str = Field(min_length=1, max_length=1000)

    @field_validator("text")
    @classmethod
    def _clean(cls, v):
        return _require_non_blank(_clean_text(v, strip=True, multiline=True))


@app.post("/api/talk/segments")
def talk_segments(body: SegmentsBody, request: Request, user: dict = Depends(auth.current_user)):
    """Split a line into per-language segments for code-switching:
    each segment is spoken with its own language set. The split is
    done in-house (app/segments.py) — the text goes nowhere else."""
    _rate("segments_user", str(user["id"]), 120, 3600)
    return {"segments": segments.split_segments(body.text.strip())}


# ---------- live talk rooms ----------
#
# A room is a call between a clone's owner and ONE person from
# their circle. The transport is stated plainly, here and in the
# app: the room channel carries TEXT events — lines, reactions,
# moods, captions — between the two signed-in browsers by polling,
# and each side's device speaks the clone's lines out loud with
# its own device speech. Camera pictures stay on each person's own
# device (the owner's mirror view and the guest's own preview are
# never uploaded), and nothing here is a streamed video call.

ROOM_MESSAGE_KINDS = ("message", "whisper", "reaction", "mood", "showtell")
ROOM_REACTIONS = ("😂", "❤️", "👏")
ROOM_MOODS = ("calm", "happy", "tired", "sad")
MOOD_ACKS = {
    "calm": "I'm here. We'll take this slowly.",
    "happy": "That makes me glad. Tell me more.",
    "tired": "You sound tired. Rest if you need to — I'm not going anywhere.",
    "sad": "I'm right here with you. Take your time.",
}
SHOWTELL_CLONE_LINE = (
    "I can see you're showing me something. I can't actually make out "
    "what's in the picture — tell me about it."
)
_PRESENCE_WINDOW_SECONDS = 25


def _parse_stamp(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _room_row(room_id: int):
    conn = db.connect()
    try:
        return conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    finally:
        conn.close()


def _room_participant_on(conn, room_id: int, user: dict, check_circle: bool = True):
    """_room_participant's check, run on a caller-supplied
    connection: same room row, same refusals. The read endpoints
    use this form so the membership check and the data they
    return are read inside ONE transaction — a guest removed
    between the check and the read cannot be handed one last
    room response off a stale check (the write endpoints close
    the same gap their way, with _room_for_write)."""
    row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    if row is None or user["id"] not in (row["owner_id"], row["guest_id"]):
        raise HTTPException(status_code=404, detail="Room not found")
    if check_circle and user["id"] == row["guest_id"]:
        link = _connection_between(conn, row["owner_id"], row["guest_id"])
        if link is None or link["status"] != "accepted":
            raise HTTPException(status_code=404, detail="Room not found")
    return row


def _room_participant(room_id: int, user: dict, check_circle: bool = True):
    """The room, when the caller is its owner or its guest. Anyone
    else gets the same 404 as a missing room — other people's calls
    are not discoverable.

    With check_circle on (the default, used by every room endpoint
    except join, which words its own refusal), a guest who has been
    removed from the owner's circle gets that same 404: removal is
    immediate, and it ends access to rooms that are already open,
    not just the power to create or join new ones."""
    conn = db.connect()
    try:
        return _room_participant_on(conn, room_id, user, check_circle)
    finally:
        conn.close()


def _room_for_write(conn, room_id: int, user: dict, *, guest_circle: bool = False):
    """Re-read a room on the connection that is about to WRITE to
    it, re-checking the two facts a mutation depends on: the room
    has not ended, and (for a guest, with guest_circle) the pair
    is still connected.

    The room endpoints first check these on the row
    _room_participant read, then open a fresh connection to
    write — and in between, the other side can end the room or
    remove the connection. Checking again here, on the write
    connection, closes that gap: what the write acts on is what
    the write just saw. Refusals mirror _room_participant's
    shapes (404 for a guest outside the circle, 409 for an
    ended room).

    The re-check opens with BEGIN IMMEDIATE, so the write lock
    is held from the re-read through the caller's mutation and
    commit: on the deferred opening the module defaults to, the
    SELECTs below held no lock, and an ending or a removal
    landing between the re-check and the UPDATE still slipped
    a mutation into a room that had just ended (or a guest who
    had just been removed). Under the write lock the ending
    either lands first (and the re-check sees it) or waits for
    the mutation to commit. Every caller writes and commits on
    this same connection, so the transaction this opens is the
    one their mutation lands in."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if row is None or user["id"] not in (row["owner_id"], row["guest_id"]):
            raise HTTPException(status_code=404, detail="Room not found")
        if guest_circle and user["id"] == row["guest_id"]:
            link = _connection_between(conn, row["owner_id"], row["guest_id"])
            if link is None or link["status"] != "accepted":
                raise HTTPException(status_code=404, detail="Room not found")
        if row["status"] != "open":
            raise HTTPException(status_code=409, detail="This room has ended")
    except BaseException:
        # A refusal here must not leave the caller holding an
        # open write transaction (and its lock) until close:
        # roll back before the refusal propagates. On success
        # the transaction stays open on purpose — it is the
        # caller's mutation transaction, and they commit it.
        conn.rollback()
        raise
    return row


def _room_view(row, user: dict, conn=None) -> dict:
    own = conn is None
    if own:
        conn = db.connect()
    try:
        owner = conn.execute("SELECT * FROM users WHERE id = ?", (row["owner_id"],)).fetchone()
        guest = conn.execute("SELECT * FROM users WHERE id = ?", (row["guest_id"],)).fetchone()
        clone = conn.execute("SELECT * FROM clones WHERE id = ?", (row["clone_id"],)).fetchone()
    finally:
        if own:
            conn.close()
    now = datetime.now(timezone.utc)

    def _present(stamp) -> bool:
        seen = _parse_stamp(stamp)
        return seen is not None and (now - seen).total_seconds() <= _PRESENCE_WINDOW_SECONDS

    you_are_owner = row["owner_id"] == user["id"]
    return {
        "id": row["id"],
        "owner": _public_user(owner) if owner else None,
        "guest": _public_user(guest) if guest else None,
        "clone_id": row["clone_id"],
        "clone_name": clone["name"] if clone else "",
        "status": row["status"],
        "mode": row["mode"],
        "copilot_enabled": bool(row["copilot_enabled"]),
        "mood": row["mood"],
        "guest_speaking": bool(row["guest_speaking"]),
        "guest_joined": row["guest_joined_at"] is not None,
        "you_are": "owner" if you_are_owner else "guest",
        "other_present": _present(row["guest_seen_at"] if you_are_owner else row["owner_seen_at"]),
        "created_at": row["created_at"],
        "ended_at": row["ended_at"],
        "ended_by": row["ended_by"],
        "transport": (
            "This room carries text events between your two browsers by polling; "
            "each device speaks the clone's lines with its own device speech. "
            "Camera pictures stay on each device and are never uploaded."
        ),
    }


def _append_event(conn, room_id: int, sender_id, kind: str, text: str = "",
                  language: str | None = None, payload: dict | None = None) -> dict:
    payload_json = json.dumps(payload, ensure_ascii=False) if payload is not None else None
    # The sequence number is allocated as MAX(seq)+1 under the
    # schema's UNIQUE(room_id, seq) constraint. Two posts racing on
    # separate connections can compute the same seq; the constraint
    # stops any duplicate from landing, but the losing post used to
    # fail outright. Retry the insert a bounded number of times
    # (twenty-five), recomputing seq on every attempt: a lost race
    # becomes a slightly later sequence number instead of a lost
    # message. A small jittered pause between attempts keeps a
    # burst of racing posters from re-colliding in lockstep; it
    # stays in single-digit milliseconds because some callers
    # hold the write lock while appending. Only the sequence
    # race retries — any other integrity failure (a room deleted
    # under the insert, say) would fail identically twenty-five
    # times, so it surfaces at once.
    # Inside a caller transaction (BEGIN IMMEDIATE) the write lock
    # already serialises seq allocation, so a UNIQUE clash cannot
    # be a race — retrying would only sleep while holding the
    # lock and stall every other writer. One attempt there;
    # the bounded jittered retry is for lock-free callers.
    attempts = 1 if conn.in_transaction else 25
    last_error = None
    for attempt in range(attempts):
        try:
            cur = conn.execute(
                "INSERT INTO room_events (room_id, seq, sender_id, kind, text, language, payload) "
                "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM room_events WHERE room_id = ?), "
                "?, ?, ?, ?, ?)",
                (room_id, room_id, sender_id, kind, text, language, payload_json),
            )
            row = conn.execute("SELECT * FROM room_events WHERE id = ?", (cur.lastrowid,)).fetchone()
            return _event_dict(row)
        except sqlite3.IntegrityError as exc:
            if "UNIQUE" not in str(exc) or "room_events" not in str(exc):
                raise
            last_error = exc
            if attempt < attempts - 1:
                time.sleep(random.uniform(0, min(0.01, 0.001 * (attempt + 1))))
    raise last_error


def _event_dict(row) -> dict:
    item = dict(row)
    raw = item.get("payload")
    if raw:
        try:
            item["payload"] = json.loads(raw)
        except ValueError:
            item["payload"] = None
    return item


def _confirm_row(clone_id: int, guest_id: int):
    conn = db.connect()
    try:
        return conn.execute(
            "SELECT * FROM room_confirms WHERE clone_id = ? AND guest_id = ?",
            (clone_id, guest_id),
        ).fetchone()
    finally:
        conn.close()


def _confirm_state(clone_id: int, guest_id: int) -> dict:
    row = _confirm_row(clone_id, guest_id)
    owner_ok = bool(row and row["owner_confirmed_at"])
    guest_ok = bool(row and row["guest_confirmed_at"])
    return {
        "clone_id": clone_id,
        "guest_id": guest_id,
        "owner_confirmed": owner_ok,
        "guest_confirmed": guest_ok,
        "ready": owner_ok and guest_ok,
    }


def _require_confirmed_on(conn, clone_id: int, guest_id: int) -> None:
    """_require_confirmed's check, run on a caller-supplied
    connection: the write endpoints use this form so the
    confirmation state they act on is read inside the same
    transaction as the write it gates."""
    row = conn.execute(
        "SELECT owner_confirmed_at, guest_confirmed_at FROM room_confirms "
        "WHERE clone_id = ? AND guest_id = ?",
        (clone_id, guest_id),
    ).fetchone()
    missing = []
    if row is None or not row["owner_confirmed_at"]:
        missing.append("the owner has not confirmed this is their clone")
    if row is None or not row["guest_confirmed_at"]:
        missing.append("the guest has not confirmed they understand they are talking with an AI twin")
    if missing:
        raise HTTPException(
            status_code=409,
            detail="Lobby confirmations are not complete: " + "; ".join(missing),
        )


def _require_confirmed(clone_id: int, guest_id: int) -> None:
    """The dual-party lobby check: before the FIRST room between a
    guest and a clone, the owner confirms the clone is theirs and
    the guest confirms they understand it is an AI twin. Recorded
    once per pair, enforced here on every room create and join."""
    state = _confirm_state(clone_id, guest_id)
    if not state["ready"]:
        missing = []
        if not state["owner_confirmed"]:
            missing.append("the owner has not confirmed this is their clone")
        if not state["guest_confirmed"]:
            missing.append("the guest has not confirmed they understand they are talking with an AI twin")
        raise HTTPException(
            status_code=409,
            detail="Lobby confirmations are not complete: " + "; ".join(missing),
        )


class LobbyConfirmBody(BaseModel):
    other_id: int


@app.post("/api/clones/{clone_id}/lobby-confirm")
def lobby_confirm(clone_id: int, body: LobbyConfirmBody, user: dict = Depends(auth.current_user)):
    """Record the caller's half of the dual-party lobby check for
    one (clone, guest) pair. The owner's half says "this is my
    clone"; the guest's half says "I understand I am talking with
    an AI twin". Each half is recorded once, with its timestamp,
    and the first timestamp stands."""
    conn = db.connect()
    try:
        # One connection, BEGIN IMMEDIATE: the clone read, the
        # circle re-check and the confirmation write are a
        # single serial step. The old shape checked the circle
        # on connections that then closed and wrote on another,
        # so a removal landing between check and write still
        # recorded a confirmation earned outside the circle —
        # and _drop_lobby_confirms, serialising on the same
        # write lock, could run before the insert it was meant
        # to clear. Under the lock the removal either lands
        # first (the re-check refuses) or after (its teardown
        # deletes this row).
        conn.execute("BEGIN IMMEDIATE")
        clone = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
        if clone is None:
            raise HTTPException(status_code=404, detail="Clone not found")
        if clone["user_id"] == user["id"]:
            guest_id = body.other_id
            if guest_id == user["id"]:
                raise HTTPException(status_code=422, detail="The guest must be another person")
            link = _connection_between(conn, user["id"], guest_id)
            if link is None or link["status"] != "accepted":
                raise HTTPException(status_code=403, detail="Lobby confirmations are only for people in your circle")
            column = "owner_confirmed_at"
        else:
            if body.other_id != clone["user_id"]:
                raise HTTPException(status_code=422, detail="For a guest, the other person must be the clone's owner")
            link = _connection_between(conn, clone["user_id"], user["id"])
            if link is None or link["status"] != "accepted":
                raise HTTPException(status_code=403, detail="Lobby confirmations are only for people in the owner's circle")
            # The guest's half is an acknowledgement about meeting the
            # clone; a draft clone has not completed its consent
            # recording, so there is nothing to acknowledge yet — the
            # same active gate the owner's surfaces apply.
            _require_active(dict(clone))
            guest_id = user["id"]
            column = "guest_confirmed_at"
        conn.execute(
            "INSERT INTO room_confirms (clone_id, guest_id) VALUES (?, ?) "
            "ON CONFLICT(clone_id, guest_id) DO NOTHING",
            (clone_id, guest_id),
        )
        conn.execute(
            f"UPDATE room_confirms SET {column} = datetime('now') "
            f"WHERE clone_id = ? AND guest_id = ? AND {column} IS NULL",
            (clone_id, guest_id),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return _confirm_state(clone_id, guest_id)


@app.get("/api/clones/{clone_id}/lobby-confirm")
def lobby_confirm_status(clone_id: int, other_id: int, user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        clone = conn.execute("SELECT * FROM clones WHERE id = ?", (clone_id,)).fetchone()
    finally:
        conn.close()
    if clone is None:
        raise HTTPException(status_code=404, detail="Clone not found")
    if clone["user_id"] == user["id"]:
        # The owner's half is only for people actually in their
        # circle — the same check the POST applies. Without it this
        # read leaked confirmation state for arbitrary user ids.
        if not are_connected(user["id"], other_id):
            raise HTTPException(status_code=403, detail="That lobby is not yours to see")
        guest_id = other_id
    elif other_id == clone["user_id"] and are_connected(clone["user_id"], user["id"]):
        guest_id = user["id"]
    else:
        raise HTTPException(status_code=403, detail="That lobby is not yours to see")
    return _confirm_state(clone_id, guest_id)


class RoomCreateBody(BaseModel):
    clone_id: int
    guest_id: int


@app.post("/api/rooms", status_code=201)
def create_room(body: RoomCreateBody, request: Request, user: dict = Depends(auth.current_user)):
    """Open a room: the caller owns the clone, the guest is in
    their circle, the clone is active, and both lobby
    confirmations for this pair are on record."""
    _rate("room_create_user", str(user["id"]), 20, 3600)
    clone = _own_clone(body.clone_id, user)
    _require_active(clone)
    if body.guest_id == user["id"]:
        raise HTTPException(status_code=422, detail="A room needs a guest who is not you")
    conn = db.connect()
    try:
        guest = conn.execute("SELECT id FROM users WHERE id = ?", (body.guest_id,)).fetchone()
    finally:
        conn.close()
    if guest is None or not are_connected(user["id"], body.guest_id):
        # One answer for "no such account" and "not in your
        # circle": telling them apart would let anyone probe
        # which account ids exist.
        raise HTTPException(status_code=422, detail="That person cannot be added")
    _require_confirmed(body.clone_id, body.guest_id)
    conn = db.connect()
    try:
        # The gates are re-verified HERE, on the connection that
        # writes the room: the checks above ran on connections
        # that have since closed, and a connection removed — or a
        # lobby confirmation withdrawn — in between must not slip
        # a room through on a stale read. The refusals are the
        # same ones the pre-checks give. BEGIN IMMEDIATE makes
        # the re-verification and the insert one serial step:
        # on the deferred opening the module defaults to, the
        # re-verification reads held no lock, and a removal
        # landing between them and the insert still slipped a
        # room through on a read that had stopped being true.
        # Under the write lock the removal either lands first
        # (and the re-verification sees it) or waits for the
        # room to exist.
        conn.execute("BEGIN IMMEDIATE")
        # The clone is re-read HERE too, under the write lock:
        # the pre-check read it on a connection that has since
        # closed, and a clone deleted in between would reach
        # the room insert and surface as a foreign-key conflict,
        # while one switched off in between would not surface
        # at all — the room would open for a clone that is no
        # longer active. The answers are the pre-check's own:
        # 404 for a clone that is gone, the active gate's 409
        # for one that was switched off.
        _require_active(_own_clone_on(conn, body.clone_id, user))
        link = _connection_between(conn, user["id"], body.guest_id)
        if link is None or link["status"] != "accepted":
            raise HTTPException(status_code=422, detail="That person cannot be added")
        _require_confirmed_on(conn, body.clone_id, body.guest_id)
        cur = conn.execute(
            "INSERT INTO rooms (owner_id, guest_id, clone_id, owner_seen_at) "
            "VALUES (?, ?, ?, datetime('now'))",
            (user["id"], body.guest_id, body.clone_id),
        )
        room_id = cur.lastrowid
        _append_event(conn, room_id, None, "system",
                      "Room opened. The clone is on — the badge on its panel always shows it is an AI twin.")
        conn.commit()
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    except BaseException:
        # A refusal (or failure) after BEGIN IMMEDIATE rolls the
        # transaction back explicitly before the connection
        # closes, releasing the write lock at once instead of
        # leaving it to close-time cleanup.
        conn.rollback()
        raise
    finally:
        conn.close()
    return _room_view(row, user)


@app.get("/api/rooms")
def list_rooms(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict = Depends(auth.current_user),
):
    # The circle check runs INSIDE the query: a removed guest's
    # rooms are filtered out before the LIMIT applies, so they
    # can neither appear nor push the owner's visible rooms out
    # of the page — and the list costs one query, not one
    # connection check per room. The page and every view built
    # from it are read on ONE connection inside one transaction,
    # the same shape the single-room reads use: the names and
    # states the views are built from come from the same snapshot
    # as the rooms themselves (a deletion landing mid-list cannot
    # mix an old room row with a half-updated cast), and the page
    # costs one connection, not one per room on top of the list's
    # own.
    conn = db.connect()
    try:
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT * FROM rooms r WHERE (r.owner_id = ? OR (r.guest_id = ? AND EXISTS("
            "  SELECT 1 FROM connections cn WHERE cn.status = 'accepted' AND "
            "  ((cn.requester_id = r.owner_id AND cn.addressee_id = r.guest_id) OR "
            "   (cn.requester_id = r.guest_id AND cn.addressee_id = r.owner_id))))) "
            "ORDER BY (r.status = 'open') DESC, r.id DESC LIMIT ? OFFSET ?",
            (user["id"], user["id"], limit, offset),
        ).fetchall()
        views = [_room_view(r, user, conn) for r in rows]
        conn.commit()  # the snapshot has served; release it
        return {"rooms": views}
    finally:
        conn.close()


@app.get("/api/rooms/{room_id}")
def get_room(room_id: int, user: dict = Depends(auth.current_user)):
    # One connection, one explicit transaction: the membership
    # check and everything the view is built from are read from
    # the same snapshot, so a removal that lands mid-request
    # cannot slip one last room view past the check.
    conn = db.connect()
    try:
        conn.execute("BEGIN")
        row = _room_participant_on(conn, room_id, user)
        view = _room_view(row, user, conn)
        conn.commit()  # the snapshot has served; release it
        return view
    finally:
        conn.close()


class RoomJoinBody(BaseModel):
    pass_token: str | None = Field(default=None, max_length=200)

    @field_validator("pass_token")
    @classmethod
    def _clean_pass(cls, v):
        return _clean_text(v, strip=True) if v is not None else v


@app.post("/api/rooms/{room_id}/join")
def join_room(room_id: int, body: RoomJoinBody, request: Request, user: dict = Depends(auth.current_user)):
    """The guest enters. Every gate is re-checked at the door:
    circle membership, both lobby confirmations, and — when the
    clone carries a family safe-word — a live conversation pass
    the guest earned by proving the word."""
    _rate("room_join_user", str(user["id"]), 30, 3600)
    # check_circle=False: joining words its own refusal below (the
    # explicit "no longer in this person's circle" 403), instead of
    # the silent 404 every other room endpoint gives a removed guest.
    row = _room_participant(room_id, user, check_circle=False)
    if row["owner_id"] == user["id"]:
        return _room_view(row, user)  # the owner is in from creation
    if row["status"] != "open":
        raise HTTPException(status_code=409, detail="This room has ended")
    conn = db.connect()
    try:
        # Every door gate is verified HERE, inside the write
        # transaction that admits the guest — circle membership,
        # both lobby confirmations, and the safe-word pass. The
        # safe-word check used to run on its own connections
        # before this one opened, so a rotation landing between
        # the check and the join UPDATE retired the pass (and
        # ended open rooms) yet the guest still walked in on the
        # stale verification. BEGIN IMMEDIATE holds the write
        # lock from the first re-read through the join commit:
        # a rotation or removal either lands first (and the
        # gates below see it) or waits for the join. The circle
        # refusal keeps join's own wording (see
        # _room_participant's note on check_circle).
        conn.execute("BEGIN IMMEDIATE")
        fresh = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if fresh is None or user["id"] != fresh["guest_id"]:
            raise HTTPException(status_code=404, detail="Room not found")
        if fresh["status"] != "open":
            raise HTTPException(status_code=409, detail="This room has ended")
        link = _connection_between(conn, fresh["owner_id"], user["id"])
        if link is None or link["status"] != "accepted":
            raise HTTPException(status_code=403, detail="You are no longer in this person's circle")
        _require_confirmed_on(conn, fresh["clone_id"], user["id"])
        clone = conn.execute("SELECT * FROM clones WHERE id = ?", (fresh["clone_id"],)).fetchone()
        if clone is not None and clone["safe_word_hash"]:
            if not body.pass_token or not _check_conversation_pass_on(
                conn, body.pass_token, user["id"], fresh["clone_id"]
            ):
                raise HTTPException(status_code=403, detail="Safe-word required")
        if fresh["guest_joined_at"] is None:
            conn.execute(
                "UPDATE rooms SET guest_joined_at = datetime('now'), guest_seen_at = datetime('now') WHERE id = ?",
                (room_id,),
            )
            _append_event(conn, room_id, user["id"], "join", "Your guest joined the room.")
        else:
            conn.execute("UPDATE rooms SET guest_seen_at = datetime('now') WHERE id = ?", (room_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    except BaseException:
        # A refusal (or failure) after BEGIN IMMEDIATE rolls the
        # transaction back explicitly before the connection
        # closes, releasing the write lock at once instead of
        # leaving it to close-time cleanup.
        conn.rollback()
        raise
    finally:
        conn.close()
    return _room_view(row, user)


@app.post("/api/rooms/{room_id}/heartbeat")
def room_heartbeat(room_id: int, user: dict = Depends(auth.current_user)):
    """Presence: each side stamps its last-seen time; the other
    side reads it from the room view. Polling carries this — there
    is no socket and the copy says so."""
    row = _room_participant(room_id, user)
    if row["status"] != "open":
        raise HTTPException(status_code=409, detail="This room has ended")
    if row["guest_id"] == user["id"] and row["guest_joined_at"] is None:
        # Presence from a guest who never joined is not presence:
        # the same join-first door the event reads apply.
        raise HTTPException(status_code=409, detail="Join the room first")
    column = "owner_seen_at" if row["owner_id"] == user["id"] else "guest_seen_at"
    conn = db.connect()
    try:
        # Re-check on the write connection (see _room_for_write).
        fresh = _room_for_write(conn, room_id, user, guest_circle=True)
        if fresh["guest_id"] == user["id"] and fresh["guest_joined_at"] is None:
            raise HTTPException(status_code=409, detail="Join the room first")
        conn.execute(f"UPDATE rooms SET {column} = datetime('now') WHERE id = ?", (room_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    finally:
        conn.close()
    return _room_view(row, user)


class SpeakingBody(BaseModel):
    speaking: bool


@app.post("/api/rooms/{room_id}/speaking")
def room_speaking(room_id: int, body: SpeakingBody, user: dict = Depends(auth.current_user)):
    """The guest holds (or releases) their talk button. The flag
    rides the room view so the clone panel on the other side can
    show its listening behaviour while the guest speaks."""
    row = _room_participant(room_id, user)
    if row["guest_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Only the guest holds the talk button")
    if row["status"] != "open":
        raise HTTPException(status_code=409, detail="This room has ended")
    if row["guest_joined_at"] is None:
        raise HTTPException(status_code=409, detail="Join the room first")
    conn = db.connect()
    try:
        # Re-check on the write connection (see _room_for_write).
        _room_for_write(conn, room_id, user, guest_circle=True)
        conn.execute(
            "UPDATE rooms SET guest_speaking = ? WHERE id = ?",
            (1 if body.speaking else 0, room_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    finally:
        conn.close()
    return _room_view(row, user)


class RoomEventBody(BaseModel):
    kind: str = Field(max_length=20)
    text: str = Field(default="", max_length=1000)
    language: str | None = Field(default=None, max_length=20)
    payload: dict | None = Field(default=None)

    @field_validator("text")
    @classmethod
    def _clean(cls, v):
        return _clean_text(v, strip=True, multiline=True)

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        if v is None:
            return v
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v


def _clone_reply_for(room, question: str):
    """Co-pilot's answer: the best-matching saved Q&A memory of
    this clone, or the honest fallback line. Same in-house matcher
    as Ask My Clone; nothing leaves the server."""
    conn = db.connect()
    try:
        entries = conn.execute(
            "SELECT * FROM memories WHERE clone_id = ? AND kind = 'qa' ORDER BY id ASC",
            (room["clone_id"],),
        ).fetchall()
    finally:
        conn.close()
    match = _match_qa(entries, question)
    if match is None:
        return _ASK_FALLBACK, languages.DEFAULT_LANGUAGE
    return match["answer"], (match["language"] or languages.DEFAULT_LANGUAGE)


def _mood_ack_for(room, mood: str):
    """The clone's spoken acknowledgement when the guest taps a
    mood: one of the owner's saved phrases when the clone has any,
    otherwise a plain built-in line for that mood.

    The saved phrases are memory content, so they are used only
    while the owner shares this clone's memory with their circle
    — the same switch that gates shared memories and co-pilot
    answers. With sharing off, the acknowledgement falls back to
    the built-in line: a guest must never hear the owner's saved
    words through a side door the switch was meant to close."""
    conn = db.connect()
    try:
        clone_row = conn.execute(
            "SELECT share_memory FROM clones WHERE id = ?", (room["clone_id"],)
        ).fetchone()
        phrases_rows = []
        if clone_row is not None and clone_row["share_memory"]:
            phrases_rows = conn.execute(
                "SELECT * FROM memories WHERE clone_id = ? AND kind = 'phrase' ORDER BY id ASC",
                (room["clone_id"],),
            ).fetchall()
    finally:
        conn.close()
    if phrases_rows:
        first = phrases_rows[0]
        text = first["body"] or first["title"]
        if text:
            return text, (first["language"] or languages.DEFAULT_LANGUAGE)
    return MOOD_ACKS[mood], languages.DEFAULT_LANGUAGE


@app.post("/api/rooms/{room_id}/events", status_code=201)
def post_room_event(room_id: int, body: RoomEventBody, request: Request, user: dict = Depends(auth.current_user)):
    """Post one event to the room channel. Client kinds: message
    (either side talking), whisper (owner only — a line the clone
    speaks at once), reaction (one of the three reaction buttons),
    mood (guest's tapped mood; the clone acknowledges out loud),
    showtell (a caption for something being shown on a device in
    the room; the clone answers honestly that it cannot make out
    the picture). The server adds its own kinds: clone (co-pilot
    and acknowledgement lines), mode, copilot, join, system."""
    _rate("room_event_user", str(user["id"]), 600, 3600)
    row = _room_participant(room_id, user)
    if row["status"] != "open":
        raise HTTPException(status_code=409, detail="This room has ended")
    if body.kind not in ROOM_MESSAGE_KINDS:
        raise HTTPException(status_code=422, detail="Unknown room event kind")
    is_owner = row["owner_id"] == user["id"]
    if not is_owner and row["guest_joined_at"] is None:
        raise HTTPException(status_code=409, detail="Join the room first")
    if body.kind == "whisper" and not is_owner:
        raise HTTPException(status_code=403, detail="Whisper Mode is the owner's")
    if body.kind in ("message", "whisper", "showtell") and not body.text:
        raise HTTPException(status_code=422, detail="That event needs some text")
    payload = body.payload or {}
    if body.kind == "reaction":
        if payload.get("emoji") not in ROOM_REACTIONS:
            raise HTTPException(status_code=422, detail="Unknown reaction")
        payload = {"emoji": payload["emoji"]}
    elif body.kind == "mood":
        if payload.get("mood") not in ROOM_MOODS:
            raise HTTPException(status_code=422, detail="Unknown mood")
        payload = {"mood": payload["mood"]}
    else:
        payload = None
    conn = db.connect()
    try:
        # Re-check on the write connection (see _room_for_write):
        # the room may have ended, or the guest been removed from
        # the circle, since the checks above ran. The decisions
        # below read the fresh row, not the earlier one.
        fresh = _room_for_write(conn, room_id, user, guest_circle=True)
        event = _append_event(conn, room_id, user["id"], body.kind, body.text,
                              body.language, payload)
        extra = []
        if body.kind == "mood":
            conn.execute("UPDATE rooms SET mood = ? WHERE id = ?", (payload["mood"], room_id))
            # The clone acknowledges a mood only while the clone is
            # the one talking. In Take Over ("live") mode the real
            # person has the floor: the mood is recorded, but no
            # clone line is appended — the clone must not speak
            # while the guest is talking with the person.
            if fresh["mode"] == "clone":
                ack_text, ack_lang = _mood_ack_for(fresh, payload["mood"])
                extra.append(_append_event(conn, room_id, None, "clone", ack_text, ack_lang,
                                           {"reason": "mood", "mood": payload["mood"]}))
        elif body.kind == "showtell":
            # Same rule as moods: in Take Over mode the caption is
            # recorded and the person answers it themselves; the
            # clone's honest "I can't make it out" line is spoken
            # only while the clone is on.
            if fresh["mode"] == "clone":
                extra.append(_append_event(conn, room_id, None, "clone", SHOWTELL_CLONE_LINE,
                                           languages.DEFAULT_LANGUAGE, {"reason": "showtell"}))
        elif body.kind == "message" and not is_owner and fresh["copilot_enabled"] and fresh["mode"] == "clone":
            # Co-pilot speaks only while the clone is the one
            # talking: in Take Over ("live") mode the real person
            # has the floor and the clone stays silent. And it
            # answers from saved Q&A only while the owner shares
            # this clone's memory with their circle — with sharing
            # off, the guest hears the honest fallback line, never
            # Q&A content the owner chose not to share.
            clone_row = conn.execute(
                "SELECT share_memory FROM clones WHERE id = ?", (fresh["clone_id"],)
            ).fetchone()
            if clone_row is not None and clone_row["share_memory"]:
                answer, answer_lang = _clone_reply_for(fresh, body.text)
            else:
                answer, answer_lang = _ASK_FALLBACK, languages.DEFAULT_LANGUAGE
            extra.append(_append_event(conn, room_id, None, "clone", answer, answer_lang,
                                       {"reason": "copilot"}))
        conn.commit()
    finally:
        conn.close()
    return {"event": event, "clone_events": extra}


def _guest_event_view(event: dict) -> dict:
    """What one room event looks like from the guest's side.

    A whisper reaches the guest ONLY as a line the clone speaks:
    kind "clone", no owner sender, the text and language exactly
    as whispered, and a payload marking the line as spoken. The
    guest never receives the whisper as a whisper — Whisper Mode's
    whole point is that the guest hears the clone say the line
    while the owner's hand stays invisible. The owner keeps seeing
    their own whispers as whispers in their own view."""
    if event.get("kind") != "whisper":
        return event
    out = dict(event)
    out["kind"] = "clone"
    out["sender_id"] = None
    payload = out.get("payload") or {}
    out["payload"] = {**payload, "spoken": True}
    return out


@app.get("/api/rooms/{room_id}/events")
def list_room_events(room_id: int, after: int = 0, user: dict = Depends(auth.current_user)):
    """The polling read: every event after ``after`` (a sequence
    number), in order, plus the current room view so one poll
    carries transcript and state together. A guest reads only
    after joining — the same door the posting path checks — and
    sees whispers the way a guest is meant to experience them:
    as lines the clone speaks (see _guest_event_view)."""
    # One connection, one explicit transaction, like get_room:
    # the membership check, the events and the room view are all
    # read from the same snapshot.
    conn = db.connect()
    try:
        conn.execute("BEGIN")
        row = _room_participant_on(conn, room_id, user)
        is_guest = user["id"] == row["guest_id"]
        if is_guest and row["guest_joined_at"] is None:
            raise HTTPException(status_code=409, detail="Join the room first")
        rows = conn.execute(
            "SELECT * FROM room_events WHERE room_id = ? AND seq > ? ORDER BY seq ASC LIMIT 200",
            (room_id, after),
        ).fetchall()
        view = _room_view(row, user, conn)
        conn.commit()  # the snapshot has served; release it
    finally:
        conn.close()
    events = [_event_dict(r) for r in rows]
    if is_guest:
        events = [_guest_event_view(e) for e in events]
    return {"events": events, "room": view}


class CopilotBody(BaseModel):
    enabled: bool


@app.post("/api/rooms/{room_id}/copilot")
def set_room_copilot(room_id: int, body: CopilotBody, user: dict = Depends(auth.current_user)):
    """Owner's switch: while it is on, the clone answers the
    guest's messages itself, from the clone's saved Q&A memories,
    with the honest fallback when nothing saved matches."""
    row = _room_participant(room_id, user)
    if row["owner_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Co-pilot is the owner's switch")
    if row["status"] != "open":
        raise HTTPException(status_code=409, detail="This room has ended")
    conn = db.connect()
    try:
        # Re-check on the write connection (see _room_for_write).
        _room_for_write(conn, room_id, user)
        conn.execute(
            "UPDATE rooms SET copilot_enabled = ? WHERE id = ?",
            (1 if body.enabled else 0, room_id),
        )
        _append_event(conn, room_id, user["id"], "copilot",
                      "Co-pilot answers are on." if body.enabled else "Co-pilot answers are off.")
        conn.commit()
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    finally:
        conn.close()
    return _room_view(row, user)


class RoomModeBody(BaseModel):
    mode: str = Field(max_length=10)


@app.post("/api/rooms/{room_id}/mode")
def set_room_mode(room_id: int, body: RoomModeBody, user: dict = Depends(auth.current_user)):
    """Take Over / hand back. Owner only. In "live" mode the
    owner's own camera and microphone panel is the main panel on
    their screen and the guest's side shows a clear LIVE PERSON
    state instead of the clone; switching back restores the clone.
    The switch is written into the room transcript either way."""
    row = _room_participant(room_id, user)
    if row["owner_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Take Over is the owner's")
    if row["status"] != "open":
        raise HTTPException(status_code=409, detail="This room has ended")
    if body.mode not in ("clone", "live"):
        raise HTTPException(status_code=422, detail="Unknown room mode")
    text = (
        "The owner took over — you are talking with the real person now."
        if body.mode == "live" else "The owner handed back — the clone is on again."
    )
    conn = db.connect()
    try:
        # Re-check on the write connection (see _room_for_write).
        _room_for_write(conn, room_id, user)
        conn.execute("UPDATE rooms SET mode = ? WHERE id = ?", (body.mode, room_id))
        _append_event(conn, room_id, user["id"], "mode", text, None, {"mode": body.mode})
        conn.commit()
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    finally:
        conn.close()
    return _room_view(row, user)


def _summary_dict(row) -> dict:
    return dict(row)


def _still_connected_ids(conn, user_id: int) -> set:
    """The account ids inside this owner's accepted circle right
    now — one batched lookup, shared by every surface that has to
    decide whether a person named in the owner's records is still
    a connection (the summary list, the vault export)."""
    rows = conn.execute(
        "SELECT requester_id, addressee_id FROM connections "
        "WHERE status = 'accepted' AND (requester_id = ? OR addressee_id = ?)",
        (user_id, user_id),
    ).fetchall()
    return {
        r["addressee_id"] if r["requester_id"] == user_id else r["requester_id"]
        for r in rows
    }


def _make_summary(conn, room, ended_by: int) -> dict:
    created = _parse_stamp(room["created_at"])
    duration = 0
    if created is not None:
        duration = max(0, int((datetime.now(timezone.utc) - created).total_seconds()))
    counts = conn.execute(
        "SELECT kind, COUNT(*) AS n FROM room_events WHERE room_id = ? GROUP BY kind",
        (room["id"],),
    ).fetchall()
    by_kind = {r["kind"]: r["n"] for r in counts}
    message_count = sum(by_kind.get(k, 0) for k in ("message", "whisper", "clone"))
    conn.execute(
        "INSERT OR IGNORE INTO room_summaries (room_id, owner_id, guest_id, clone_id, "
        "duration_seconds, message_count, reaction_count, ended_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (room["id"], room["owner_id"], room["guest_id"], room["clone_id"],
         duration, message_count, by_kind.get("reaction", 0), ended_by),
    )
    row = conn.execute("SELECT * FROM room_summaries WHERE room_id = ?", (room["id"],)).fetchone()
    return _summary_dict(row)


@app.post("/api/rooms/{room_id}/end")
def end_room(room_id: int, user: dict = Depends(auth.current_user)):
    """Either side can end the room. Ending writes the owner's
    post-call summary — duration, how many lines were spoken,
    how many reactions, who ended it — and closes the channel."""
    row = _room_participant(room_id, user)
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Re-read on the write connection, under the write lock
        # the transaction opens with: the other side may
        # have ended the room first (then the existing summary is
        # the answer), or a guest may have been removed from the
        # circle since the check above (then the room is simply
        # not theirs to act on — the same 404 as everywhere).
        fresh = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if fresh is None or user["id"] not in (fresh["owner_id"], fresh["guest_id"]):
            raise HTTPException(status_code=404, detail="Room not found")
        if user["id"] == fresh["guest_id"]:
            link = _connection_between(conn, fresh["owner_id"], fresh["guest_id"])
            if link is None or link["status"] != "accepted":
                raise HTTPException(status_code=404, detail="Room not found")
        if fresh["status"] == "ended":
            existing = conn.execute(
                "SELECT * FROM room_summaries WHERE room_id = ?", (room_id,)
            ).fetchone()
            if existing is not None:
                conn.rollback()  # nothing to write; release the lock
                return _summary_dict(existing)
            # Ended without a summary: only an interruption
            # between the two commits of the old end shape could
            # leave this behind. Complete it from the room's own
            # record — no second ending event, no overwriting
            # who ended it. If the record does not say who ended
            # it, say so with a conflict instead of attributing
            # the ending to whoever happens to ask next: a
            # summary naming the wrong person is worse than none.
            if fresh["ended_by"] is None:
                raise HTTPException(
                    status_code=409,
                    detail="This room has already ended")
            summary = _make_summary(conn, fresh, fresh["ended_by"])
            conn.commit()
            return summary
        # The transition, the ending event and the summary are
        # ONE transaction. The old shape committed the ending
        # first and summarised second, so an interruption between
        # the commits left an ended room with no summary — and
        # the next end request then appended a second ending
        # event and overwrote ended_by. The conditional UPDATE
        # makes the transition itself the race arbiter between
        # two callers ending at once.
        _append_event(conn, room_id, user["id"], "system", "The room ended.")
        cur = conn.execute(
            "UPDATE rooms SET status = 'ended', ended_at = datetime('now'), ended_by = ?, "
            "guest_speaking = 0 WHERE id = ? AND status = 'open'",
            (user["id"], room_id),
        )
        if cur.rowcount != 1:
            # The other caller's ending landed first; discard
            # this transaction's ending event with the rollback
            # and answer with the summary that was committed
            # alongside the winning transition.
            conn.rollback()
            # The rollback released the write lock: take it again
            # before re-reading and synthesising the fallback
            # summary, so no concurrent writer can land between
            # the summary check and the insert.
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM room_summaries WHERE room_id = ?", (room_id,)
            ).fetchone()
            if existing is not None:
                conn.rollback()
                return _summary_dict(existing)
            fresh = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if fresh is None or fresh["ended_by"] is None:
                # As above: no recorded ender, no invented one.
                raise HTTPException(
                    status_code=409,
                    detail="This room has already ended")
            summary = _make_summary(conn, fresh, fresh["ended_by"])
            conn.commit()
            return summary
        row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        summary = _make_summary(conn, row, user["id"])
        conn.commit()
    except BaseException:
        # A refusal (or failure) after BEGIN IMMEDIATE rolls the
        # transaction back explicitly before the connection
        # closes, releasing the write lock at once instead of
        # leaving it to close-time cleanup.
        conn.rollback()
        raise
    finally:
        conn.close()
    return summary


@app.get("/api/room-summaries")
def list_room_summaries(user: dict = Depends(auth.current_user)):
    """The owner's post-call summaries — the in-app version of the
    summary after a call: how long, how much was said, how many
    reactions, who ended it. Nothing is emailed or pushed."""
    conn = db.connect()
    try:
        rows = conn.execute(
            # LEFT JOIN the guest: a summary is the owner's own
            # record and must survive the guest's account being
            # deleted — an inner join silently dropped the whole
            # summary along with the person. The clone join
            # stays inner: a deleted clone's summaries go with
            # the clone, as its other records do.
            "SELECT s.*, u.email AS guest_email, u.display_name AS guest_name, "
            "cl.name AS clone_name FROM room_summaries s "
            "LEFT JOIN users u ON u.id = s.guest_id JOIN clones cl ON cl.id = s.clone_id "
            "WHERE s.owner_id = ? ORDER BY s.id DESC LIMIT 50",
            (user["id"],),
        ).fetchall()
        # One batched circle check for the whole page: which of
        # these guests is the owner still connected to?
        still_connected = _still_connected_ids(conn, user["id"])
    finally:
        conn.close()
    out = []
    for r in rows:
        item = _summary_dict(r)
        if r["guest_id"] in still_connected and r["guest_email"] is not None:
            # Null guards only: an empty display name is a
            # normal account state, not a missing person.
            guest_name = r["guest_name"] if r["guest_name"] is not None else "Former connection"
            item["guest"] = {"id": r["guest_id"], "email": r["guest_email"],
                             "display_name": guest_name}
            item["guest_email"] = r["guest_email"]
            item["guest_name"] = guest_name
        else:
            # The summary itself is the owner's record of the call
            # (duration, counts, clone) and stays — but a person
            # who has left the circle is no longer identified in
            # it: their account id, email and name are redacted
            # from every field that carried them, flat or nested.
            item["guest"] = {"id": None, "email": "", "display_name": "Former connection"}
            item["guest_id"] = None
            item["guest_email"] = ""
            item["guest_name"] = "Former connection"
            # Marked, as the vault export marks its redacted
            # capsules, check-ins and summaries, so a redacted
            # entry can be told apart from one whose guest is
            # still in the circle.
            item["guest_redacted"] = True
            # ended_by names them too when they hung up: the
            # vault export already nulled it, and this list now
            # matches — no surface may keep identifying a person
            # who left through a field the others redacted. The
            # redaction follows the person it names, though, not
            # the row: when the owner ended the call themselves,
            # ended_by is the viewer's own id and stays — erasing
            # it would falsify the owner's own record ("you ended
            # this call") to hide someone it never identified.
            if item["ended_by"] is not None and item["ended_by"] != user["id"] \
                    and item["ended_by"] not in still_connected:
                item["ended_by"] = None
        item["clone_name"] = r["clone_name"]
        out.append(item)
    return {"summaries": out}


# ---------- proactive check-ins ----------
#
# A standing plan: on this weekday, at this local time, this clone
# checks in on this person in the owner's circle, with this
# message. The app keeps no background sender — nothing is pushed
# or emailed. The owner's "due today" list is the delivery: tap a
# due check-in and the capsule composer opens prefilled, or open a
# room. Times are the RECIPIENT-side plan as the owner sets them:
# the weekday and clock are read in the timezone offset stored
# with the check-in.

CHECKIN_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class CheckinBody(BaseModel):
    clone_id: int
    recipient_id: int
    weekday: int = Field(ge=0, le=6)
    local_time: str = Field(max_length=5)
    tz_offset_minutes: int = Field(default=0, ge=-840, le=840)
    # Optional IANA zone name; when present, "today" and the local
    # clock are read in that zone (DST-safe) instead of the offset.
    tz_name: str | None = Field(default=None, max_length=64)
    template_text: str = Field(min_length=1, max_length=1000)
    language: str = Field(default=languages.DEFAULT_LANGUAGE, max_length=20)

    @field_validator("tz_name")
    @classmethod
    def _clean_tz(cls, v):
        return _clean_tz_name(v)

    @field_validator("local_time")
    @classmethod
    def _clean_time(cls, v):
        v = _clean_text(v, strip=True)
        try:
            parsed = datetime.strptime(v, "%H:%M")
        except ValueError:
            raise ValueError("Time must be HH:MM")
        return parsed.strftime("%H:%M")

    @field_validator("template_text")
    @classmethod
    def _clean_text_field(cls, v):
        return _require_non_blank(_clean_text(v, strip=True, multiline=True))

    @field_validator("language")
    @classmethod
    def _clean_language(cls, v):
        v = _clean_text(v, strip=True)
        if not languages.is_allowed(v):
            raise ValueError("Unsupported language")
        return v


def _checkin_dict(row, due_today: bool = False, time_reached: bool = False,
                  local_date: str | None = None) -> dict:
    item = dict(row)
    item["weekday_name"] = CHECKIN_WEEKDAYS[row["weekday"]]
    item["due_today"] = due_today
    item["time_reached"] = time_reached
    if local_date is not None:
        item["local_date"] = local_date
    return item


@app.post("/api/checkins", status_code=201)
def create_checkin(body: CheckinBody, request: Request, user: dict = Depends(auth.current_user)):
    _rate("checkin_user", str(user["id"]), 60, 3600)
    clone = _own_clone(body.clone_id, user)
    # The same active gate capsules apply: a check-in is the
    # clone speaking on a schedule, and a draft clone has not
    # completed its consent recording.
    _require_active(clone)
    conn = db.connect()
    try:
        target = conn.execute("SELECT id FROM users WHERE id = ?", (body.recipient_id,)).fetchone()
    finally:
        conn.close()
    if target is None or not are_connected(user["id"], body.recipient_id):
        # One answer for "no such account" and "not in your
        # circle" (see create_room).
        raise HTTPException(status_code=422, detail="That person cannot be added")
    conn = db.connect()
    try:
        # The circle gate is re-verified HERE, on the connection
        # that writes the check-in: the check above ran on a
        # connection that has since closed, and a connection
        # removed in between must not slip a plan through on a
        # stale read (the same re-verification create_room
        # does). The refusal is the same one the pre-check gives.
        # BEGIN IMMEDIATE makes the re-verification and the
        # insert one serial step: on the deferred opening the
        # module defaults to, the re-verification read held no
        # lock, and a removal landing between it and the insert
        # still slipped a plan through — the conditional
        # insert's WHERE guards the quota counts atomically,
        # but not the link it was gated on. Under the write
        # lock the removal either lands first (and the
        # re-verification sees it) or waits for the plan to
        # exist.
        conn.execute("BEGIN IMMEDIATE")
        # The clone is re-read HERE too, under the write lock,
        # for the same reason the link is: the pre-check read it
        # on a connection that has since closed, and a clone
        # deleted in between would reach the conditional insert
        # and surface as a foreign-key conflict, while one
        # switched off in between would not surface at all. The
        # answers are the pre-check's own: 404 for a clone that
        # is gone, the active gate's 409 for one that was
        # switched off.
        _require_active(_own_clone_on(conn, body.clone_id, user))
        link = _connection_between(conn, user["id"], body.recipient_id)
        if link is None or link["status"] != "accepted":
            raise HTTPException(status_code=422, detail="That person cannot be added")
        # Stored-row quotas, enforced by the same conditional
        # insert as talks and memories: the rate limit above
        # slows creation, but without a stored cap a patient
        # account could accumulate plans without bound, and
        # every due-list read walks the whole table. Two caps:
        # per clone (as before) and per account, so the total
        # the due list can ever be asked to load is bounded too.
        cur = conn.execute(
            "INSERT INTO checkins (owner_id, clone_id, recipient_id, weekday, local_time, "
            "tz_offset_minutes, tz_name, template_text, language) "
            "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ? "
            "WHERE (SELECT COUNT(*) FROM checkins WHERE clone_id = ?) < ? "
            "AND (SELECT COUNT(*) FROM checkins WHERE owner_id = ?) < ?",
            (user["id"], body.clone_id, body.recipient_id, body.weekday, body.local_time,
             body.tz_offset_minutes, body.tz_name, body.template_text.strip(), body.language,
             body.clone_id, max_checkins_per_clone(),
             user["id"], max_checkins_per_account()),
        )
        if cur.rowcount == 0:
            per_clone = conn.execute(
                "SELECT COUNT(*) FROM checkins WHERE clone_id = ?", (body.clone_id,)
            ).fetchone()[0]
            if per_clone >= max_checkins_per_clone():
                raise HTTPException(
                    status_code=409,
                    detail=f"Check-in limit reached ({max_checkins_per_clone()} per clone). Delete some check-ins first.",
                )
            raise HTTPException(
                status_code=409,
                detail=f"Check-in limit reached ({max_checkins_per_account()} per account). Delete some check-ins first.",
            )
        conn.commit()
        row = conn.execute("SELECT * FROM checkins WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return _checkin_dict(row)


@app.get("/api/checkins")
def list_checkins(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict = Depends(auth.current_user),
):
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM checkins WHERE owner_id = ? ORDER BY weekday ASC, local_time ASC "
            "LIMIT ? OFFSET ?",
            (user["id"], limit, offset),
        ).fetchall()
    finally:
        conn.close()
    return {"checkins": [_checkin_dict(r) for r in rows]}


@app.get("/api/checkins/due")
def due_checkins(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict = Depends(auth.current_user),
):
    """Check-ins whose weekday is today in the timezone stored
    with each check-in. ``time_reached`` says whether today's
    planned clock time has arrived there yet."""
    now_utc = datetime.now(timezone.utc)
    conn = db.connect()
    try:
        # The hygiene filter runs in SQL now, not over the whole
        # table in Python: only plans whose recipient is still in
        # the owner's circle and whose clone is still active can
        # be due (checked the same way the capsule inbox checks
        # at delivery time — a departed person's plan is not due,
        # and listing it would keep it in front of the owner
        # forever). The account's stored cap bounds what this
        # loads. The weekday/clock test itself stays in Python
        # below: it is per-row timezone work SQL cannot do.
        rows = conn.execute(
            "SELECT c.* FROM checkins c "
            "JOIN clones cl ON cl.id = c.clone_id AND cl.user_id = c.owner_id "
            "AND cl.status = 'active' "
            "WHERE c.owner_id = ? AND EXISTS ("
            "SELECT 1 FROM connections WHERE status = 'accepted' AND "
            "((requester_id = c.owner_id AND addressee_id = c.recipient_id) "
            "OR (requester_id = c.recipient_id AND addressee_id = c.owner_id))"
            ") ORDER BY c.local_time ASC LIMIT ?",
            (user["id"], max_checkins_per_account()),
        ).fetchall()
    finally:
        conn.close()
    due = []
    for row in rows:
        # "Today" is read in the check-in's own timezone: the
        # stored IANA zone when one is set (so the weekday and the
        # clock follow daylight saving), the fixed offset
        # otherwise (rows written before zones existed).
        if row["tz_name"]:
            try:
                local_now = now_utc.astimezone(ZoneInfo(row["tz_name"]))
            except Exception:
                local_now = now_utc + timedelta(minutes=row["tz_offset_minutes"])
        else:
            local_now = now_utc + timedelta(minutes=row["tz_offset_minutes"])
        if local_now.weekday() != row["weekday"]:
            continue
        reached = local_now.strftime("%H:%M") >= row["local_time"]
        due.append(_checkin_dict(row, due_today=True, time_reached=reached,
                                 local_date=local_now.date().isoformat()))
    return {"checkins": due[offset:offset + limit]}


@app.delete("/api/checkins/{checkin_id}")
def delete_checkin(checkin_id: int, user: dict = Depends(auth.current_user)):
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM checkins WHERE id = ?", (checkin_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Check-in not found")
        if row["owner_id"] != user["id"]:
            # Same 404 as missing (see _own_clone).
            raise HTTPException(status_code=404, detail="Check-in not found")
        conn.execute("DELETE FROM checkins WHERE id = ?", (checkin_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


# ---------- plans & payments ----------

def _upgrade_detail(what: str) -> str:
    return (f"{what} Continue for $5/month billed annually (Plus, "
            "300 talk minutes a month), or Legacy Family for more. "
            "Cancel anytime. See Plans to upgrade.")


@app.get("/api/billing/plans")
def billing_plans():
    return billing.plans_view()


@app.get("/api/billing/me")
def billing_me(user: dict = Depends(auth.current_user)):
    return billing.plan_view(user)


class CheckoutBody(BaseModel):
    plan: str = Field(default="plus", max_length=20)
    interval: str = Field(default="year", max_length=10)


@app.post("/api/billing/checkout")
def billing_checkout(body: CheckoutBody, request: Request,
                     user: dict = Depends(auth.current_user)):
    _rate("billing_checkout_user", str(user["id"]), 10, 3600)
    plan, interval = body.plan.strip().lower(), body.interval.strip().lower()
    if plan == "extra":
        interval = "once"
    if (plan, interval) not in (("plus", "month"), ("plus", "year"),
                                ("legacy", "month"), ("legacy", "year"),
                                ("extra", "once")):
        raise HTTPException(status_code=422, detail="Choose Plus, Legacy Family, or extra minutes.")
    if billing.is_exempt(user):
        raise HTTPException(status_code=409, detail="This account is unlimited and is never charged.")
    current = billing.effective_plan(user)
    if plan != "extra" and current == plan:
        raise HTTPException(
            status_code=409,
            detail=f"You already have {billing.PLANS[plan]['name']}.")
    if plan != "extra" and billing.has_subscription(user):
        raise HTTPException(status_code=409, detail="You already have a subscription. Cancel it before choosing another plan.")
    if not os.environ.get("STRIPE_SECRET_KEY") or not billing.price_id(plan, interval):
        # Honest until the owner connects payment keys for this
        # plan: no fake charge, no pretend upgrade.
        raise HTTPException(
            status_code=503,
            detail="Payments opening soon — this plan will open here. "
                   "Your minutes keep working meanwhile.")
    try:
        url = billing.create_checkout_session(user, plan, interval)
    except RuntimeError:
        raise HTTPException(
            status_code=502,
            detail="Payments could not be reached just now. Nothing was charged — please try again.")
    return {"url": url}


@app.post("/api/billing/cancel")
def billing_cancel(request: Request, user: dict = Depends(auth.current_user)):
    _rate("billing_cancel_user", str(user["id"]), 10, 3600)
    if billing.is_exempt(user):
        raise HTTPException(status_code=409, detail="This account is unlimited and is never charged.")
    if not billing.is_plus(user):
        raise HTTPException(status_code=409, detail="You are on the free plan — nothing to cancel.")
    try:
        outcome = billing.cancel_subscription(user)
    except RuntimeError:
        raise HTTPException(
            status_code=502,
            detail="Payments could not be reached just now. Your plan is unchanged — please try again.")
    return {"ok": True, "outcome": outcome, **billing.plan_view(user)}


@app.post("/api/billing/webhook")
async def billing_webhook(request: Request):
    payload = await request.body()
    if not os.environ.get("STRIPE_WEBHOOK_SECRET"):
        raise HTTPException(status_code=503, detail="Payments are not connected yet.")
    if not billing.verify_webhook(payload, request.headers.get("stripe-signature", "")):
        raise HTTPException(status_code=400, detail="Invalid signature.")
    try:
        event = json.loads(payload.decode())
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid event.")
    outcome = billing.apply_webhook_event(event)
    if outcome == "no-user":
        # Non-2xx so the provider retries (events can arrive early).
        raise HTTPException(status_code=503, detail="Account not linked yet.")
    return {"ok": True, "outcome": outcome}


# ---------- frontend ----------

@app.get("/health")
def health():
    # The health check proves the app can reach its database,
    # not just that the process is up: a server whose data file
    # is gone or locked is not healthy, and says so (503).
    try:
        conn = db.connect()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
    except Exception:
        return Response(
            json.dumps({"ok": False, "app": "TwinVisit", "db": "unreachable"}),
            status_code=503,
            media_type="application/json",
        )
    voice_status = voice.ensure_worker_async()
    return {"ok": True, "app": "TwinVisit", "db": "ok",
            "voice": voice_status}


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
