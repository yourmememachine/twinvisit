"""v97 stronger search: DDG parallel, aggressive triggers,
personal/advice no hijack, v95 grounding preserved."""
from pathlib import Path
from app import brain
ROOT = Path(__file__).resolve().parent.parent

def test_aggressive_should_search():
    for q in ["Who is the current president of France?",
              "What is the weather in London right now?",
              "Latest news about OpenAI",
              "How does a refrigerator work?",
              "Describe the moon landing",
              "Quantum computers explained simply please",
              "భారతదేశం గురించి చెప్పండి"]:
        assert brain.should_search(q), q

def test_personal_advice_no_hijack():
    for q in ["How are you today?", "I had a bad day at work today",
              "I love my dog so much, he is cute",
              "What should I eat for dinner tonight?",
              "How do I feel better when I am sad?",
              "Tell me a joke please", "I miss you a lot today",
              "My birthday is coming soon, remember it"]:
        assert not brain.should_search(q), q

def test_parallel_sources(monkeypatch):
    brain._SEARCH_CACHE.clear()
    seen = []
    def fake(kind, query):
        seen.append(kind)
        return [f"[26 Dec 2026 · {kind}] OpenAI result from {kind} here."]
    monkeypatch.setattr(brain, "_search_one", fake)
    out = brain.web_search("latest OpenAI news xyz97")
    assert set(seen) == {"google", "bing", "bingnews", "ddg", "youtube"}
    assert len(out) == 5
    # 3-minute cache: second call does not refetch
    seen.clear()
    assert brain.web_search("latest OpenAI news xyz97") == out
    assert seen == []

def test_ddg_html_parse(monkeypatch):
    html = (b'<a class="result__a" href="x">Emmanuel <b>Macron</b></a>'
            b'<a class="result__snippet" href="x">President of France &amp; more</a>')
    monkeypatch.setattr(brain, "_fetch_url", lambda url, timeout=8: html)
    out = brain._search_one("ddg", "president of France")
    assert out and "Emmanuel Macron" in out[0] and "President of France & more" in out[0]

def test_grounding_preserved():
    q = "Who is the CEO of Apple?"
    snips = ["[26 Dec 2026 · Web] Who could succeed Tim Cook as Apple CEO? John Ternus rumoured.",
             "[26 Dec 2026 · apple.com] Tim Cook is the CEO of Apple."]
    kept = brain.ground_snippets(q, snips)
    assert kept and "Tim Cook is the CEO" in kept[0]
    assert brain._unsupported_person_name(
        "John Ternus is the CEO.", q, kept) == "John Ternus"

def test_shell_v97():
    assert "SHELL_VERSION = 141" in (ROOT / "app/main.py").read_text()
    assert "twinvisit-shell-v141" in (ROOT / "static/sw.js").read_text()

def test_news_topic():
    assert brain.news_topic("Latest news about OpenAI") == "openai"
    assert brain.news_topic("today's news") == ""
    assert brain.news_topic("latest headlines") == ""
