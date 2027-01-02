from pathlib import Path
from app import brain
ROOT=Path(__file__).resolve().parent.parent

def test_shell81():
    assert "SHELL_VERSION = 141" in (ROOT/"app/main.py").read_text()
    assert "SHELL_VERSION = 141" in (ROOT/"static/app.js").read_text()
    assert "twinvisit-shell-v141" in (ROOT/"static/sw.js").read_text()

def test_current_intent():
    for q in ("latest cricket score","who won the match today?",
              "bitcoin price today","weather in Vancouver",
              "what is happening today in Canada?","current stock price of Apple"):
        assert brain.is_current_question(q), q
    for q in ("how are you today?","tell me a story","why is sky blue"):
        assert not brain.is_current_question(q), q

def test_rss_parse_dated_sourced():
    raw=b"""<rss><channel><item><title>India wins thriller - ESPN</title>
    <description>Won by 2 wickets</description>
    <pubDate>Sat, 26 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>"""
    out=brain._parse_rss(raw,"Google News")
    assert out==["[26 Dec 2026 · ESPN] India wins thriller — Won by 2 wickets"]

def test_web_search_parallel_and_cache(monkeypatch):
    calls=[]
    def fake(kind,query):
        calls.append(kind); return [f"[26 Dec 2026 · {kind}] Cricket result from {kind}"]
    monkeypatch.setattr(brain,"_search_one",fake)
    brain._SEARCH_CACHE.clear()
    out=brain.web_search("latest cricket")
    assert len(out)==5 and set(calls)=={"google","bing","bingnews","ddg","youtube"}
    assert brain.web_search("latest cricket")==out and len(calls)==5

def test_weather_snippet(monkeypatch):
    monkeypatch.setattr(brain,"_fetch_url",lambda url,timeout=8: b'{"current_condition":[{"weatherDesc":[{"value":"Rain"}],"temp_C":"6","FeelsLikeC":"4","humidity":"80","windspeedKmph":"12","observation_time":"07:00 AM"}],"nearest_area":[{"areaName":[{"value":"Vancouver"}]}]}')
    out=brain.weather_snippet("weather in Vancouver today")
    assert "Vancouver" in out and "6°C" in out and "wttr.in" in out

def test_answer_uses_live_context_and_snippet_fallback(monkeypatch):
    monkeypatch.setattr(brain,"live_context",lambda q:["[26 Dec 2026 · ESPN] India won by 2 wickets"])
    monkeypatch.setattr(brain,"_gemini_key",lambda:"x")
    seen={}
    def fake_gemini(system,question,**kw):
        seen["system"]=system; return "India won by 2 wickets (26 Dec 2026, ESPN)."
    monkeypatch.setattr(brain,"_ask_gemini",fake_gemini)
    out=brain.answer("Maya",[],"latest cricket update today",demo=True,reply_language="en-US")
    assert out == "India won by 2 wickets." and "ESPN" not in out
    monkeypatch.setattr(brain,"_ask_gemini",lambda s,q,**kw:None)
    monkeypatch.setattr(brain,"_groq_helper",lambda:None)
    monkeypatch.setattr(brain,"_openrouter_helper",lambda:None)
    monkeypatch.setattr(brain,"local_brain_enabled",lambda:False)
    out=brain.answer("Maya",[],"latest cricket update today",demo=True,reply_language="en-US")
    assert "India won" in out and "could not" not in out

def test_stream_and_fast_bubble():
    m=(ROOT/"app/main.py").read_text(); js=(ROOT/"static/app.js").read_text()
    assert "/api/demo/chat/stream" in m and '"thinking"' in m
    assert js.index('demoBubble("Maya is thinking…", false)') < js.index('fetch("/api/demo/chat/stream"')
    assert '"maxOutputTokens": max_tokens' in (ROOT/"app/brain.py").read_text()
