from pathlib import Path

from app import brain

ROOT = Path(__file__).parent.parent
JS = (ROOT / "static/app.js").read_text()
MAIN = (ROOT / "app/main.py").read_text()
SW = (ROOT / "static/sw.js").read_text()
HTML = (ROOT / "static/index.html").read_text()


def test_shell_v60_everywhere():
    assert "SHELL_VERSION = 100" in MAIN and "SHELL_VERSION = 100" in JS
    assert "twinvisit-shell-v100" in SW
    assert "/app.js?v=100" in SW and "/style.css?v=100" in SW
    assert "/app.js?v=100" in HTML and "/style.css?v=100" in HTML


def test_maya_prompt_any_topic_in_asked_language():
    prompt = brain._persona_prompt(
        "Maya", [], [], demo=True, reply_language="te-IN")
    assert "CRITICAL: You are Maya, a friendly demo twin" in prompt
    assert "Telugu, written in Telugu script" in prompt and "(te-IN)" in prompt
    assert "Answer any topic: science, personal, news, prices, " \
           "advice, slang" in prompt
    assert "Never switch to English unless they used English" in prompt
    assert "same news summary unless they explicitly asked" in prompt


def test_demo_reply_is_fallback_only_no_scripted_memories():
    assert "DEMO_MEMORIES" not in JS
    assert "DEMO_FALLBACKS" not in JS
    assert "Absolute last fallback ONLY" in JS
    assert "I can answer any question in your language" in JS
    # Server answer first; scripted path only when it is missing.
    assert "const finalAnswer = answer || demoReply(text, answerLang);" in JS


def test_answer_lang_forced_from_server_then_asked():
    assert ("answerLang = out.language || lang || "
            "detectLanguage(text)") in JS
    assert "demoMemory.language = answerLang" in JS
    assert "demoSpeakReply(finalAnswer, Date.now(), answerLang, !!answer)" in JS


def test_demo_chat_distinct_languages(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_LOCAL_BRAIN", "0")
    from fastapi.testclient import TestClient
    from app import db, ratelimit
    ratelimit.reset()
    db.init_db()
    from app.main import app
    h = {"X-Demo-Token": "testtoken1234567890"}
    cases = [
        ("speak in telugu", "en-US", "te-IN", "\u0c00"),
        ("hindi mein baat karo", "en-US", "hi-IN", "\u0900"),
        ("hello", "en-US", "en-US", None),
    ]
    with TestClient(app) as c:
        answers = []
        for q, spoken, lang, script in cases:
            out = c.post("/api/demo/chat", headers=h, json={
                "question": q, "spoken_language": spoken}).json()
            assert out["language"] == lang, out
            assert out["answer"] and out["answer"].strip(), out
            if script:
                assert any(script <= ch <= chr(ord(script) + 0x7f)
                           for ch in out["answer"]), out
            answers.append(out["answer"])
        assert len(set(answers)) == 3


def test_live_garble_rejected():
    assert not brain._usable_reply(
        "ఇది నినా మేము కేస్టానించి కాలించాలి.ఈ ఇంద", "te-IN", strict=True)
    assert not brain._usable_reply("आसमान है र नी भी नहीं है।", "hi-IN", strict=True)
    assert brain._usable_reply(
        "నేను బాగున్నాను, మీరు ఎలా ఉన్నారు? నన్ను ఏమి అడగండి", "te-IN")
    assert not brain._usable_reply(
        "यह वह नीला क्यों होता है? यह वह एसिंग क्यों होता है?",
        "hi-IN", "आसमान नीला क्यों होता है?")
