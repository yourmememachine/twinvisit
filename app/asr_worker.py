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
    # Fast single pass: picker/forced language is authoritative for
    # the reply (v86 picker-wins), so skip detection + possible second
    # full decode. No language given -> detect once. Greedy decode.
    opts = dict(vad_filter=True, beam_size=1, best_of=1, temperature=0.0,
                condition_on_previous_text=False,
                vad_parameters=dict(min_silence_duration_ms=300,
                                    speech_pad_ms=100))
    segments, info = model().transcribe(path, language=base, **opts)
    text = " ".join(s.text.strip() for s in segments).strip()
    if _is_repetition_garble(text):
        # Greedy decode collapses some Telugu/Hindi speech into a
        # repeated syllable (measured v90). One beam retry with a
        # repetition penalty recovers real words; only garbled
        # turns pay the extra decode, fast path stays single-pass.
        retry_opts = dict(opts, beam_size=5, best_of=5,
                          repetition_penalty=1.2,
                          no_repeat_ngram_size=3)
        segments, info = model().transcribe(
            path, language=base, **retry_opts)
        retry = " ".join(s.text.strip() for s in segments).strip()
        if retry and not _is_repetition_garble(retry):
            text = retry
    return {"ok": True, "text": text,
            "language": getattr(info, "language", base or "") or ""}


def _is_repetition_garble(text: str) -> bool:
    """True when one syllable/word repeats to fill the transcript."""
    compact = "".join((text or "").split())
    if len(compact) < 12:
        return False
    for n in (1, 2, 3):
        grams = [compact[i:i + n] for i in range(len(compact) - n + 1)]
        if grams and max(grams.count(g) for g in set(grams)) \
                >= 0.45 * len(grams):
            return True
    words = (text or "").split()
    return len(words) >= 6 and len(set(words)) <= 2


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
