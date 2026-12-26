"""v61 luxury UI: landing hierarchy, Talk/Type/End only,
speaking gold ring, NO avatar scale (dancing). Watermark kept."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "static/index.html").read_text()
CSS = (ROOT / "static/style.css").read_text()
JS = (ROOT / "static/app.js").read_text()
MAIN = (ROOT / "app/main.py").read_text()
SW = (ROOT / "static/sw.js").read_text()


def test_shell_v61_everywhere():
    assert "SHELL_VERSION = 117" in MAIN and "SHELL_VERSION = 117" in JS
    assert "twinvisit-shell-v117" in SW
    assert "/app.js?v=109" in SW and "/style.css?v=109" in SW
    assert "/app.js?v=109" in HTML and "/style.css?v=109" in HTML
    assert "build v72" in HTML


def test_landing_hierarchy_one_gold_primary():
    land = HTML[HTML.index('id="auth-welcome"'):HTML.index('id="auth-card"')]
    assert '<h1 class="hero">Talk to your twin.</h1>' in land
    assert "Your face. Your voice. Private." in land
    actions = land[land.index("landing-actions"):]
    actions = actions[:actions.index("</div>")]
    assert actions.count('class="btn primary') == 1  # Create my Twin only
    assert 'id="welcome-demo" class="btn demo-quiet"' in land
    for t in ("Private", "Family you choose", "Any language"):
        assert t in land
    assert ".hero { font-size: 42px" in CSS
    assert "--bg: #0D2526" in CSS and "--gold: #E0C48A" in CSS


def test_call_bottom_controls_talk_type_end_only():
    for view, nxt, ids in (
        ('id="view-demo"', 'id="view-home"',
         ("demo-talk", "demo-type", "demo-back")),
        ('id="view-chat"', 'id="view-mirror"',
         ("chat-talk", "chat-type-toggle", "chat-end")),
    ):
        seg = HTML[HTML.index(view):HTML.index(nxt)]
        controls = seg[seg.index('class="call-controls'):]
        controls = controls[:controls.index("</div>")]
        assert controls.count("<button") == 3, controls
        for cid in ids:
            assert f'id="{cid}"' in controls
    # More survives as a quiet stage pill, sheet + watermark kept.
    chat = HTML[HTML.index('id="view-chat"'):HTML.index('id="view-mirror"')]
    assert 'id="chat-more" class="chat-more-pill"' in chat
    assert 'id="chat-more-sheet"' in chat
    assert '<span class="watermark">TwinVisit</span>' in chat
    assert '$("chat-more").addEventListener' in JS


def test_speaking_ring_no_avatar_scale():
    luxury = CSS[CSS.index("v61 luxury UI"):CSS.index("v62 continuous")]
    assert ".talk-stage.speaking" in luxury
    assert "inset 0 0 0 2px rgba(224,196,138,.55)" in luxury
    # Rejected Grok avatar scale: no transform/scale on avatar here,
    # and the zero-motion override still stands.
    assert ".talk-avatar" not in luxury
    assert "animation: none !important" in CSS
    assert "transform: none !important" in CSS


def test_type_spacing_micro_and_record():
    assert "body { font-size: 16px" in CSS
    assert ".card { margin: 24px 0" in CSS
    assert "transition: transform 200ms ease-out" in CSS
    assert ".record-btn .record-dot" in CSS and "#C84B3C" in CSS
    assert "demo-caption" not in JS  # Maya captions stay removed
