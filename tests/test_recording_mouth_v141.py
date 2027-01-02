import pathlib, subprocess
ROOT=pathlib.Path(__file__).parent.parent
JS=(ROOT/'static/app.js').read_text(); HTML=(ROOT/'static/index.html').read_text(); CSS=(ROOT/'static/style.css').read_text()
def test_quality_verdicts_simulated():
    fn=JS[JS.index('function assessRecordingQuality'):JS.index('/* Sample quality gate')]
    code=fn+"""
const cases=[
 {brightness:12}, {brightness:120,noiseRatio:.9}, {brightness:120,shake:40},
 {brightness:120,faceContrast:1}, {brightness:120,uneven:130},
 {brightness:38}, {brightness:120,noiseRatio:.1,shake:2,faceContrast:20,uneven:10}];
console.log(cases.map(c=>assessRecordingQuality(c).verdict).join(','));"""
    out=subprocess.run(['node','-e',code],capture_output=True,text=True,check=True)
    assert out.stdout.strip()=='reject,reject,reject,reject,reject,warn,ok'
def test_guidance_and_wiring():
    assert 'Quiet room. Even light' in HTML and 'Dark, noisy or shaky takes are rejected' in HTML
    assert 'state.recordingQuality' in JS and 'assessRecordingQuality({' in JS
    assert 'noiseFloor' in JS and 'clipped' in JS
def test_mouth_silence_closed_no_dancing():
    assert 'if (amp < 0.04) return 0' in JS
    assert 'amp * (0.55 + 0.65 * cls)' in JS
    assert 'setInterval(tick, 16)' in JS
    assert '.chat-clone-video.mouth-pulse,.chat-clone-video.mouth-open' in CSS
    assert 'animation:none!important;transform:none!important' in CSS
def test_shell141():
    assert 'SHELL_VERSION = 142' in (ROOT/'app/main.py').read_text()
    assert 'SHELL_VERSION = 142' in JS
    assert 'twinvisit-shell-v142' in (ROOT/'static/sw.js').read_text()
