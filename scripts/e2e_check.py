"""Release gate: browser checks against this checkout.
pip install playwright && playwright install chromium
python3 scripts/e2e_check.py      (exit code 0 = pass)"""
import io, math, os, struct, subprocess, sys, tempfile, time, urllib.request, wave
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
FAKE_MIC = """window.__mode='hung'; class R{
 start(){const m=window.__mode;
  if(m==='denied') setTimeout(()=>this.onerror&&this.onerror({error:'not-allowed'}),50);
  if(m==='interim') setTimeout(()=>{this.onstart&&this.onstart();const r=[{transcript:'favourite food'}];r.isFinal=false;
    this.onresult&&this.onresult({results:[r]});this.onend&&this.onend()},80);}
 stop(){} abort(){}}; window.SpeechRecognition=R; window.webkitSpeechRecognition=R;"""

def tone() -> bytes:
    buf = io.BytesIO()
    w = wave.open(buf, "wb")
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(22050)
    for i in range(22050 * 3):
        v = int(12000 * math.sin(i * .12)) if (i // 5512) % 2 == 0 else 0
        w.writeframes(struct.pack("<h", v))
    w.close()
    return buf.getvalue()

failures = []
def check(name, ok):
    print(("PASS " if ok else "FAIL ") + name)
    if not ok:
        failures.append(name)

env = {**os.environ, "TWINVISIT_DATA_DIR": tempfile.mkdtemp(), "TWINVISIT_MAIL_MODE": "log"}
server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT)],
                          cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(80):
        try:
            urllib.request.urlopen(BASE + "/health"); break
        except Exception:
            time.sleep(.25)
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])

        ctx = browser.new_context(viewport={"width": 390, "height": 844})
        ctx.add_init_script(FAKE_MIC)
        page = ctx.new_page()
        loads = []
        page.on("framenavigated", lambda f: loads.append(1) if f == page.main_frame else None)
        page.goto(BASE); page.wait_for_timeout(3500)
        check("first visit loads once (no surprise reload)", len(loads) == 1)
        page.click("#welcome-demo"); page.wait_for_timeout(2000)
        for mode, wait in (("hung", 6500), ("denied", 800), ("interim", 1500)):
            if page.is_visible("#demo-type-close"):
                page.click("#demo-type-close")
            page.evaluate(f"window.__mode='{mode}'")
            page.click("#demo-talk"); page.wait_for_timeout(wait)
            check(f"mic {mode}: button is released", page.text_content("#demo-mic") == "🎤")
            if mode == "interim":
                check("mic interim: words are sent", page.locator("#demo-messages li.me").count() == 1)
            else:
                check(f"mic {mode}: typing box opens", page.is_visible("#demo-text"))
        ctx.close()

        ctx = browser.new_context(viewport={"width": 390, "height": 844}, service_workers="block", bypass_csp=True)
        page = ctx.new_page()
        page.route("**/api/demo/voice", lambda r: r.fulfill(json={"status": "ready", "key": "a" * 32}))
        audio = tone()
        page.route("**/api/demo/voice-audio/*", lambda r: r.fulfill(body=audio, content_type="audio/wav"))
        page.goto(BASE); page.wait_for_timeout(1000); page.click("#welcome-demo")
        page.wait_for_selector("#demo-avatar.mouth-pulse", state="attached", timeout=15000)
        seen = page.evaluate("""new Promise(done => { const a = document.querySelector('#demo-avatar'), out = [];
          const t = setInterval(() => { out.push(a.classList.contains('mouth-pulse'));
            if (out.length >= 40) { clearInterval(t); done(out); } }, 50); })""")
        check("mouth opens and closes with the audio", True in seen and False in seen)
        moving = page.evaluate("document.getElementById('demo-avatar').getAnimations({subtree:true}).length")
        check("no CSS animation on the demo face", moving == 0)
        page.click("#demo-stage", position={"x": 200, "y": 300}); page.wait_for_timeout(600)
        check("interrupt does not show a false 'tap to hear'", not page.is_visible("#demo-hear"))
        ctx.close()
        browser.close()
finally:
    server.kill()
sys.exit(1 if failures else 0)
