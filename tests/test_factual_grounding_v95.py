"""v95: factual grounding — verified leaders instant, speculative
succession snippets dropped, official/recent preferred, unsupported
person names rejected. Regression: Apple CEO answered with a
successor name; US president answered as the previous president."""
from pathlib import Path

from app import brain

ROOT = Path(__file__).resolve().parent.parent


def test_known_leaders_instant():
    assert brain.topic_answer("who is Apple CEO") == \
        "Tim Cook is the CEO of Apple."
    assert brain.topic_answer("who is Microsoft CEO") == \
        "Satya Nadella is the CEO of Microsoft."
    assert brain.topic_answer("who is Google CEO") == \
        "Sundar Pichai is the CEO of Google."
    assert brain.topic_answer("who is president of USA") == \
        "Donald Trump is the president of the United States."
    assert "Droupadi Murmu" in brain.topic_answer(
        "who is president of India")
    assert "Narendra Modi" in brain.topic_answer(
        "who is prime minister of India")


def test_leader_instant_not_for_past_or_future():
    assert brain.topic_answer("who was Apple CEO in 2010") is None
    assert brain.topic_answer("who will be next Apple CEO") is None
    assert brain.topic_answer("Apple CEO salary") is None


def test_ground_snippets_drops_speculation_and_future():
    snips = [
        "[26 Dec 2026 · Blog] John Ternus could become the next "
        "Apple CEO, successor speculation grows",
        "[20 Dec 2026 · Reuters] Tim Cook remains Apple CEO",
        "[01 Jan 2027 · Future] Someone Else is Apple CEO",
        "[26 Dec 2026 · apple.com] Tim Cook, CEO, Apple leadership",
    ]
    out = brain.ground_snippets("who is Apple CEO", snips)
    assert not any("Ternus" in s for s in out)
    assert not any("Someone Else" in s for s in out)
    # Official source first, then trusted.
    assert "apple.com" in out[0]
    assert "Reuters" in out[1]


def test_ground_snippets_keeps_speculation_when_asked():
    snips = ["[26 Dec 2026 · Blog] John Ternus could become the "
             "next Apple CEO"]
    out = brain.ground_snippets("who will be next Apple CEO", snips)
    assert out == snips


def test_unsupported_person_name_rejected():
    heads = ["[20 Dec 2026 · Reuters] Tim Cook remains Apple CEO"]
    assert brain._unsupported_person_name(
        "John Ternus is the CEO of Apple.",
        "who is Apple CEO", heads) == "John Ternus"
    assert brain._unsupported_person_name(
        "Tim Cook is the CEO of Apple.",
        "who is Apple CEO", heads) is None
    # Non-role questions are not gated.
    assert brain._unsupported_person_name(
        "John Ternus works at Apple.", "tell me about Apple",
        heads) is None


def test_prompt_cross_checks_not_blind_exact_names():
    src = (ROOT / "app/brain.py").read_text()
    assert "Cross-check results against each" in src
    assert "never name a person or number that the results do not" in src
    assert "use that exact" not in src


def test_shell_v95():
    assert "SHELL_VERSION = 104" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 104" in (ROOT / "static/app.js").read_text()
    assert "twinvisit-shell-v104" in (ROOT / "static/sw.js").read_text()
    assert "/app.js?v=104" in (ROOT / "static/index.html").read_text()


def test_ground_snippets_entity_relevance():
    snips = ["[26 Dec 2026 · Bing] CEO | Center for Employment "
             "Opportunities — jobs programme",
             "[26 Dec 2026 · Reuters] Ted Sarandos is co-CEO of Netflix"]
    out = brain.ground_snippets("who is CEO of Netflix", snips)
    assert out == [snips[1]]
