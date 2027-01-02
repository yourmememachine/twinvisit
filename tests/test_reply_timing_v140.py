"""Reply wait split is shown with the build stamp, More sheet only."""
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).parent.parent
JS = (ROOT / "static/app.js").read_text()
CSS = (ROOT / "static/style.css").read_text()
HTML = (ROOT / "static/index.html").read_text()
SW = (ROOT / "static/sw.js").read_text()
MAIN = (ROOT / "app/main.py").read_text()


def test_timing_text_answer_and_voice():
    start = JS.index("let replyTiming = null;")
    fn = JS[start:JS.index("\nfunction interruptDemo()", start)]
    code = """
const SHELL_VERSION = 140;
const el = { textContent: "" };
const $ = () => el;
""" + fn + """
replyTiming = { sent: 1000, answered: 3400 };
showReplyTiming();
console.log(el.textContent);
replyTiming.voiced = 5200;
showReplyTiming();
console.log(el.textContent);
"""
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True)
    assert out.stdout.splitlines() == [
        "build v140 · answer 2.4s",
        "build v140 · answer 2.4s · voice 1.8s",
    ]


def test_timing_hooks_and_more_only():
    assert "replyTiming = { sent: Date.now() };" in JS
    assert "replyTiming.answered = Date.now(); showReplyTiming();" in JS
    assert "replyTiming.voiced = Date.now(); showReplyTiming();" in JS
    assert "#build-stamp { display: none; }" in CSS
    assert "#view-demo:has(#demo-more-sheet:not(.hidden)) #build-stamp { display: block; }" in CSS


def test_shell_140():
    assert "SHELL_VERSION = 140" in MAIN and "SHELL_VERSION = 140" in JS
    assert "twinvisit-shell-v140" in SW
    assert "/app.js?v=140" in HTML and "/style.css?v=140" in HTML
    assert "/app.js?v=140" in SW and "/style.css?v=140" in SW
    assert "build v140" in HTML
