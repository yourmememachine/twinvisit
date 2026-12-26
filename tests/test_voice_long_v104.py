from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
JS=(ROOT/"static/app.js").read_text()
def test_shell_v104():
    assert "SHELL_VERSION = 119" in JS
    assert "SHELL_VERSION = 119" in (ROOT/"app/main.py").read_text()
def test_unlock_expiry_refresh():
    assert "audioUnlockedAt" in JS and "60000" in JS
    assert "audioUnlocked = false" in JS
def test_clause_queue_retry_continue():
    assert "clauseQueue" in JS and "queueClause(i + 3)" in JS
    assert "fetchDemoSentenceRetry" in JS and "45000" in JS
    assert "one bad clause never kills the story" in JS
    assert "skip failed clause, keep story going" in JS
def test_same_element_retry_no_src_reset():
    assert "SAME element, SAME src: no reset" in JS
    assert "playTries < 3" in JS
    assert 'removeAttribute("src")' not in JS.split("function playCloneAudio")[1].split("function ")[0]
