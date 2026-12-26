from pathlib import Path
from app import brain
ROOT=Path(__file__).resolve().parent.parent
def test_requested_count():
    assert brain.requested_count("Give me top 10 news today")==10
    assert brain.requested_count("top 5 headlines")==5
    assert brain.requested_count("20 news please")==20
    assert brain.requested_count("top fifty news")==50
    assert brain.requested_count("top 99 news")==50
    assert brain.requested_count("latest news")==0
def test_news_answer_exact_numbered():
    h=[f"[26 Dec 2026 · BBC] Headline number {i} here" for i in range(30)]
    out=brain.news_answer(h,"News: ",20)
    assert out.count(". ")>=19 and "20. Headline number 19 here." in out
    assert "21." not in out and "BBC" not in out and "[" not in out
    assert "5. Headline number 4 here." in brain.news_answer(h,"",5)
def test_youtube_parse(monkeypatch):
    html=b'{"videoRenderer":{"videoId":"abcdefghijk","title":{"runs":[{"text":"Telugu Song One"}]}}}'
    class R:
        def read(self,n=-1): return html
        def __enter__(self): return self
        def __exit__(self,*a): pass
    monkeypatch.setattr(brain,"_open",lambda req,t: R())
    out=brain._search_one("youtube","telugu songs")
    assert out and "Telugu Song One" in out[0]
    assert "youtube.com/watch?v=abcdefghijk" in out[0]
    assert brain.should_search("search youtube for telugu songs")
def test_shell_v99():
    assert "SHELL_VERSION = 104" in (ROOT/"app/main.py").read_text()
