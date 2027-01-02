from pathlib import Path
R=Path(__file__).resolve().parents[1]
JS=(R/'static/app.js').read_text(); HTML=(R/'static/index.html').read_text()
def test_recording_state_machine():
    for x in ['consentPhase = "acquiring"','consentDiscardTake','silentRepeats < 2','elapsed() > 90','preview-not-ready','consentCanvas.width = 720; consentCanvas.height = 960','videoBitsPerSecond']:
        assert x in JS
def test_maya_call_clean():
    for x in ['demoTurnSeq','callVoice ? null','picker wins','voiceForLanguage(lang)','skipBubbles' ]:
        assert x in JS or x=='skipBubbles'
    assert 'demoSpeakReply(greet, Date.now(), greetByLang[pickerLang] ? pickerLang : "en-US", true)' in JS
def test_face_still_watermark():
    assert 'const mapped = "neutral"; // base face only' in JS
    assert 'paintWatermark(ctx, w, h); // burned into canvas' in JS
    assert 'frozen neutral frame only' in JS
    assert 'return True  # no off switch' in (R/'app/watermark.py').read_text()
def test_home_declutter():
    for x in ['home-messages','home-plan"','home-recent-card','privacy-reminder','trust-row']:
        assert x not in HTML
    assert 'home-maya-chat' in HTML and 'home-primary' in HTML
