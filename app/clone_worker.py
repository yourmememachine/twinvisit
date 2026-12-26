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
    "ta": "piper/ta/ta_IN/google/medium/ta_IN-google-medium.onnx",
    "ur": "piper/ur/ur_PK/aegis_female/medium/ur_PK-aegis_female-medium.onnx",
    "mr": "piper/mr/mr_IN/google/medium/mr_IN-google-medium.onnx",
    "gu": "piper/gu/gu_IN/google/medium/gu_IN-google-medium.onnx",
    "kn": "piper/kn/kn_IN/google/medium/kn_IN-google-medium.onnx",
    "ml": "piper/ml/ml_IN/meera/medium/ml_IN-meera-medium.onnx",
    "bn": "piper/bn/bn_BD/google/medium/bn_BD-google-medium.onnx",
    "de": "piper/de/de_DE/kerstin/medium/de_DE-kerstin-medium.onnx",
    "it": "piper/it/it_IT/paola/medium/it_IT-paola-medium.onnx",
    "pt": "piper/pt/pt_PT/tugao/medium/pt_PT-tugao-medium.onnx",
    "nl": "piper/nl/nl_BE/nathalie/medium/nl_BE-nathalie-medium.onnx",
    "pl": "piper/pl/pl_PL/gosia/medium/pl_PL-gosia-medium.onnx",
    "tr": "piper/tr/tr_TR/dfki/medium/tr_TR-dfki-medium.onnx",
    "id": "piper/id/id_ID/news_tts/medium/id_ID-news_tts-medium.onnx",
    "ar": "piper/ar/ar_JO/kareem/medium/ar_JO-kareem-medium.onnx",
    "ru": "piper/ru/ru_RU/irina/medium/ru_RU-irina-medium.onnx",
    "ja": "piper/ja/ja_JP/kokoro/medium/ja_JP-kokoro-medium.onnx",
    "ko": "piper/ko/ko_KR/kss/medium/ko_KR-kss-medium.onnx",
}

# Maya demo voice: female in EVERY language (clone conversion
# keeps the owner's own timbre and is unchanged). Telugu has no
# female Piper model — its male base (venkatesh, F0 ~160Hz) is
# tone-colour converted to a female timbre below (measured
# F0 ~239Hz, in line with the other female bases 196-246Hz).
DEMO_VOICES = {
    "en": "piper/en/en_US/hfc_female/medium/en_US-hfc_female-medium.onnx",  # owner pick C
    "es": "piper/es/es_MX/claude/high/es_MX-claude-high.onnx",
    "fr": "piper/fr/fr_FR/siwis/medium/fr_FR-siwis-medium.onnx",
    "hi": "piper/hi/hi_IN/priyamvada/medium/hi_IN-priyamvada-medium.onnx",
    "te": "piper/te/te_IN/padmavathi/medium/te_IN-padmavathi-medium.onnx",
    "zh": "piper/zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx",
    "ta": "piper/ta/ta_IN/google/medium/ta_IN-google-medium.onnx",
    "ur": "piper/ur/ur_PK/aegis_female/medium/ur_PK-aegis_female-medium.onnx",
    "mr": "piper/mr/mr_IN/google/medium/mr_IN-google-medium.onnx",
    "gu": "piper/gu/gu_IN/google/medium/gu_IN-google-medium.onnx",
    "kn": "piper/kn/kn_IN/google/medium/kn_IN-google-medium.onnx",
    "ml": "piper/ml/ml_IN/meera/medium/ml_IN-meera-medium.onnx",
    "bn": "piper/bn/bn_BD/google/medium/bn_BD-google-medium.onnx",
    "de": "piper/de/de_DE/kerstin/medium/de_DE-kerstin-medium.onnx",
    "it": "piper/it/it_IT/paola/medium/it_IT-paola-medium.onnx",
    "pt": "piper/pt/pt_PT/tugao/medium/pt_PT-tugao-medium.onnx",
    "nl": "piper/nl/nl_BE/nathalie/medium/nl_BE-nathalie-medium.onnx",
    "pl": "piper/pl/pl_PL/gosia/medium/pl_PL-gosia-medium.onnx",
    "tr": "piper/tr/tr_TR/dfki/medium/tr_TR-dfki-medium.onnx",
    "id": "piper/id/id_ID/news_tts/medium/id_ID-news_tts-medium.onnx",
    "ar": "piper/ar/ar_JO/kareem/medium/ar_JO-kareem-medium.onnx",
    "ru": "piper/ru/ru_RU/irina/medium/ru_RU-irina-medium.onnx",
    "ja": "piper/ja/ja_JP/kokoro/medium/ja_JP-kokoro-medium.onnx",
    "ko": "piper/ko/ko_KR/kss/medium/ko_KR-kss-medium.onnx",
}

