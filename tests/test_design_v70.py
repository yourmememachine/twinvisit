from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "static/style.css").read_text()
HTML = (ROOT / "static/index.html").read_text()

def test_shell_v70_everywhere():
    assert "SHELL_VERSION = 122" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 122" in (ROOT / "static/app.js").read_text()
    assert "twinvisit-shell-v122" in (ROOT / "static/sw.js").read_text()
    assert "/app.js?v=109" in HTML and "/style.css?v=109" in HTML
    assert "build v90" in HTML

def test_mirror_arch_hero_and_home():
    assert CSS.count("border-radius: 999px 999px 24px 24px") >= 2
    assert ".hero-visual .talk-avatar" in CSS
    assert ".clone-hero .talk-avatar" in CSS
    assert "object-position: center 12%" in CSS

def test_trust_row_no_emoji():
    seg = HTML[HTML.index('class="trust-row"'):HTML.index("</ul>", HTML.index('class="trust-row"'))]
    for t in ("Private", "Family you choose", "Any language", "<svg"):
        assert t in seg
    for e in ("🔒", "👨", "🌍", "🎁"):
        assert e not in seg and e not in HTML

def test_round_call_controls_preview_sizes():
    assert "width: 72px; height: 72px" in CSS
    assert "width: 88px; height: 88px" in CSS
    assert "border-radius: 50%" in CSS
    assert ".home-secondary-grid .btn.action" in CSS

def test_accessibility_tokens():
    assert "outline: 3px solid var(--gold)" in CSS
    assert "prefers-reduced-motion: reduce" in CSS
    assert "env(safe-area-inset-left" in CSS
    assert "--space-2: 16px" in CSS
