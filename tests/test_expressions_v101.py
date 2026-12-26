from pathlib import Path
from app.prefetch import emotion_for
ROOT=Path(__file__).resolve().parent.parent
CSS=(ROOT/"static/style.css").read_text(); HTML=(ROOT/"static/index.html").read_text()
JS=(ROOT/"static/app.js").read_text()
def test_frames_exist_same_size():
    # v105: v101 frames removed, previous smile/laugh/concern restored
    for n in ["smile","laugh","concern"]:
        f=ROOT/f"static/avatar/maya-{n}.webp"; assert f.exists()
        assert f.stat().st_size>10000
        assert f"maya-{n}.webp" in HTML
    for n in ["angry","surprised","thinking","sad"]:
        assert f"maya-{n}.webp" not in HTML
def test_mapping_no_tilt():
    for sel in [".emo-angry .face-concern",".emo-surprised .face-smile",
                ".emo-sad .face-concern",".emo-happy .face-smile",
                ".emo-playful .face-laugh"]:
        assert sel in CSS
    v101=CSS[CSS.index("v105 previous"):]
    assert "rotate(" not in v101
    assert "ellipse" not in JS.split("EMOTIONS")[1][:2000]
def test_angry_lexicon():
    assert emotion_for("That is unfair and terrible")=="angry"
    assert emotion_for("Wow, unbelievable!")=="surprised"
def test_shell_v101():
    assert "SHELL_VERSION = 122" in (ROOT/"app/main.py").read_text()
