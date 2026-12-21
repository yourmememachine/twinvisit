"""Cloned voice is the voice on the call (owner order): the fast
local clone generates each sentence server-side and the call
screen plays the audio file. Device speech is only a labelled
backup when the clone route fails."""
from pathlib import Path

from app import voice

ROOT = Path(__file__).resolve().parent.parent
APP_JS = (ROOT / "static" / "app.js").read_text()
STYLE = (ROOT / "static" / "style.css").read_text()


def test_clone_fast_provider_selected(monkeypatch):
    for var in ("ELEVENLABS_API_KEY", "TWINVISIT_ELEVENLABS_VOICE_ID",
                "CARTESIA_API_KEY", "TWINVISIT_CARTESIA_VOICE_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TWINVISIT_CLONE_FAST", "1")
    monkeypatch.setenv("TWINVISIT_F5_TTS", "1")
    assert voice.provider() == "clone-fast"  # fast clone beats slow F5


def test_cache_key_includes_language_and_sample(monkeypatch):
    monkeypatch.setenv("TWINVISIT_CLONE_FAST", "1")
    a = voice.cache_key(1, "Hello.", "sample-a", "", "en-US")
    b = voice.cache_key(1, "Hello.", "sample-a", "", "hi-IN")
    c = voice.cache_key(1, "Hello.", "sample-b", "", "en-US")
    assert len({a, b, c}) == 3


def test_cloned_voice_primary_frontend():
    fn = APP_JS.split("async function speakSentenceCloned")[1] \
        .split("/* One poll at a time")[0]
    assert "fetchClonedSentence" in fn
    assert 'playCloneAudio(bytes, "chat")' in fn
    # No instant device-voice shortcut around the clone any more.
    assert 'job.provider === "f5-local"' not in APP_JS
    assert "Speaking in backup voice" in APP_JS  # fallback is labelled
    assert "prefetched" in APP_JS  # next sentence generates while playing


def test_amplitude_mouth_sync():
    assert "--mouth-level" in APP_JS and "--mouth-level" in STYLE
    assert "mouth-open" in STYLE
    # No WebAudio routing of voice at all: plain element only.
    assert "createMediaElementSource" not in APP_JS
    assert "createMediaStreamDestination" not in APP_JS


def test_keyboard_viewport_fix():
    assert "visualViewport" in APP_JS and "--kb" in APP_JS
    assert "var(--kb" in STYLE
    assert "body.kb-open #bottom-nav" in STYLE


def test_ios_unlock_robust():
    prime = APP_JS.split("function primeSpeech()")[1] \
        .split('document.addEventListener("visibilitychange"')[0]
    assert "unlockedAudio" in prime
    assert "audioUnlocked" in prime
    assert "createMediaStreamDestination" not in prime
    assert "visibilitychange" in APP_JS and "pageshow" in APP_JS
    play = APP_JS.split("function playCloneAudio")[1] \
        .split("/* Mouth sync")[0]
    assert "unlockedAudio || new Audio()" in play


def test_status_line_never_silent():
    assert 'speaking: "Speaking…"' in APP_JS
    assert "Your cloned voice is preparing" not in APP_JS


def test_ios_unlock_clip_is_csp_safe_blob():
    # CSP media-src allows blob: but blocks data: — a data: unlock
    # clip never plays on iPhone Safari, so the element never
    # unlocks and the cloned voice is silently refused later.
    assert "data:audio" not in APP_JS
    assert "silentClip()" in APP_JS
    assert "URL.createObjectURL(new Blob" in APP_JS


def test_voice_request_fires_before_thinking_pause():
    speak = APP_JS.split("async function chatSpeakReply")[1] \
        .split("function interruptChat")[0]
    assert speak.index("fetchClonedSentence(sentences[0]") < \
        speak.index("await chatSleep(pause - elapsed)")


def test_stage_tap_while_thinking_cannot_kill_reply():
    interrupt = APP_JS.split("function interruptChat")[1] \
        .split("async function resumeTalk")[0]
    assert 'chatState.mode === "thinking"' in interrupt
    assert "interruptChat(false, true)" in APP_JS  # mic forces


def test_play_rejection_offers_tap_to_hear():
    play = APP_JS.split("function playCloneAudio")[1] \
        .split("/* Mouth sync")[0]
    assert "played.catch" in play
    assert "Tap to hear your clone's voice" in play
    assert "Tap to hear Maya's voice" in play
    assert "hearBytes[which] = bytes" in play
    assert "audio.load()" not in play


def test_plain_element_aac_is_the_voice_route():
    # v40 lesson: WebAudio stream routing reported "playing" while
    # silent on iPhone. Voice = server AAC blob on the tap-unlocked
    # plain <audio> element; play() fires synchronously in the tap;
    # success requires the real "playing" event.
    play = APP_JS.split("function playCloneAudio")[1] \
        .split("/* Mouth sync")[0]
    assert "decodeAudioData" not in play
    assert "createBufferSource" not in play
    assert "unlockedAudio || new Audio()" in play
    assert 'new Blob([bytes], { type: "audio/mp4" })' in play
    assert "audio.onplaying" in play and "no-playing-event" in play
    assert "hearBytes[which] = bytes" in play  # tap-to-hear kept
    assert "async function playCloneAudio" not in APP_JS
