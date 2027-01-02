"""Owner bug 2026-12-21: Maya/clone repeating same news answer.

News only when explicitly asked; ordinary questions reach the
brain with conversation context; answer+voice language follows
the asked language (te/hi/es/fr/zh distinct)."""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    from app import db, mailer, ratelimit
    ratelimit.reset(); mailer.outbox.clear(); db.init_db()
    from app.main import app
    with TestClient(app) as c:
        yield c


def test_news_only_when_explicitly_asked():
    from app import brain
    for q in ("How are you today?", "What is happening with you?",
              "Tell me about cricket", "What game should I play?",
              "How do I cook rice?", "Why is the sky blue?",
              "What is the latest movie?", "Give me advice for a job",
              "What happened yesterday in my life?",
              "Tell me a story about a cat", "bitcoin",
              "Who won the game we played?"):
        assert not brain.is_news_question(q), q
    for q in ("What is in the news today?", "Latest news please",
              "Tell me today's headlines",
              "What happened in the election today?",
              "What is happening in the world?",
              "వార్తలు చెప్పు", "आज का समाचार बताओ",
              "Dime las noticias", "Quelles sont les nouvelles ?",
              "告诉我新闻"):
        assert brain.is_news_question(q), q


def test_crypto_price_only_with_price_intent():
    from app import brain
    assert brain.topic_answer("Tell me a story about bitcoin") is None


QUESTIONS = [
    "How are you today?", "What is happening with you?",
    "Tell me about cricket", "What game should I play?",
    "How do I cook rice?", "Why is the sky blue?",
    "What is the latest movie?", "Give me advice for a job",
    "What happened yesterday in my life?",
    "Tell me a story about a cat",
]


def test_ten_questions_distinct_no_headlines(client, monkeypatch):
    from app import brain
    seen = []

    def fake(name, memories, question, history=None, summary="",
              demo=False, **kw):
        seen.append((question, list(history or []),
                     kw.get("reply_language")))
        return f"Answer about: {question}"

    monkeypatch.setattr(brain, "answer", fake)
    monkeypatch.setattr(brain, "configured", lambda: True)
    monkeypatch.setattr(
        brain, "fetch_headlines",
        lambda limit=12: (_ for _ in ()).throw(
            AssertionError("headlines hijack")))
    h = {"X-Demo-Token": "hijack-token-1234567890"}
    answers, history = [], []
    for q in QUESTIONS:
        r = client.post("/api/demo/chat", headers=h, json={
            "question": q, "history": history})
        assert r.status_code == 200, r.text
        assert r.json()["source"] in ("brain", "instant")  # how-are-you is instant v57
        answers.append(r.json()["answer"])
        history += [{"role": "you", "text": q},
                    {"role": "maya", "text": r.json()["answer"]}]
    assert len(set(answers)) == 10
    # Conversation context reaches the brain on later turns.
    assert seen[-1][1] and any(QUESTIONS[3] in t for _, t in seen[-1][1])


LANG_CASES = [
    ("te-IN", "నీ పేరు ఏమిటి? నాకు ఒక కథ చెప్పు"),
    ("hi-IN", "तुम्हारा नाम क्या है? मुझे एक कहानी सुनाओ"),
    ("es-ES", "¿Cómo estás? Cuéntame una historia"),
    ("fr-FR", "Raconte-moi une histoire sur un chat"),
    ("zh-CN", "给我讲一个关于猫的故事"),
]


def test_answer_voice_language_follows_asked(client, monkeypatch):
    from app import brain, voice
    seen, voiced = [], []

    def fake(name, memories, question, history=None, summary="",
              demo=False, **kw):
        seen.append(kw.get("reply_language"))
        return f"[{kw.get('reply_language')}] distinct answer"

    monkeypatch.setattr(brain, "answer", fake)
    monkeypatch.setattr(brain, "configured", lambda: True)
    monkeypatch.setattr(
        voice, "request_demo_voice",
        lambda text, lang="en-US", **kw: voiced.append(lang))
    h = {"X-Demo-Token": "lang-token-1234567890"}
    answers = []
    for code, q in LANG_CASES:
        r = client.post("/api/demo/chat", headers=h, json={
            "question": q, "spoken_language": code})
        assert r.status_code == 200, r.text
        assert r.json()["language"] == code, (q, r.json())
        answers.append(r.json()["answer"])
    assert seen == [c for c, _ in LANG_CASES]
    assert len(set(answers)) == 5
    # Voice prewarm uses the reply language, not English.
    import time
    for _ in range(50):
        if len(voiced) >= 5:
            break
        time.sleep(0.02)
    assert voiced[-5:] == [c for c, _ in LANG_CASES]


def test_mic_language_follows_reply_in_shell():
    js = (ROOT / "static/app.js").read_text()
    # Clone mic: last reply language first, clone home only as start.
    assert "(chatState.lang = chatState.lang ||" in js
    # Demo: spoken language sent, picker+memory follow answer lang.
    assert "spoken_language: lang" in js
    assert "demoMemory.language = answerLang" in js
    assert "history: demoHistory.slice(-12)" in js
    assert "SHELL_VERSION = 142" in js
    assert "twinvisit-shell-v142" in (ROOT / "static/sw.js").read_text()


def test_composer_clears_after_send_all_layouts():
    js = (ROOT / "static/app.js").read_text()
    # Unconditional clear (typed + mic + chip), Maya and clone.
    assert 'forceClearInput("chat-text"); // clear box after send' in js
    assert 'forceClearInput("demo-text"); // clear box after send' in js
    assert 'forceClearInput("ask-text"); // clear box after send' in js
    assert 'if (textOverride === undefined) $("chat-text")' not in js
    assert 'if (textOverride === undefined) $("demo-text")' not in js
