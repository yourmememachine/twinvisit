from pathlib import Path
from app.prefetch import emotion_for
ROOT=Path(__file__).resolve().parent.parent
CSS=(ROOT/"static/style.css").read_text(); HTML=(ROOT/"static/index.html").read_text()
JS=(ROOT/"static/app.js").read_text()
def test_frames_exist_same_size():
    for n in ["angry","surprised","thinking","sad","smile","laugh"]:
        f=ROOT/f"static/avatar/maya-{n}.webp"; assert f.exists()
        assert f.stat().st_size>10000
        assert f"maya-{n}.webp" in HTML
def test_mapping_no_tilt():
    for sel in [".emo-angry .face-angry",".emo-surprised .face-surprised",
                ".emo-thoughtful .face-thinking",".emo-sad .face-sad",
                ".emo-happy .face-laugh"]:
        assert sel in CSS
    v101=CSS[CSS.index("v101 stronger"):]
    assert "rotate(" not in v101 and "animation: none" in v101
    assert "ellipse" not in JS.split("EMOTIONS")[1][:2000]
def test_angry_lexicon():
    assert emotion_for("That is unfair and terrible")=="angry"
    assert emotion_for("Wow, unbelievable!")=="surprised"
def test_shell_v101():
    assert "SHELL_VERSION = 102" in (ROOT/"app/main.py").read_text()
