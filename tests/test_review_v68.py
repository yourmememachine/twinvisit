"""Audio mark, consent words, model loading, any-language and prefetch."""
import json, re, shutil, subprocess
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app import asr_worker, audio_mark, consent, db, languages, main, prefetch, voice

FF = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("TWINVISIT_AUDIO_WATERMARK", "1")
    db.init_db()
    return tmp_path


def noise(path, seconds=3):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"anoisesrc=d={seconds}:c=pink:a=0.3:seed=1", "-ar", "22050",
                    "-ac", "1", str(path)], check=True)


@FF
def test_mark_survives_aac_and_needs_the_key(data, monkeypatch):
    src = data / "a.wav"; noise(src)
    assert audio_mark.score(src) < audio_mark.THRESHOLD
    audio_mark.embed(src)
    out = data / "a.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(src), "-c:a", "aac",
                    "-b:a", "64k", str(out)], check=True)
    assert audio_mark.score(out) > audio_mark.THRESHOLD
    monkeypatch.setenv("TWINVISIT_AUDIO_MARK_KEY", "someone-else")
    assert audio_mark.score(out) < audio_mark.THRESHOLD


def test_unmarkable_speech_still_serves(data, monkeypatch):
    # v69: marking failure never silences Maya, but a real person's
    # clone is never served unmarked.
    def fail(path):
        raise RuntimeError("no mark")
    monkeypatch.setattr(audio_mark, "embed", fail)
    monkeypatch.setattr(voice, "_transcode_aac", lambda p: None)
    voice._marked_wav(0, "a" * 32, lambda p: p.write_bytes(b"x" * 100))
    assert list(voice.cache_dir().glob("clone0-*"))
    with pytest.raises(RuntimeError):
        voice._marked_wav(1, "b" * 32, lambda p: p.write_bytes(b"x" * 100))
    assert not list(voice.cache_dir().glob("clone1-*"))


@pytest.mark.parametrize("heard,ok", [
    ("Amber river 42 sings quiet", True),
    ("uh amber river forty two sings quiet thanks", True),
    ("amber river sings quiet", False),           # number missing
    ("amber river 41 sings quiet", False),
    ("hello there how are you today", False),
])
def test_consent_words(heard, ok):
    assert consent.match("amber river 42 sings quiet", heard)[0] is ok


def test_consent_check_without_recognizer_is_unchecked(monkeypatch):
    def down(*a, **k):
        raise FileNotFoundError("no venv")
    monkeypatch.setattr(consent.asr, "transcribe", down)
    assert consent.check(b"x", "amber river 42 sings quiet") == ("unchecked", None)


def test_guided_recording_asks_for_the_phrase():
    js = Path("static/app.js").read_text()
    assert "gt.read[0].split(/[“«„「]/)[0] + \"“\" + state.draft.consent_phrase" in js


def test_models_load_without_arbitrary_pickle():
    for path in Path("app").rglob("*.py"):
        text = path.read_text()
        assert "weights_only=False" not in text, path
        for line in text.splitlines():
            if "torch.load(" in line and "weights_only" not in line:
                assert line.rstrip().endswith(("(", ",")), (path, line)


class _Info:
    def __init__(self, language, probability):
        self.language, self.language_probability = language, probability


@pytest.mark.parametrize("probability,calls", [(0.95, [None]), (0.2, [None, "en"])])
def test_recognizer_detects_before_using_the_picker(monkeypatch, probability, calls):
    seen = []

    class Model:
        def transcribe(self, path, language=None, **kw):
            seen.append(language)
            return iter([]), _Info(language or "ta", probability)
    monkeypatch.setattr(asr_worker, "model", lambda: Model())
    asr_worker.transcribe("x", "en-US")
    assert seen == calls


@pytest.mark.parametrize("text,code", [
    ("வணக்கம்", "ta-IN"), ("నమస్కారం", "te-IN"), ("مرحبا", "ar-SA"),
    ("こんにちは", "ja-JP"), ("안녕하세요", "ko-KR"), ("Привет", "ru-RU"),
    ("नमस्ते", "hi-IN"), ("ನಮಸ್ಕಾರ", "kn-IN"), ("নমস্কার", "bn-IN"),
])
def test_scripts_resolve(text, code):
    assert languages.resolve(text) == code


@pytest.mark.parametrize("lang", [
    "es-ES", "zh-TW", "hi-IN", "te-IN", "ta-IN", "pa-IN", "ur-PK", "mr-IN", "gu-IN", "kn-IN",
    "ml-IN", "bn-IN", "fr-FR", "de-DE", "it-IT", "pt-PT", "nl-NL", "pl-PL",
    "tr-TR", "id-ID", "ar-SA", "ru-RU", "zh-CN", "ja-JP", "ko-KR"])
def test_instant_reply_is_not_english_for_other_languages(data, lang):
    r = TestClient(main.app).post("/api/demo/chat", json={"question": "hello", "spoken_language": lang},
                                  headers={"x-demo-token": "t" * 24})
    assert r.status_code == 200
    body = r.json()
    assert body["language"] == lang, body
    assert not languages.looks_english(body["answer"]), body


SENTENCES = [
    "I am so happy to see you again, tell me about your whole day.",
    "It costs 3.5 dollars, which is honestly quite a lot for that.",
    "Wow! That is amazing.", "Well… I miss you.", "No punctuation at all here",
    "こんにちは。元気ですか。", "मैं ठीक हूँ। आप कैसे हैं?", "Sorry to hear that; rest now.",
]


@pytest.mark.skipif(not shutil.which("node"), reason="node")
def test_server_prefetch_matches_the_page():
    js = Path("static/app.js").read_text()

    def grab(start, end):
        a = js.index(start)
        return js[a:js.index(end, a) + len(end)]
    code = "\n".join([grab("const EMO_WORDS = [", "\n];"),
                      *[grab(f"function {n}(", "\n}") for n in
                        ("emotionFor", "splitSentences", "splitClauses")]])
    code += ("\nconsole.log(JSON.stringify(" + json.dumps(SENTENCES) +
             ".map(t => { const c = splitClauses(splitSentences(t)[0])[0].trim();"
             " return [c, emotionFor(c)]; })));")
    page = json.loads(subprocess.run(["node", "-e", code], capture_output=True,
                                     text=True, check=True).stdout)
    server = [[prefetch.first_clause(t), prefetch.emotion_for(prefetch.first_clause(t))]
              for t in SENTENCES]
    assert server == page


def test_consent_mode_typo_never_enforces(monkeypatch):
    # v69: a typo stops startup instead of silently choosing a policy.
    monkeypatch.setenv("TWINVISIT_CONSENT_CHECK", "enforc")
    with pytest.raises(RuntimeError):
        consent.mode()


def test_maya_voice_language_gate():
    assert voice.request_demo_voice("hello", lang="ta-IN")["status"] == "unavailable"
    js = Path("static/app.js").read_text()
    assert "voiceForLanguage(lang)" in js
    assert 'greetByLang[mem.language] ? mem.language : "en-US"' in js


def test_shell_v68_pinned():
    assert main.SHELL_VERSION == 69
