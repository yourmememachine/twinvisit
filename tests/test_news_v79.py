from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
def test_shell79():
    assert "SHELL_VERSION = 105" in (ROOT/"app/main.py").read_text()
def test_dated_sourced_headlines():
    b=(ROOT/"app/brain.py").read_text()
    assert '"BBC"' in b and '"Guardian"' in b and "pubDate" in b
    assert "never say no internet" in b
    assert "proxy.env" in b  # fresh proxy for cloud helpers
def test_news_fallback_localized_dated():
    m=(ROOT/"app/main.py").read_text()
    assert "ఈరోజు వార్తలు" in m and "today's news" in m and "({_day})" not in m
