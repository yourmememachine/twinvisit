from pathlib import Path
from app import brain
ROOT=Path(__file__).resolve().parent.parent
def test_clean_spoken_news():
    h=["[World] [26 Dec 2026 · Al Jazeera] Attacks kill four — long desc",
       "[Canada] [26 Dec 2026 · CBC] Minister reflects.",
       "[US] [26 Dec 2026 · NPR] Russia hits Kyiv - NPR — desc"]
    out=brain.news_answer(h,"Here's today's news: ")
    assert out=="Here's today's news: 1. Attacks kill four. 2. Minister reflects. 3. Russia hits Kyiv."
    for bad in ("[","BBC","CBC","NPR","Al Jazeera","26 Dec","World]"):
        assert bad not in out
def test_prompts_no_labels():
    b=(ROOT/"app/brain.py").read_text(); m=(ROOT/"app/main.py").read_text()
    assert "never mention dates, sources, categories" in b
    assert "keep date + source" not in b and "include the date and source" not in b
    assert "Today's news ({_day})" not in m and "brain.news_answer" in m
    assert "SHELL_VERSION = 140" in m