# Picker languages with no Piper voice at all: Punjabi (pa)
# stays on the labelled device-voice fallback, never garble.

_converter = None
_piper: dict = {}
_src_se: dict = {}
_tgt_se: dict = {}
_female_se = None
# Demo languages whose only Piper base is male: convert the
# base to Maya's female timbre instead of shipping a male Maya.
# Male-only/low bases (measured F0 111-146Hz) converted to
# Maya's female timbre; female bases measured 152-329Hz stay.
DEMO_FEMALE_CONVERT = {"pt", "ar", "tr", "gu", "ja"}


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


def _clean_reference(audio, sr):
    """Voiced-only, level-normalised reference from the owner's
    sample. Owner sample measured 47s with only ~17s voiced at
    -27 LUFS; the old loudest-12s window was 57% voiced at
    -28dB RMS and diluted the timbre (clone sounded like
    someone else). Keep speech segments only, normalise each
    to -20dB RMS, concat up to 20s (85%+ voiced)."""
    import librosa
    import numpy as np
    try:
        from scipy.signal import butter, sosfilt
        audio = sosfilt(butter(2, 70, btype="highpass", fs=sr,
                               output="sos"), audio).astype(np.float32)
    except Exception:
        pass
    parts, total = [], 0.0
    for start, end in librosa.effects.split(
            audio, top_db=32, frame_length=2048, hop_length=512):
        if end - start < sr * 0.2:
            continue
        seg = audio[start:end].copy()
        rms = float(np.sqrt(np.mean(seg ** 2))) + 1e-9
        seg *= min((10 ** (-20 / 20)) / rms, 8.0)
        peak = float(np.max(np.abs(seg))) if len(seg) else 0
        if peak > 0.89:
            seg *= 0.89 / peak
        parts.append(seg)
        parts.append(np.zeros(int(sr * 0.08), dtype=np.float32))
        total += len(seg) / sr
        if total >= 20:
            break
    if total < 1.0:  # too little detected speech: trim edges only
        cleaned = audio
        try:
            trimmed, _ = librosa.effects.trim(
                audio, top_db=32, frame_length=2048, hop_length=512)
            if len(trimmed) >= sr // 2:
                cleaned = trimmed
        except Exception:
            pass
    else:
        cleaned = np.concatenate(parts)
    # Final RMS normalise (~-20 dB) with a peak ceiling so the
    # speaker embedding sees a stable level on every sample.
    cleaned = np.asarray(cleaned, dtype=np.float32)
    rms = float(np.sqrt(np.mean(cleaned ** 2))) + 1e-9
    cleaned *= min(0.1 / rms, 8.0)
    peak = float(np.max(np.abs(cleaned))) if len(cleaned) else 0
    if peak > 0.89:
        cleaned *= 0.89 / peak
    return cleaned


