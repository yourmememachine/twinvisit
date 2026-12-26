from pathlib import Path
from app import brain
ROOT=Path(__file__).resolve().parent.parent
def test_should_search_factual():
    for q in ["Who is the president of India?","What is photosynthesis?",
              "When was the iPhone released?","Tell me about Hyderabad",
              "Explain gravity simply","How many people live in Canada?",
              "భారతదేశ ప్రధానమంత్రి ఎవరు?","latest cricket score"]:
        assert brain.should_search(q), q
def test_no_search_personal_creative():
    for q in ["How are you today?","Tell me a joke","Write me a poem",
              "What should I eat?","What is your name?"]:
        assert not brain.should_search(q), q
def test_prompt_and_clean():
    b=(ROOT/"app/brain.py").read_text()
    assert "You have live internet results below. Use them" in b
    assert "never say no internet" in b
    assert "never mention dates, sources, categories" in b
    assert brain.clean_news_text("According to BBC, India won.")=="India won."
    assert "SHELL_VERSION = 116" in (ROOT/"app/main.py").read_text()
def test_factual_answer_uses_search(monkeypatch):
    monkeypatch.setattr(brain,"live_context",lambda q:["[26 Dec 2026 · Web] Ted Sarandos is co-CEO of Netflix."])
    monkeypatch.setattr(brain,"_gemini_key",lambda:"x")
    seen={}
    def fake(system,question,**kw):
        seen["s"]=system; return "Ted Sarandos is a co-CEO of Netflix."
    monkeypatch.setattr(brain,"_ask_gemini",fake)
    out=brain.answer("Maya",[],"Who is the CEO of Netflix?",demo=True,reply_language="en-US")
    assert "Sarandos" in out and "live internet results" in seen["s"].lower()
def test_history_followup_prompt_and_search(monkeypatch):
    seen={}
    monkeypatch.setattr(brain,"live_context",lambda q: seen.setdefault("q",q) and [] or ["[26 Dec 2026 · Web] Modi became PM in 2014."])
    monkeypatch.setattr(brain,"_gemini_key",lambda:"x")
    def fake(system,question,**kw):
        seen["s"]=system; return "He became prime minister in May 2014."
    monkeypatch.setattr(brain,"_ask_gemini",fake)
    hist=[("you","Who is the prime minister of India?"),("maya","Narendra Modi is the prime minister of India.")]
    out=brain.answer("Maya",[],"When did he become prime minister?",history=hist,demo=True,reply_language="en-US")
    assert "2014" in out and "Modi" in seen["q"]
    assert "Remember this conversation" in seen["s"] and "Modi" in seen["s"]
    js=(ROOT/"static/app.js").read_text()
    assert "history: demoHistory.slice(-12)" in js
    assert "session_id: chatState.sessionId" in js
def test_persona_tokens_v94():
    b=(ROOT/"app/brain.py").read_text()
    assert "natural, direct and lightly witty" in b
    assert "no corporate talk" in b and "never joke about serious news" in b
    assert '"maxOutputTokens": max_tokens' in b and "2000 if demo" in b
    assert "SHELL_VERSION = 116" in (ROOT/"app/main.py").read_text()
