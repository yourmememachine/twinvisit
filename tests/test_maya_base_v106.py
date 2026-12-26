from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "static/style.css").read_text()
HTML = (ROOT / "static/index.html").read_text()
JS = (ROOT / "static/app.js").read_text()

def test_maya_base_only_no_expression_layers():
    for n in ["smile", "laugh", "concern"]:
        assert f"maya-{n}.webp" not in HTML
    demo = HTML[HTML.index('id="demo-avatar"'):HTML.index('id="demo-avatar"')+600]
    assert "face-base" in demo and "face-talk" in demo and "face-blink" in demo
    assert "face-smile" not in demo and "face-laugh" not in demo and "face-concern" not in demo
    v106 = CSS[CSS.index("v106 old version"):]
    assert "#demo-avatar .face-smile" in v106 and "display: none" in v106
    assert "#demo-avatar .face-base" in v106

def test_demo_set_emotion_never_switches_face():
    assert 'if (which === "demo")' in JS
    assert "Maya base face only" in JS

def test_lips_blink_voice_kept():
    assert "--mouth-level" in CSS and 'data-viseme="closed"' in CSS
    assert "face-blink" in HTML
    assert "speakingEmotion(replyEmo, userEmotion.demo)" in JS

def test_shell_v106():
    assert "SHELL_VERSION = 109" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 109" in JS
    assert "twinvisit-shell-v109" in (ROOT / "static/sw.js").read_text()
    assert "/app.js?v=109" in HTML and "/style.css?v=109" in HTML
