"""Resident free local ASR worker (faster-whisper, voice venv).

iOS Safari speech recognition dies with service-not-allowed when
Dictation is off (owner hit this in Telugu). The page then records
audio and uploads it here instead: transcription is local/free,
the audio file is deleted by the caller right after, nothing is
stored or sent anywhere.

One JSON line in:  {"path": ..., "lang": "te-IN"}
One JSON line out: {"ok": true, "text": ..., "language": "te"}
"""
from __future__ import annotations

import json
import os
import sys

_model = None


def model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel
        # small: cached locally, usable Telugu/Hindi; tiny garbles
        # Indic scripts. CPU int8 keeps this VM responsive.
        _model = WhisperModel(
            os.environ.get("TWINVISIT_ASR_MODEL", "small"),
            device="cpu", compute_type="int8", cpu_threads=2,
            local_files_only=True)  # cached model, never downloads
    return _model


def transcribe(path: str, lang: str = "", force: bool = False) -> dict:
    base = (lang or "").split("-")[0].lower() or None
    # Detect first: the picker is a hint, not proof of what was said.
    opts = dict(vad_filter=True, beam_size=1, condition_on_previous_text=False)
    segments, info = model().transcribe(path, language=base if force else None, **opts)
    if not force and base and getattr(info, "language_probability", 1.0) < 0.6:
        segments, info = model().transcribe(path, language=base, **opts)
    text = " ".join(s.text.strip() for s in segments).strip()
    return {"ok": True, "text": text,
            "language": getattr(info, "language", base or "") or ""}


def main() -> None:
    try:
        model()  # warm: first mic tap must not pay model load
    except Exception as exc:
        print(json.dumps({"warmup_error": type(exc).__name__}),
              file=sys.stderr, flush=True)
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            out = transcribe(req["path"], req.get("lang") or "", bool(req.get("force")))
        except Exception as exc:
            out = {"ok": False, "error": type(exc).__name__}
        print(json.dumps(out, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
