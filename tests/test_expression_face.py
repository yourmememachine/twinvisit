from pathlib import Path
APP=(Path(__file__).parent.parent/"static"/"app.js").read_text()
CSS=(Path(__file__).parent.parent/"static"/"style.css").read_text()
def test_expression_layers_and_viseme_pulse():
    assert '"-laugh"' in APP and '"-concern"' in APP
    assert "face-laugh" in CSS and "face-concern" in CSS
    assert "ZERO head/body motion" in CSS and "transform: none !important" in CSS
    assert "vowels" in APP  # pulse hold from word shape
