"""Expression / viseme bank cut from the owner's own enrollment video.

No generative model touches the face: every bank frame is a real
frame of the owner, centre-cropped square (the guided capture keeps
the face centred, 40-70% of frame) and scaled to 512x512. The
watermark burned into the recording stays in every frame.

Selection, with only ffmpeg + numpy (no new heavy dependency):
- candidates at 4 fps; sharpness = gradient energy, brightness gate
- neutral: sharpest low-motion frame in the opening window
- expressions: sharpest frame inside each guided-prompt window
  (the timeline is known because we scripted the prompts)
- blink: frame whose eye band differs most from neutral
- visemes: ~24 frames farthest-point sampled on mouth-region
  features from the read-aloud window, so mouth shapes are diverse
Manifest records masks (normalised) for mouth / eyes / face so the
call-screen compositor can blend real patches.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import numpy as np

EXPRESSIONS = ("smile", "happy", "surprised", "sad", "thinking", "stern")
# Guided timeline (seconds): neutral 0-2, read 2-32, then one
# expression prompt every 4s in this fixed server-known order.
# The UI shuffles display order for liveness but reports the order
# it used; windows here are the fallback for older recordings.
DEFAULT_WINDOWS = {
    "neutral": (0.0, 8.0),
    "read": (2.0, 32.0),
    "smile": (32.0, 36.0),
    "happy": (36.0, 40.0),
    "surprised": (40.0, 44.0),
    "sad": (44.0, 48.0),
    "thinking": (48.0, 52.0),
    "stern": (52.0, 56.0),
    "blink": (56.0, 60.0),
}
NAME_OK = re.compile(
    r"^(neutral|smile|happy|surprised|sad|thinking|stern|blink|viseme-(?:[01]\d|2[0-3]))\.jpg$")

MASKS = {
    # normalised to the 512 square; guided framing puts eyes ~0.38,
    # mouth ~0.62. Feathered client-side.
    "mouth": {"x": 0.34, "y": 0.52, "w": 0.32, "h": 0.20},
    "eyes": {"x": 0.24, "y": 0.30, "w": 0.52, "h": 0.20},
    "face": {"x": 0.16, "y": 0.06, "w": 0.68, "h": 0.84},
}


def bank_dir(clone_folder: Path) -> Path:
    return Path(clone_folder) / "face-bank"


def has_bank(clone_folder: Path) -> bool:
    return (bank_dir(clone_folder) / "manifest.json").exists()


def _probe_duration(video: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, timeout=30)
    try:
        return float(out.stdout.strip())
    except ValueError:
        return 0.0


def _candidates(video: Path, work: Path, fps: int = 4) -> list[Path]:
    work.mkdir(parents=True, exist_ok=True)
    # Centre square crop then 512: works for landscape or portrait.
    vf = (f"fps={fps},crop='min(iw,ih)':'min(iw,ih)',scale=512:512")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vf", vf,
         "-q:v", "3", str(work / "cand-%04d.jpg")],
        check=True, timeout=300)
    return sorted(work.glob("cand-*.jpg"))


def _gray_features(video: Path, fps: int = 4) -> np.ndarray:
    """64x64 grayscale per candidate frame, same crop as _candidates."""
    vf = (f"fps={fps},crop='min(iw,ih)':'min(iw,ih)',scale=64:64")
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(video), "-vf", vf,
         "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True, timeout=300)
    raw = np.frombuffer(proc.stdout, dtype=np.uint8)
    n = raw.size // (64 * 64)
    return raw[: n * 64 * 64].reshape(n, 64, 64).astype(np.float32)


_SLOTS = threading.Semaphore(1)  # one ffmpeg build at a time


def build_bank(video: Path, clone_folder: Path,
               windows: dict | None = None) -> dict | None:
    """Build in a private staging folder, then swap it into place."""
    video, clone_folder = Path(video), Path(clone_folder)
    if not video.exists() or shutil.which("ffmpeg") is None:
        return None
    clone_folder.mkdir(parents=True, exist_ok=True)
    with _SLOTS:
        stage = Path(tempfile.mkdtemp(prefix=".bank-", dir=clone_folder))
        try:
            manifest = _build(video, stage, windows)
            if manifest is None:
                return None
            shutil.rmtree(bank_dir(clone_folder), ignore_errors=True)
            stage.rename(bank_dir(clone_folder))  # fails if clone deleted
            return manifest
        finally:
            shutil.rmtree(stage, ignore_errors=True)


def _build(video: Path, out: Path, windows: dict | None) -> dict | None:
    """Build (or rebuild) the bank. Returns manifest or None if the
    video is too short / too dark to yield honest frames."""
    duration = _probe_duration(video)
    if not duration:  # MediaRecorder WebM has no duration header
        duration = len(_gray_features(video)) / 4.0
    if duration < 6:
        return None
    win = dict(DEFAULT_WINDOWS)
    if windows:
        for k, v in windows.items():
            if k in win and isinstance(v, (list, tuple)) and len(v) == 2:
                win[k] = (float(v[0]), float(v[1]))
    # Older 30-35s recordings: expressions were prompted inside the
    # read (smile/nod/warm/laugh/gentle). Map windows proportionally
    # and say so in the manifest — never pretend a sad frame exists.
    legacy = duration < 45
    if legacy:
        s = duration / 35.0
        win = {
            "neutral": (0.0, 8 * s), "read": (2 * s, duration),
            "smile": (8 * s, 13 * s), "happy": (23 * s, 28 * s),
            "surprised": (13 * s, 18 * s), "sad": (28 * s, 35 * s),
            "thinking": (13 * s, 18 * s), "stern": (18 * s, 23 * s),
            "blink": (0.0, duration),
        }

    work = out / ".work"
    try:
        cands = _candidates(video, work)
        gray = _gray_features(video)
    except (subprocess.SubprocessError, OSError):
        shutil.rmtree(work, ignore_errors=True)
        return None
    n = min(len(cands), len(gray))
    if n < 16:
        shutil.rmtree(work, ignore_errors=True)
        return None
    cands, gray = cands[:n], gray[:n]
    fps = 4.0
    times = np.arange(n) / fps
    brightness = gray.mean(axis=(1, 2))
    sharp = (np.abs(np.diff(gray, axis=1)).mean(axis=(1, 2))
             + np.abs(np.diff(gray, axis=2)).mean(axis=(1, 2)))
    motion = np.zeros(n)
    motion[1:] = np.abs(np.diff(gray, axis=0)).mean(axis=(1, 2))
    usable = (brightness > 35) & (brightness < 240)
    if usable.sum() < 16:
        shutil.rmtree(work, ignore_errors=True)
        return None
    score = sharp - 0.6 * motion
    score = np.where(usable, score, -1e9)

    def best_in(window, extra=None):
        lo, hi = window
        idx = np.where((times >= lo) & (times < min(hi, duration)))[0]
        if len(idx) == 0:
            idx = np.arange(n)
        s = score[idx] if extra is None else extra[idx]
        return int(idx[int(np.argmax(s))])

    picked: dict[str, int] = {}
    picked["neutral"] = best_in(win["neutral"])
    for name in EXPRESSIONS:
        picked[name] = best_in(win[name])
    # Blink: eye band (rows ~0.30-0.44 of 64) most unlike neutral,
    # still sharp and not mid-head-turn (motion capped).
    eye = gray[:, 19:28, 14:50].reshape(n, -1)
    eye_diff = np.abs(eye - eye[picked["neutral"]]).mean(axis=1)
    frame_diff = np.abs(gray - gray[picked["neutral"]]).mean(axis=(1, 2))
    blink_score = np.where(usable & (motion < 6),
                           eye_diff - 0.8 * frame_diff + 0.05 * sharp, -1e9)
    picked["blink"] = best_in(win["blink"], extra=blink_score)

    # Visemes: farthest-point sampling on mouth-region features
    # (rows 0.52-0.74, cols 0.32-0.68 -> 14x23, downsampled 7x12).
    lo, hi = win["read"]
    align = np.abs(gray - gray[picked["neutral"]]).mean(axis=(1, 2))
    read_idx = np.where((times >= lo) & (times < min(hi, duration))
                         & usable & (motion < 8) & (align < 14))[0]
    if len(read_idx) < 24:
        read_idx = np.where((times >= lo) & (times < min(hi, duration))
                             & usable & (motion < 8))[0]
    if len(read_idx) < 24:
        read_idx = np.where(usable)[0]
    mouth = gray[:, 33:47:2, 20:44:2].reshape(n, -1)
    mouth = mouth / 255.0
    chosen = [int(read_idx[int(np.argmax(score[read_idx]))])]
    dmin = np.full(n, 1e9)
    while len(chosen) < min(24, len(read_idx)):
        d = ((mouth[read_idx] - mouth[chosen[-1]]) ** 2).mean(axis=1)
        dmin[read_idx] = np.minimum(dmin[read_idx], d)
        dmin[chosen] = -1.0
        nxt = int(read_idx[int(np.argmax(dmin[read_idx]))])
        if nxt in chosen:
            break
        chosen.append(nxt)
    # Order visemes by mouth darkness/openness proxy (darker mouth
    # interior = more open) so the client can bucket by amplitude.
    openness = [float(1.0 - gray[i, 36:44, 26:38].mean() / 255.0)
                for i in chosen]
    order = np.argsort(openness)
    chosen = [chosen[i] for i in order]
    openness = [round(openness[i], 3) for i in order]

    frames = {}
    for name, idx in picked.items():
        shutil.copyfile(cands[idx], out / f"{name}.jpg")
        frames[name] = {"file": f"{name}.jpg", "t": round(float(times[idx]), 2)}
    visemes = []
    for i, idx in enumerate(chosen):
        fname = f"viseme-{i:02d}.jpg"
        shutil.copyfile(cands[idx], out / fname)
        visemes.append({"file": fname, "t": round(float(times[idx]), 2),
                        "openness": openness[i]})
    manifest = {
        "version": 1, "size": 512, "legacy_windows": legacy,
        "duration": round(duration, 1), "frames": frames,
        "visemes": visemes, "masks": MASKS,
        "quality": {
            "brightness": round(float(brightness[picked["neutral"]]), 1),
            "sharpness": round(float(sharp[picked["neutral"]]), 2),
            "candidates": int(n),
        },
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    shutil.rmtree(work, ignore_errors=True)
    return manifest
