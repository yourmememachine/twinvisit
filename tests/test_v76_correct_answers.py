from pathlib import Path
from app.brain import topic_answer
ROOT=Path(__file__).resolve().parent.parent
def test_no_hear_maya():
    for f in ("static/index.html","static/app.js","static/style.css"):
        t=(ROOT/f).read_text(); assert "demo-hear" not in t and "Hear Maya again" not in t
def test_shell_v76():
    assert "SHELL_VERSION = 108" in (ROOT/"app/main.py").read_text()
    assert "SHELL_VERSION = 108" in (ROOT/"static/app.js").read_text()
    assert "twinvisit-shell-v108" in (ROOT/"static/sw.js").read_text()
def test_common_answers_correct():
    assert "New Delhi" in topic_answer("what is capital of india")
    assert "Paris" in topic_answer("capital of France?")
    assert "Jupiter" in topic_answer("largest planet?")
    assert "Shakespeare" in topic_answer("who wrote Hamlet?")
    assert "Pacific" in topic_answer("largest ocean?")
    assert topic_answer("what is 12 times 8") == "That is 96."
