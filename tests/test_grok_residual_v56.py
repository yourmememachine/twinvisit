"""Grok v55 residual fixes (shell v56).

forceClearInput, CRITICAL language prompt, tightened news phrases,
face-bank renderer restart on cached bank, strengthened in-app
detection. Grok's primeSpeech replacement is REJECTED: it resets
the unlocked element's src on every call, re-locking iOS async
playback (the v52 never-reset fix)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
SW = (ROOT / "static" / "sw.js").read_text()
MAIN = (ROOT / "app" / "main.py").read_text()
BRAIN = (ROOT / "app" / "brain.py").read_text()


def test_shell_v58_everywhere():
    assert "SHELL_VERSION = 58" in MAIN and "SHELL_VERSION = 58" in JS
    assert "twinvisit-shell-v58" in SW
    assert "/app.js?v=58" in SW and "/style.css?v=58" in SW
    html = (ROOT / "static" / "index.html").read_text()
    assert "/app.js?v=58" in html and "/style.css?v=58" in html


def test_force_clear_input_all_send_paths():
    assert "function forceClearInput(id)" in JS
    assert 'el.dispatchEvent(new Event("input", { bubbles: true }))' in JS
    for box in ("chat-text", "demo-text", "ask-text"):
        assert f'forceClearInput("{box}")' in JS


def test_news_phrases_tightened():
    from app import brain
    # Ordinary / broad-trigger questions: never news.
    for q in ("What happened today?", "What is the latest in Canada?",
              "Tell me about the government today",
              "What happened with the war movie?",
              "news", "hi news",
              "What is happening with you today?"):
        assert not brain.is_news_question(q), q
    # Explicit asks still news, incl. world/election context.
    for q in ("What is in the news today?",
              "What happened in the election?",
              "What is happening around the world?",
              "What happened in the world today?",
              "వార్తలు చెప్పు", "告诉我新闻"):
        assert brain.is_news_question(q), q


def test_critical_language_prompt():
    assert "CRITICAL: Reply ONLY in" in BRAIN
    assert "entire reply must be in" in BRAIN
    assert "If you answer in English you fail" in BRAIN
    # Demo local-brain prompt carries it too.
    assert BRAIN.count("CRITICAL") >= 2


def test_facebank_renderer_starts_on_cached_bank():
    cached = JS.split("if (faceBank && faceBank.cloneId === clone.id)")[1]
    assert "startPortraitRenderer()" in cached.split("}")[0]
    # And after a fresh bank load.
    assert JS.count("startPortraitRenderer();") >= 3


def test_inapp_browser_strengthened_real_safari_safe():
    assert "IN_APP_TOKENS" in JS
    for tok in ("FB_IAB", "GSA\\/", "Messenger", "KakaoTalk"):
        assert tok in JS
    # Real Safari guard stays first; standalone PWA exempt;
    # iPad desktop-mode UA covered.
    body = JS.split("function inAppBrowser()")[1].split("\n}")[0]
    assert "navigator.standalone" in body
    assert "realSafari()" in body
    assert "maxTouchPoints" in body


def test_prime_speech_never_reset_regression_rejected():
    prime = JS.split("function primeSpeech()")[1].split("\n}")[0]
    # v52 fix pinned: already-unlocked / currently-playing element
    # is never touched; no async Grok-style replacement.
    assert "if (audioUnlocked) return true;" in prime
    assert "never touch it" in prime
    assert "async function primeSpeech" not in JS
