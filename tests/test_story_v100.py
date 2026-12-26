"""v100 whole story one reply."""
from pathlib import Path
from app.brain import is_story_request, should_search
ROOT=Path(__file__).resolve().parent.parent
BRAIN=(ROOT/"app/brain.py").read_text()
JS=(ROOT/"static/app.js").read_text()

def test_detector_all_languages():
    for q in ["Tell me a story about a fox","bedtime story please",
              "oka katha cheppu","ఒక కథ చెప్పు","मुझे कहानी सुनाओ",
              "ஒரு கதை சொல்","cuéntame un cuento","raconte une histoire",
              "erzähl eine Geschichte","お話を聞かせて","讲个故事",
              "расскажи сказку","احكي قصة"]:
        assert is_story_request(q), q
        assert not should_search(q), q
    assert not is_story_request("what is the news today")

def test_tokens_story_only():
    assert "gen_tokens = 1500 if story else (800 if demo else 260)" in BRAIN
    assert "COMPLETE" in BRAIN and "to be continued" in BRAIN
    assert "unfinished story; rejected" in BRAIN

def test_voice_clause_stream_long():
    # long reply spoken clause by clause, next prefetched
    assert "const sentences = splitClauses(answer);" in JS
    assert "fetchDemoSentence(sentences[i + 1], lang)" in JS

def test_shell_v100():
    assert "SHELL_VERSION = 107" in (ROOT/"app/main.py").read_text()
    assert "twinvisit-shell-v107" in (ROOT/"static/sw.js").read_text()
