import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT/"static/app.js").read_text(); CSS = (ROOT/"static/style.css").read_text()

def test_shell_v113():
    assert "SHELL_VERSION = 117" in (ROOT/"app/main.py").read_text()
    assert "SHELL_VERSION = 117" in JS
    assert "twinvisit-shell-v117" in (ROOT/"static/sw.js").read_text()

def test_predecode_and_lead_offset():
    # levels decode in parallel with play start, not after onplaying
    assert "prepareMouthLevels(bytes)" in JS
    assert "startElementMouth(bytes, audio, mouthLevelsReady)" in JS
    assert "LIP_LEAD_S = 0.07" in JS
    assert "audio.currentTime || 0) + LIP_LEAD_S" in JS
    assert "createMediaElementSource" not in JS  # iOS-safe, no routing

def test_no_fake_rhythm_and_fine_levels():
    assert "pre-decode rhythm" not in JS
    assert "Math.floor(t / 0.14)" not in JS      # square-wave fallback gone
    assert "LIP_BIN_S = 0.01" in JS              # 10ms bins
    assert "0.92" in JS                          # percentile normalise
    assert "mouthLevelAt(levels, t)" in JS       # interpolated sampling

def test_mask_on_mouth_continuous_opacity():
    v113 = CSS[CSS.index("v113 lip sync"):]
    assert "ellipse 62% 12% at 50% 52%" in v113  # measured mouth centre
    assert "at 50% 63%" not in v113
    assert "min(1, calc(var(--mouth-level, 0) * 1.35))" in v113
    assert "transition: opacity .03s linear" in v113
    assert "rotate(" not in v113 and "@keyframes" not in v113
