import pathlib
ROOT=pathlib.Path(__file__).parent.parent
HTML=(ROOT/'static/index.html').read_text(); CSS=(ROOT/'static/style.css').read_text(); JS=(ROOT/'static/app.js').read_text(); SW=(ROOT/'static/sw.js').read_text(); MAIN=(ROOT/'app/main.py').read_text()

def test_v137_layout():
    assert 'Chat with Maya</span>' in HTML
    assert 'SHELL_VERSION = 138' in MAIN and 'SHELL_VERSION = 138' in JS
    assert 'twinvisit-shell-v138' in SW and '/app.js?v=138' in HTML and '/style.css?v=138' in HTML
    assert 'top: calc(env(safe-area-inset-top, 0px) + 86px)' in CSS
    assert 'top: calc(env(safe-area-inset-top, 0px) + 150px)' in CSS
    assert 'display: inline-flex !important' in CSS  # watermark always, incl chat
    assert 'width: 76px; height: 76px' in CSS and 'border-radius: 50%' in CSS
    assert '#build-stamp { display: none; }' in CSS
    assert '#view-demo:has(#demo-more-sheet:not(.hidden)) #build-stamp { display: block; }' in CSS
    assert 'maya-chat-mode #demo-scroll' in CSS and '+ 146px' in CSS

def test_invariants_kept():
    assert 'micIsLive' in JS and 'SOCIAL_CALLS_ENABLED = false' in JS
    assert 'PRICING_UI_ENABLED = false' in JS
    assert 'social-call-overlay' not in HTML and 'See plans' not in HTML
