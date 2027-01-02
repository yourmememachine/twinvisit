from pathlib import Path
from app import brain
ROOT=Path(__file__).resolve().parents[1]
def test_shell82():
    assert "SHELL_VERSION = 142" in (ROOT/"app/main.py").read_text()
def test_every_news_source_category():
    cats={c for c,s,u in brain._NEWS_FEEDS}; srcs={s for c,s,u in brain._NEWS_FEEDS}
    assert {"Top","World","India","Canada","US","Europe","Sports","Business","Tech"} <= cats
    assert {"Google News","BBC","CBC","NPR","Guardian","Al Jazeera","Reuters","AP"} <= srcs
def test_category_by_question():
    assert brain.news_category("India news today")=="India"
    assert brain.news_category("cricket sports news")=="Sports"
    assert brain.news_category("today news")=="Top"
def test_dedupe():
    x=["[Top] [26 Dec 2026 · BBC] Same story here — a","[World] [26 Dec 2026 · CBC] Same story here — b"]
    assert len(brain._dedupe(x))==1
