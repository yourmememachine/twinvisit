"""Grok remaining + code patch, valid parts only (v53).
Rejected: speechSynthesis-primary speakCloneLine regression and
resetting the tap-unlocked audio element's src (re-locks iOS)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
HTML = (ROOT / "static" / "index.html").read_text()
MAIN = (ROOT / "app" / "main.py").read_text()
VOICE = (ROOT / "app" / "voice.py").read_text()
README = (ROOT / "README.md").read_text()

def test_no_device_voice_for_now_copy():
    for text in (HTML, README):
        assert "device voice for now" not in text
        assert "not your own cloned voice yet" not in text
        assert "not your cloned voice yet" not in text
    assert "own cloned voice" in HTML

def test_rms_mic_meter_before_record():
    assert 'id="mic-meter"' in HTML and 'id="mic-meter-fill"' in HTML
    assert "function startMicMeter(stream)" in JS
    assert "Math.sqrt(sum / (data.length / 4))" in JS  # RMS
    # started on preview, before countdown/recording
    assert JS.index("startMicMeter(consentStream)") < JS.index('for (const n of ["3", "2", "1"])')

def test_creation_errors_have_next_action():
    assert "function createNextAction(message)" in JS
    assert "createNextAction(e.message)" in JS
    assert "Next: tap Record again" in MAIN

def test_face_bank_reliably_used():
    assert "async function ensureFaceBank(clone)" in JS
    assert "attempt < 20" in JS  # polls while bank builds
    assert "Promise.all" in JS  # parallel frame load
    assert "function drawStillTwin(ctx, w, h, level)" in JS
    assert "drawStillTwin(ctx, bw, bh, lvl)" in JS  # bank without video frames
    assert "def ensure_face_bank(video, folder, windows=None, force=False)" in MAIN
    assert "_FACEBANK_INFLIGHT" in MAIN  # one deduped build thread

def test_prime_and_speak_with_clone_no_regression():
    assert "async function speakWithClone(" in JS
    assert "await speakWithClone(sentence, clone, language, token, current)" in JS
    # unlocked element never reset (v52 fix preserved)
    assert 'removeAttribute("src")' not in JS.split("function stopCloneAudio")[1].split("function playCloneAudio")[0].replace(
        'Never removeAttribute("src")', "")
    assert "function playCloneAudio(bytes, which, opts)" in JS

def test_health_worker_liveness_restart():
    assert "def worker_status()" in VOICE
    assert "def ensure_worker_async()" in VOICE
    assert "restart-throttled" in VOICE
    assert "voice.ensure_worker_async()" in MAIN

def test_load_smoke_script():
    script = (ROOT / "scripts" / "load_smoke.py").read_text()
    assert "ThreadPoolExecutor" in script and "p95" in script

def test_shell_v60():
    assert "SHELL_VERSION = 137" in MAIN and "SHELL_VERSION = 137" in JS
    assert "twinvisit-shell-v137" in (ROOT / "static" / "sw.js").read_text()
