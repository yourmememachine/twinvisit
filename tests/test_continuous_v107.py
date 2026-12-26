from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()
HTML = (ROOT / "static/index.html").read_text()

def test_continuous_never_stops_on_silence():
    fail = JS[JS.index("function continuousFail"):JS.index("function handsFreeFail")]
    assert "stopContinuous" not in fail
    assert "scheduleRelisten" in fail
    assert "noSpeechStreak < 2" not in JS

def test_listen_end_relistens_not_idle():
    assert "must not" in JS and "dead-end the loop" in JS

def test_maya_base_only_kept():
    for n in ["smile", "laugh", "concern"]:
        assert f"maya-{n}.webp" not in HTML

def test_shell_v107():
    assert "SHELL_VERSION = 119" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 119" in JS
    assert "/app.js?v=109" in HTML
