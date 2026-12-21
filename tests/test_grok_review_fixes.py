"""Valid Grok-review fixes only (v50): Safari recorder, blob guard,
language fallback, client error reporting. SpeechSynthesis-primary
and MediaPipe-dancing claims rejected: server voice is primary,
pose dots are user-side mirror only, avatar motion zeroed v36."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
MAIN = (ROOT / "app" / "main.py").read_text()

def test_safari_recorder_no_timeslice():
    assert "function startRecorder(rec)" in JS
    assert "if (safariLike) rec.start(); else rec.start(1000);" in JS
    assert "rec.start(1000);\n  sampleRecorder" not in JS
    assert "startRecorder(rec);" in JS and "startRecorder(sampleRecorder);" in JS

def test_blob_size_guard():
    assert "MIN_RECORDING_BYTES = 8000" in JS
    assert JS.count("MIN_RECORDING_BYTES") >= 6

def test_language_fallback_not_english_first():
    assert "language || clone.language" in JS
    assert "lang || demoMemory.language" in JS

def test_client_error_reporting_capped_non_pii():
    assert "function reportError(feature, err)" in JS
    assert "_errReports >= 5" in JS
    assert '"/api/client-error"' in JS and '"/api/client-error"' in MAIN
    assert "client_error_ip" in MAIN

def test_buttons_finally_reenable():
    # create + auth already re-enable in finally (audit result)
    assert JS.count("finally {") >= 2
    create = JS[JS.index('create-finish").addEventListener'):]
    assert "createSubmitting = false;" in create[:6000]
