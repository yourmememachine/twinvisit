"""Resident fast-clone worker: models stay warm, sentences in seconds.

Run by the voice venv python (torch + piper live there), spoken to
over stdin/stdout JSON lines by app.voice. One request per line:
  {"text": ..., "lang": "en-US", "sample_path": ..., "out_path": ...}
One reply per line:
  {"ok": true, "seconds": 4.2, "duration": 2.6}  or  {"ok": false, ...}

Pipeline: Piper base voice for the language -> tone-colour
conversion into the owner's timbre (speaker embedding from their
own sample, cached by sample hash). Nothing leaves this machine.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import torch

torch.set_num_threads(2)

MODELS = Path(os.environ.get(
    "TWINVISIT_VOICE_MODELS",
    str(Path(__file__).resolve().parent.parent / "data/voice-models")))
PIPER_VOICES = {
    "en": "piper/en/en_US/ryan/medium/en_US-ryan-medium.onnx",
    "es": "piper/es/es_ES/davefx/medium/es_ES-davefx-medium.onnx",
    "fr": "piper/fr/fr_FR/tom/medium/fr_FR-tom-medium.onnx",
    "hi": "piper/hi/hi_IN/rohan/medium/hi_IN-rohan-medium.onnx",
    "te": "piper/te/te_IN/venkatesh/medium/te_IN-venkatesh-medium.onnx",
    "zh": "piper/zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx",
}

# Maya demo voice: female models (clone conversion keeps the
# owner's own timbre and is unchanged). Telugu has no female
# Piper model, so it falls back to the existing base honestly.
DEMO_VOICES = {
    "en": "piper/en/en_US/amy/medium/en_US-amy-medium.onnx",
    "es": "piper/es/es_MX/claude/high/es_MX-claude-high.onnx",
    "fr": "piper/fr/fr_FR/siwis/medium/fr_FR-siwis-medium.onnx",
    "hi": "piper/hi/hi_IN/priyamvada/medium/hi_IN-priyamvada-medium.onnx",
    "zh": "piper/zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx",
}

_converter = None
_piper: dict = {}
_src_se: dict = {}
_tgt_se: dict = {}


def converter():
    global _converter
    if _converter is None:
        from app.clonevoice import ToneColorConverter
        conv = ToneColorConverter(
            str(MODELS / "openvoice/converter/config.json"), device="cpu")
        conv.load_ckpt(str(MODELS / "openvoice/converter/checkpoint.pth"))
        _converter = conv
    return _converter


def piper_voice(lang: str, demo: bool = False):
    base = (lang or "en").split("-")[0].lower()
    table = DEMO_VOICES if demo and base in DEMO_VOICES else PIPER_VOICES
    if base not in table:
        base = "en"
    key = ("demo:" if table is DEMO_VOICES else "") + base
    if key not in _piper:
        from piper import PiperVoice
        _piper[key] = PiperVoice.load(str(MODELS / table[base]))
    return base, _piper[key]


def _sample_key(sample_path: str) -> str:
    digest = hashlib.sha256()
    with open(sample_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()[:32]


def target_se(sample_path: str):
    """Owner timbre embedding, cached on disk by sample content."""
    key = _sample_key(sample_path)
    if key in _tgt_se:
        return _tgt_se[key]
    cache = Path("data/voice-cache") / f"se-{key}.pth"
    if cache.exists():
        se = torch.load(cache, map_location="cpu", weights_only=False)
    else:
        # Trim silence and keep the loudest 12 seconds: a long,
        # quiet reference dilutes the timbre and slows extraction.
        import librosa
        import numpy as np
        import soundfile as sf
        try:
            audio, sr = librosa.load(sample_path, sr=22050, mono=True)
        except Exception:
            # Browser samples arrive as webm/mp4: decode via ffmpeg.
            import subprocess
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-i", sample_path,
                     "-ar", "22050", "-ac", "1", tmp.name],
                    check=True, timeout=60)
                audio, sr = librosa.load(tmp.name, sr=22050, mono=True)
        trimmed, _ = librosa.effects.trim(audio, top_db=35)
        if len(trimmed) > sr * 12:
            window = sr * 12
            energy = np.convolve(
                trimmed ** 2, np.ones(sr), mode="same")
            start = int(np.argmax(energy))
            start = max(0, min(start - window // 2, len(trimmed) - window))
            trimmed = trimmed[start:start + window]
        if len(trimmed) < sr:  # too little speech: use it all
            trimmed = audio
        ref = Path("data/voice-cache") / f"se-{key}.wav"
        ref.parent.mkdir(parents=True, exist_ok=True)
        sf.write(ref, trimmed, sr)
        se = converter().extract_se([str(ref)], se_save_path=str(cache))
    _tgt_se[key] = se
    return se


_PROSODY = {  # emotion -> (length_scale, noise_scale)
    "happy": (0.92, 0.75), "laugh": (0.9, 0.8), "surprised": (0.94, 0.8),
    "concern": (1.08, 0.55), "sad": (1.12, 0.5), "calm": (1.04, 0.6)}


def _synth_wav(voice, text: str, out_path: str, emotion: str = "") -> None:
    profile = _PROSODY.get(emotion or "")
    with wave.open(out_path, "wb") as wf:
        if profile:
            try:
                from piper.config import SynthesisConfig
                voice.synthesize_wav(text, wf, syn_config=SynthesisConfig(
                    length_scale=profile[0], noise_scale=profile[1]))
                return
            except Exception:
                pass
        voice.synthesize_wav(text, wf)


def synth(text: str, lang: str, sample_path: str, out_path: str,
          emotion: str = "") -> dict:
    started = time.time()
    base, voice = piper_voice(lang, demo=not sample_path)
    if not sample_path:
        # Demo voice: Piper base only, no clone conversion.
        _synth_wav(voice, text, out_path, emotion)
        import soundfile as sf
        info = sf.info(out_path)
        return {"ok": True, "seconds": round(time.time() - started, 2),
                "duration": round(info.duration, 2), "lang": base}
    tmp = out_path + ".base.wav"
    _synth_wav(voice, text, tmp, emotion)
    if base not in _src_se:
        _src_se[base] = converter().extract_se([tmp])
    converter().convert(
        audio_src_path=tmp, src_se=_src_se[base],
        tgt_se=target_se(sample_path), output_path=out_path,
        tau=float(os.environ.get("TWINVISIT_CLONE_TAU", "0.4")))
    os.unlink(tmp)
    import soundfile as sf
    info = sf.info(out_path)
    return {"ok": True, "seconds": round(time.time() - started, 2),
            "duration": round(info.duration, 2), "lang": base}


def warmup() -> None:
    """Load converter + every base voice + source embeddings up
    front, so the first real sentence is already fast."""
    converter()
    # Maya's female demo voices too: first demo sentence must not
    # pay the model-load cost (it did — seconds of silence).
    for lang in DEMO_VOICES:
        piper_voice(lang, demo=True)
    for lang in PIPER_VOICES:
        base, voice = piper_voice(lang)
        tmp = f"data/voice-cache/warmup-{base}.wav"
        Path(tmp).parent.mkdir(parents=True, exist_ok=True)
        with wave.open(tmp, "wb") as wf:
            voice.synthesize_wav("Hello.", wf)
        _src_se[base] = converter().extract_se([tmp])
        os.unlink(tmp)


def main() -> None:
    try:
        warmup()
    except Exception as exc:  # report on first request instead
        print(json.dumps({"warmup_error": type(exc).__name__}),
              file=sys.stderr, flush=True)
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            out = synth(req["text"], req.get("lang", "en-US"),
                        req.get("sample_path") or "", req["out_path"],
                        req.get("emotion") or "")
        except Exception as exc:
            out = {"ok": False, "error": type(exc).__name__}
        print(json.dumps(out), flush=True)


if __name__ == "__main__":
    main()
