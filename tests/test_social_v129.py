from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
JS=(ROOT/"static/app.js").read_text(); CSS=(ROOT/"static/style.css").read_text(); HTML=(ROOT/"static/index.html").read_text()
def test_v129_composer_presence_longpress():
    assert JS.count("input.value = text; socialComposerToggle(); input.focus();")==2
    assert "pressTimer = setTimeout(() => showSocialMessageMenu(entry, div), 500)" in JS
    assert 'div.addEventListener("contextmenu"' in JS
    assert 'classList.toggle("online"' in JS and "#social-peer-sub.online" in CSS
    assert "prompt(" not in JS[JS.index("function showSocialMessageMenu"):JS.index("function showForwardMenu")]
    assert '{ label: "Delete for me"' in JS
    assert 'if (m.from_me) items.push({ label: "Delete for everyone"' in JS
    assert "social-settings-btn" in HTML and "social-push-btn" in HTML
    assert "Private chats and calls" not in HTML
