"""Instant device-voice fallback: the slow local cloned voice must
never delay (and on iOS silently kill) the spoken reply."""
from pathlib import Path

APP_JS = (Path(__file__).resolve().parent.parent / "static" / "app.js").read_text()


def test_f5_local_falls_back_instantly():
    fn = APP_JS.split("async function speakSentenceCloned")[1].split("function pollClonedVoiceNote")[0]
    assert 'job.provider === "f5-local"' in fn
    # Instant return happens BEFORE the 2.5s instant window loop.
    assert fn.index('job.provider === "f5-local"') < fn.index("const deadline")
    assert "pollClonedVoiceNote(clone, job.key, token)" in fn
    assert "setChatMode(\"speaking\")" in fn


def test_ios_unlock_robust():
    prime = APP_JS.split("function primeSpeech()")[1].split("document.addEventListener(\"visibilitychange\"")[0]
    assert "tick.volume = 0.01" in prime          # volume-0 tick can be dropped
    assert "AudioContext" in prime                # WebAudio resume + buffer
    assert "unlockedAudio" in prime               # reusable element unlock
    assert "visibilitychange" in APP_JS and "pageshow" in APP_JS
    # Cloned playback reuses the tap-unlocked element, not a fresh one.
    play = APP_JS.split("function playCloneAudio")[1].split("function clearVoiceNotePoll")[0]
    assert "unlockedAudio || new Audio()" in play


def test_watchdog_retries_once_before_hear_button():
    seg = APP_JS.split("function speakOneSegment")[1].split("async function speakCloneLine")[0]
    assert "retried" in seg and "speechSynthesis.cancel()" in seg
    assert seg.index("retry()") < seg.index("hooks.onBlocked()")


def test_status_line_never_silent():
    assert 'speaking: "Speaking…"' in APP_JS
    assert "Your cloned voice is preparing" not in APP_JS  # status must not stick on preparing
    assert "Your cloned voice is ready — tap Hear it in my voice" in APP_JS
    assert "hear-ready" in APP_JS


def test_clone_video_fullscreen():
    css = (Path(__file__).resolve().parent.parent / "static" / "style.css").read_text()
    assert "body.clone-fullscreen #chat-stage" in css
    assert "height: 100dvh" in css and "object-fit: cover" in css
    assert "clone-fullscreen" in APP_JS
    # Recording flow lands on the call screen, not Home.
    finish = APP_JS.split('$("create-finish").addEventListener')[1]
    assert 'show("chat")' in finish.split("catch")[0]
