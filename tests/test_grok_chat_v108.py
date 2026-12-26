import pathlib
from app import brain
ROOT=pathlib.Path(__file__).resolve().parent.parent
B=(ROOT/"app/brain.py").read_text(); M=(ROOT/"app/main.py").read_text()
JS=(ROOT/"static/app.js").read_text(); CSS=(ROOT/"static/style.css").read_text()

def test_detectors():
    assert brain.is_resume_request("Write a resume for a nurse")
    assert brain.is_resume_request("make my CV")
    assert brain.is_document_request("draft a cover letter")
    assert brain.is_document_request("write an essay about rain")
    assert brain.is_image_request("generate an image of a fox")
    assert brain.is_image_request("draw a picture of a house")
    assert not brain.is_image_request("what is a picture frame")
    assert brain.image_prompt("Generate an image of a brave fox")=="a brave fox"

def test_no_search_hijack():
    assert not brain.should_search("Write a resume for a nurse with 5 years experience")
    assert not brain.should_search("Generate an image of a fox in snow")

def test_tokens_2000_no_cutoff():
    assert "gen_tokens = 2000 if demo" in B
    assert "complete answers with no short cutoff" in B
    assert "only real safety or legal" in B
    assert "placeholder like [Your Name]" in B

def test_image_answer_and_endpoint():
    out=brain.answer("Maya",[],"Generate an image of a brave fox",demo=True,reply_language="en-US")
    assert "/api/demo/image?prompt=" in out
    assert '@app.get("/api/demo/image")' in M
    assert 'demo_image_ip' in M

def test_full_text_bubble():
    assert "function showMayaReply" in JS
    assert "showMayaReply(finalAnswer, thinkingLi)" in JS
    assert "maya-img" in JS and "bubble-copy" in JS
    # voice never reads the image URL
    assert "Voice never reads URLs" in JS

def test_bubble_theme():
    assert ".chat-list li.maya { align-self: flex-start; }" in CSS
    assert ".chat-list li.me" in CSS and "align-self: flex-end" in CSS
    assert "white-space: pre-wrap" in CSS
    assert "var(--gold)" in CSS  # teal/gold theme, no black recolor
