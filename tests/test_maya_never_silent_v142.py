import pathlib
ROOT=pathlib.Path(__file__).parent.parent
JS=(ROOT/'static/app.js').read_text()
def test_retry_and_fallback_bubble():
    assert 'for (let attempt = 0; attempt < 2 && !answer; attempt++)' in JS
    assert 'if (thinkingLi) showMayaReply(finalAnswer, thinkingLi)' in JS
    assert 'else thinkingLi.remove()' not in JS.split('function demoSend')[1].split('demoSendUpload')[0]
def test_shell_142():
    assert 'SHELL_VERSION = 142' in (ROOT/'app/main.py').read_text()
    assert 'SHELL_VERSION = 142' in JS
    assert 'twinvisit-shell-v142' in (ROOT/'static/sw.js').read_text()
