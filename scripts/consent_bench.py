#!/usr/bin/env python3
"""Consent word-check benchmark on synthetic speakers.

Needs: pip install piper-tts sherpa-onnx numpy, ffmpeg, and from the
k2-fsa/sherpa-onnx GitHub releases, unpacked side by side:
  vits-piper-en_US-libritts_r-medium  (tts-models)
  sherpa-onnx-whisper-small           (asr-models)
Usage: consent_bench.py MODELS_DIR [SAMPLES] [SEED]
"""
import random
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np
import sherpa_onnx
from piper import PiperVoice, SynthesisConfig

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import consent, phrases  # noqa: E402

AFTER = ("Hello, this is me talking to my family. "
         "I hope you are all doing well and having a good day.")


def main(models: str, total: int = 150, seed: int = 1) -> None:
    base = Path(models)
    voice = PiperVoice.load(str(base / "vits-piper-en_US-libritts_r-medium"
                                / "en_US-libritts_r-medium.onnx"))
    w = base / "sherpa-onnx-whisper-small"
    recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
        encoder=str(w / "small-encoder.int8.onnx"),
        decoder=str(w / "small-decoder.int8.onnx"),
        tokens=str(w / "small-tokens.txt"), language="en", task="transcribe")
    rng = random.Random(seed)
    tally = {True: [0, 0], False: [0, 0]}  # honest: [errors, total]
    with tempfile.TemporaryDirectory() as work:
        for i, speaker in enumerate(rng.sample(range(904), total)):
            phrase = phrases.new_phrase()
            honest = i < total * 0.6
            if honest:
                text = f"{phrase}. {AFTER}"
            elif i < total * 0.8:
                text = f"{phrases.new_phrase()}. {AFTER}"
            else:
                text = AFTER
            chunks = list(voice.synthesize(text, SynthesisConfig(
                speaker_id=speaker, length_scale=rng.uniform(0.85, 1.15))))
            audio = np.concatenate([c.audio_float_array for c in chunks])
            if i % 3 == 1:  # 10 dB noise
                noise = np.random.default_rng(i).normal(0, 1, len(audio))
                audio = audio + noise * np.sqrt(np.mean(audio ** 2) / 10)
            path = Path(work) / f"{i}.wav"
            with wave.open(str(path), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(chunks[0].sample_rate)
                out.writeframes((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
            if i % 3 == 2:  # low-bitrate AAC
                packed = path.with_suffix(".m4a")
                subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-c:a", "aac",
                                "-b:a", "24k", str(packed)], check=True)
                path = packed
            raw = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(path), "-t", "30", "-f", "f32le",
                 "-ac", "1", "-ar", "16000", "-"], capture_output=True, check=True).stdout
            stream = recognizer.create_stream()
            stream.set_option("max_tokens_per_second", "20")
            stream.accept_waveform(16000, np.frombuffer(raw, dtype="<f4"))
            recognizer.decode_stream(stream)
            matched, _ = consent.match(phrase, stream.result.text)
            tally[honest][0] += matched != honest
            tally[honest][1] += 1
    print("false rejects %d/%d" % tuple(tally[True]))
    print("false accepts %d/%d" % tuple(tally[False]))


if __name__ == "__main__":
    main(sys.argv[1], *map(int, sys.argv[2:4]))
