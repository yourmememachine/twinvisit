from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "static/style.css").read_text()
HTML = (ROOT / "static/index.html").read_text()
JS = (ROOT / "static/app.js").read_text()

def test_previous_frames_only():
    # v99 set present, v101 frames gone from page, CSS and disk
    for n in ["smile", "laugh", "concern"]:
        # v106: Maya expression layers removed from page (old version)
        assert f"maya-{n}.webp" not in HTML
    for n in ["angry", "surprised", "thinking", "sad"]:
        assert not (ROOT / f"static/avatar/maya-{n}.webp").exists()
        assert f"maya-{n}.webp" not in HTML
        assert f"face-{n}" not in CSS and f"face-{n}" not in HTML

def test_previous_mapping():
    v105 = CSS[CSS.index("v105 previous expressions"):]
    for sel in [".emo-warm .face-smile", ".emo-happy .face-smile",
                ".emo-surprised .face-smile", ".emo-playful .face-laugh",
                ".emo-concerned .face-concern", ".emo-sad .face-concern",
                ".emo-angry .face-concern"]:
        assert sel in v105
    assert ".emo-happy .face-laugh" not in CSS
    assert "rotate(" not in v105 and "@keyframes" not in v105

def test_lips_voice_kept():
    # v102 lips + v104 voice markers untouched by the revert
    assert "--mouth-level" in CSS and 'data-viseme="closed"' in CSS
    assert "speakingEmotion(replyEmo, userEmotion.demo)" in JS

def test_shell_v105():
    assert "SHELL_VERSION = 112" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 112" in JS
    assert "twinvisit-shell-v112" in (ROOT / "static/sw.js").read_text()
    assert "/app.js?v=109" in HTML and "/style.css?v=109" in HTML
