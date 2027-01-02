import pathlib
ROOT=pathlib.Path(__file__).parent.parent
HTML=(ROOT/'static/index.html').read_text(); CSS=(ROOT/'static/style.css').read_text(); JS=(ROOT/'static/app.js').read_text(); SW=(ROOT/'static/sw.js').read_text(); MAIN=(ROOT/'app/main.py').read_text()
def test_v138():
    assert 'SHELL_VERSION = 140' in MAIN and 'SHELL_VERSION = 140' in JS
    assert 'twinvisit-shell-v140' in SW and '/app.js?v=140' in HTML and '/style.css?v=140' in HTML
    assert '>Chat</button>' in HTML and '>Call</button>' in HTML
    assert '💬 Chat' not in HTML and '📞 Call' not in HTML
    assert '💬<span>Chat with Maya' not in HTML and 'Chat with Maya</span>' in HTML
    for sel in ('#demo-talk .call-ico','#demo-type .call-ico','#demo-back .call-ico','#demo-upload::after','#demo-mic::after'):
        assert sel in CSS
    assert 'mask: var(--ico)' in CSS and '#demo-mic.listening { background: #E5484D; }' in CSS
    assert JS.count('classList?.add("listening")')==2 and JS.count('classList?.remove("listening")')==2
    assert 'body.demo-fullscreen #view-demo .call-controls { background: transparent' in CSS
    assert '#auth-welcome .hero-visual' in CSS and 'height: 52svh' in CSS
    assert 'linear-gradient(transparent, #0D2526 96%)' in CSS
def test_invariants():
    assert 'micIsLive' in JS and 'SOCIAL_CALLS_ENABLED = false' in JS and 'PRICING_UI_ENABLED = false' in JS
    assert 'social-call-overlay' not in HTML and 'See plans' not in HTML
    assert 'logo-mark.webp' in HTML and 'class="watermark"' in HTML
