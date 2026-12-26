"""v62 continuous phone call: exact Grok start/stop functions
for Maya + clone, ASR record loop, Listening indicator,
500ms relisten after speaking, silence retry."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "static/app.js").read_text()
CSS = (ROOT / "static/style.css").read_text()
HTML = (ROOT / "static/index.html").read_text()
SW = (ROOT / "static/sw.js").read_text()
MAIN = (ROOT / "app/main.py").read_text()


def test_shell_v62_everywhere():
    assert "SHELL_VERSION = 116" in MAIN and "SHELL_VERSION = 116" in JS
    assert "twinvisit-shell-v116" in SW
    assert "/app.js?v=109" in SW and "/style.css?v=109" in SW
    assert "/app.js?v=109" in HTML and "/style.css?v=109" in HTML
    assert "build v90" in HTML


def test_exact_grok_continuous_functions_both_screens():
    for name in ("let demoContinuous = false",
                 "let demoContinuousTimer = null",
                 "function startDemoContinuous()",
                 "function stopDemoContinuous()",
                 "let chatContinuous = false",
                 "let chatContinuousTimer = null",
                 "function startChatContinuous()",
                 "function stopChatContinuous()",
                 "function continuousLoop(which)"):
        assert name in JS, name
    # Talk toggles Talk<->Stop on both screens
    assert "if (demoContinuous) { stopDemoContinuous(); return; }" in JS
    assert "if (chatContinuous) { stopChatContinuous(); return; }" in JS
    assert 'on ? "Stop" : "Talk"' in JS
    assert 'btn.setAttribute("aria-pressed"' in JS


def test_asr_record_loop_when_recognition_unavailable():
    # Loop goes through listenOnce, which routes no-recognition /
    # refused recognition to recording + server ASR. It must NOT
    # dead-end at the composer like Grok's original snippet.
    loop = JS[JS.index("function continuousLoop"):JS.index("function startContinuous")]
    assert "listenOnce({" in loop
    assert "openDemoComposer" not in loop
    assert "recordingFirstWanted()" in JS
    assert "listenByRecording(opts)" in JS
    assert '"/api/transcribe"' in JS


def test_relisten_500ms_and_silence_retry():
    assert "delay === undefined ? 500 : delay" in JS
    assert 'scheduleRelisten("demo", 500)' in JS
    assert 'scheduleRelisten("chat", 500)' in JS
    assert "stops ONLY on Stop/End" in JS
    assert "noSpeechStreak < 2" not in JS  # v107: silence never stops
    assert "scheduleRelisten(which, blocked ? 5000 : 800)" in JS
    # never listen while speaking/thinking/playing (echo guard)
    assert 'st.mode === "speaking" || st.mode === "thinking"' in JS
    assert "!audio.paused && !audio.ended" in JS
    # one active listen turn; onDone-before-onSend cannot double-listen
    assert "if (st.recognition) return; // one active listen turn only" in JS
    assert "sent = true" in JS


def test_listening_indicator_and_stop_state():
    assert 'listening: "Listening…"' in JS
    assert 'stage.classList.toggle("continuous", on)' in JS
    assert ".talk-stage.continuous.listening" in CSS
    assert "#demo-talk.continuous-on" in CSS
    assert "#chat-talk.continuous-on" in CSS
    # indicator only: no avatar transform in the v62 block
    block = CSS[CSS.index("v62 continuous phone call"):CSS.index("v70 mirror-arch")]
    assert "transform" not in block


def test_grok_optional_polish_provider_voice_ready_facebank_log():
    assert "noteVoiceProvider(job.provider)" in JS
    assert "voice ready ✓ provider:" in JS
    assert 'face bank build ok' in MAIN
    assert 'face bank build failed' in MAIN