def _cache_dir() -> Path:
    path = Path(os.environ.get("TWINVISIT_DATA_DIR", "data")) / "voice-cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def target_se(sample_path: str):
    """Owner timbre embedding, cached on disk by sample content.
    v3 cache: silence-trimmed, RMS-normalised voiced reference, embedding averaged over
    4 chunks (held-out similarity 0.96 vs 0.91 for old window)."""
    key = _sample_key(sample_path)
    if key in _tgt_se:
        return _tgt_se[key]
    cache = _cache_dir() / f"se-v3-{key}.pth"
    if cache.exists():
        try:
            se = torch.load(cache, map_location="cpu", weights_only=True)
        except Exception:
            cache.unlink(missing_ok=True)  # corrupt cache: regenerate
            return target_se(sample_path)
    else:
        import librosa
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
        cleaned = _clean_reference(audio, sr)
        import tempfile
        with tempfile.TemporaryDirectory() as work:
            ref = Path(work) / "ref.wav"
            sf.write(ref, cleaned, sr)
            chunks = []
            for i in range(4):
                part = cleaned[i * len(cleaned) // 4:(i + 1) * len(cleaned) // 4]
                if len(part) < sr // 2:
                    continue
                chunk = Path(work) / f"c{i}.wav"
                sf.write(chunk, part, sr)
                chunks.append(str(chunk))
            se = converter().extract_se(chunks or [str(ref)],
                                        se_save_path=str(cache))
    _tgt_se[key] = se
    return se


# Stronger free-CPU emotion prosody. This changes pace and
# variability only: accent/emotion still come from the base
# Piper voice, while OpenVoice transfers the owner's timbre.
_PROSODY = {  # emotion -> (length_scale, noise_scale)
    "happy": (0.85, 0.85), "laugh": (0.80, 0.90),
    "playful": (0.82, 0.90), "surprised": (0.88, 0.82),
    "concern": (1.15, 0.45), "concerned": (1.15, 0.45),
    "sad": (1.22, 0.40), "calm": (1.06, 0.55),
    "warm": (1.04, 0.58), "thoughtful": (1.08, 0.50),
    "angry": (0.90, 0.70), "neutral": (1.00, 0.65)}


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


def female_se():
    """Maya's female timbre embedding, from a generated female
    base line (priyamvada). Cached in-process + on disk."""
    global _female_se
    if _female_se is not None:
        return _female_se
    cache = _cache_dir() / "maya-female-se.pth"
    if cache.exists():
        try:
            _female_se = torch.load(cache, map_location="cpu",
                                    weights_only=True)
            return _female_se
        except Exception:
            cache.unlink(missing_ok=True)  # corrupt cache: regenerate
    _, voice = piper_voice("hi", demo=True)
    ref = _cache_dir() / "maya-female-ref.wav"
    _synth_wav(voice, "नमस्ते, मैं माया हूँ। मुझसे कुछ भी पूछिए।",
               str(ref))
    _female_se = converter().extract_se(
        [str(ref)], se_save_path=str(cache))
    return _female_se


def synth(text: str, lang: str, sample_path: str, out_path: str,
          emotion: str = "") -> dict:
    started = time.time()
    base, voice = piper_voice(lang, demo=not sample_path)
    if not sample_path:
        # Demo voice: female base, or female conversion where
        # the only base is male (Telugu). Never a male Maya.
        if base in DEMO_FEMALE_CONVERT:
            tmp = out_path + ".base.wav"
            _synth_wav(voice, text, tmp, emotion)
            converter().convert(
                audio_src_path=tmp,
                src_se=converter().extract_se([tmp]),
                tgt_se=female_se(), output_path=out_path, tau=0.3)
            os.unlink(tmp)
        else:
            _synth_wav(voice, text, out_path, emotion)
        import soundfile as sf
        info = sf.info(out_path)
        return {"ok": True, "seconds": round(time.time() - started, 2),
                "duration": round(info.duration, 2), "lang": base}
    tmp = out_path + ".base.wav"
    _synth_wav(voice, text, tmp, emotion)
    # Source embedding from THIS sentence, never the warmup
    # "Hello.": a 0.5s source SE pushed converted pitch to
    # ~192Hz vs owner's 137Hz and similarity 0.72; actual-
    # sentence source measured 137Hz, similarity 0.76.
    src_se = converter().extract_se([tmp])
    converter().convert(
        audio_src_path=tmp, src_se=src_se,
        tgt_se=target_se(sample_path), output_path=out_path,
        tau=float(os.environ.get("TWINVISIT_CLONE_TAU", "0.3")))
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
    # Core demo voices warm; the other picker languages load
    # lazily on first use (25 resident models would eat RAM).
    for lang in ("en", "hi", "te"):
        piper_voice(lang, demo=True)
    female_se()
    for lang in ("en", "es", "fr", "hi", "te", "zh"):
        base, voice = piper_voice(lang)
        tmp = f"data/voice-cache/warmup-{base}.wav"
        Path(tmp).parent.mkdir(parents=True, exist_ok=True)
        with wave.open(tmp, "wb") as wf:
            voice.synthesize_wav("Hello.", wf)
        converter().extract_se([tmp])  # warm only; never reuse
        os.unlink(tmp)


def main() -> None:
    proto = sys.stdout
    sys.stdout = sys.stderr
    try:
        warmup()
    except Exception as exc:  # report on first request instead
        print(json.dumps({"warmup_error": type(exc).__name__}),
              file=sys.stderr, flush=True)
    print(json.dumps({"ready": True}), file=proto, flush=True)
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
        print(json.dumps(out), file=proto, flush=True)


if __name__ == "__main__":
    main()
