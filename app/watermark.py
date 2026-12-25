"""Server-side watermark: the client's canvas mark cannot be trusted."""
import os
import subprocess
import threading
from pathlib import Path

_SLOTS = threading.Semaphore(1)
_VF = ("scale='min(720,iw)':-2,"
       "drawtext=text='TwinVisit AI':fontcolor=white@0.85:fontsize=h/18:"
       "box=1:boxcolor=black@0.5:x=w-tw-12:y=h-th-12,"
       # centre mark: cropping the corner no longer removes it
       "drawtext=text='TwinVisit':fontcolor=white@0.22:fontsize=h/8:"
       "x=(w-tw)/2:y=(h-th)/2")


def enabled() -> bool:
    return os.environ.get("TWINVISIT_SERVER_WATERMARK", "1") != "0"


def burn(src: Path, dst: Path) -> bool:
    with _SLOTS:
        try:
            done = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-t", "90",
                 "-vf", _VF, "-c:v", "libx264", "-preset", "veryfast",
                 "-pix_fmt", "yuv420p", "-c:a", "aac",
                 "-movflags", "+faststart", "-f", "mp4", str(dst)],
                timeout=240, capture_output=True)
        except (OSError, subprocess.TimeoutExpired):
            return False
    return done.returncode == 0 and dst.exists() and dst.stat().st_size > 0
