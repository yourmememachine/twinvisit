"""Talk to my clone, made to feel alive.

Pins the experience layer: warm honest replies (greetings answered
warmly, misses admitted without inventing a memory), starters from
saved memories, past talks kept in the owner's account only
(readable, continuable, deletable, gone with clone/account), and
the stage hooks the frontend needs (listening/speaking states,
interrupt hint, camera off by default, starters, past talks).
"""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
HTML = (ROOT / "static" / "index.html").read_text()
CSS = (ROOT / "static" / "style.css").read_text()
PW = "Str0ng!Pass-42"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    from app import db, mailer, ratelimit
    ratelimit.reset()
    mailer.outbox.clear()
    db.init_db()
    from app.main import app
    with TestClient(app) as c:
        yield c


def _code_for(email):
    from app import mailer
    return [m for m in mailer.outbox if m["to"] == email][-1]["code"]


def _register(client, email):
    res = client.post("/api/auth/register", json={
        "email": email, "password": PW,
        "display_name": email.split("@")[0], "age_confirmed": True})
    assert res.status_code == 201, res.text
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": _code_for(email)})
    assert done.status_code == 201, done.text
    return done.json()["token"]


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _clone(client, token, name="Alex"):
    res = client.post("/api/clones", json={"name": name}, headers=_h(token))
    assert res.status_code == 201, res.text
    return res.json()


def _memory(client, token, clone_id, **kw):
    body = {"kind": "qa", "title": "", "body": "", "question": "",
            "answer": "", "language": None, "event_date": None}
    body.update(kw)
    res = client.post(f"/api/clones/{clone_id}/memories", json=body, headers=_h(token))
    assert res.status_code == 201, res.text
    return res.json()


def _chat(client, token, clone_id, question, session_id=None):
    body = {"question": question}
    if session_id is not None:
        body["session_id"] = session_id
    return client.post(f"/api/clones/{clone_id}/chat", json=body, headers=_h(token))


def test_chat_answers_from_memory_and_keeps_transcript(client):
    tok = _register(client, "a@example.com")
    clone = _clone(client, tok)
    _memory(client, tok, clone["id"], question="What do you say about family?",
            answer="Family first, always. That is the rule.")
    out = _chat(client, tok, clone["id"], "Tell me about family")
    assert out.status_code == 200, out.text
    body = out.json()
    assert body["matched"] is True
    assert body["answer"] == "Family first, always. That is the rule."
    session_id = body["session_id"]
    # A second turn in the same talk appends, not a new session.
    out2 = _chat(client, tok, clone["id"], "Thank you", session_id)
    assert out2.json()["session_id"] == session_id
    sessions = client.get(f"/api/clones/{clone['id']}/chat-sessions",
                          headers=_h(tok)).json()["sessions"]
    assert len(sessions) == 1
    assert sessions[0]["message_count"] == 4
    assert sessions[0]["preview"] == "Tell me about family"
    detail = client.get(f"/api/chat-sessions/{session_id}", headers=_h(tok)).json()
    assert [m["role"] for m in detail["messages"]] == ["you", "clone", "you", "clone"]
    assert detail["messages"][1]["text"].startswith("Family first")


def test_chat_greeting_is_warm_and_miss_is_honest(client):
    tok = _register(client, "a@example.com")
    clone = _clone(client, tok, name="Alex")
    hello = _chat(client, tok, clone["id"], "Hello").json()
    assert "Alex" in hello["answer"]
    assert "good to hear from you" in hello["answer"]
    miss = _chat(client, tok, clone["id"], "How do I fix a tractor gearbox?").json()
    assert miss["matched"] is False
    # Warm, but never an invented memory.
    assert "haven't saved" in miss["answer"] or "don't have an answer saved" in miss["answer"] \
        or "wish I had that one saved" in miss["answer"]
    assert "won't make one up" in miss["answer"] or "rather say so than guess" in miss["answer"] \
        or "next time I'll have it ready" in miss["answer"]


def test_past_talks_are_owner_only_and_deletable(client):
    a_tok = _register(client, "a@example.com")
    b_tok = _register(client, "b@example.com")
    clone = _clone(client, a_tok)
    session_id = _chat(client, a_tok, clone["id"], "Hello").json()["session_id"]
    # Another account: no read, no list, no chat, no delete.
    assert client.get(f"/api/chat-sessions/{session_id}", headers=_h(b_tok)).status_code == 404
    assert client.get(f"/api/clones/{clone['id']}/chat-sessions",
                      headers=_h(b_tok)).status_code == 404
    assert _chat(client, b_tok, clone["id"], "Hello").status_code == 404
    assert client.delete(f"/api/chat-sessions/{session_id}",
                         headers=_h(b_tok)).status_code == 404
    assert client.get(f"/api/clones/{clone['id']}/chat-starters",
                      headers=_h(b_tok)).status_code == 404
    # A session id from another clone cannot be continued here.
    other = _clone(client, a_tok, name="Second")
    assert _chat(client, a_tok, other["id"], "Hello", session_id).status_code == 404
    # Owner deletes; it is gone.
    assert client.delete(f"/api/chat-sessions/{session_id}",
                         headers=_h(a_tok)).status_code == 200
    assert client.get(f"/api/chat-sessions/{session_id}", headers=_h(a_tok)).status_code == 404
    assert client.get(f"/api/clones/{clone['id']}/chat-sessions",
                      headers=_h(a_tok)).json()["sessions"] == []


def test_starters_come_from_saved_memories(client):
    tok = _register(client, "a@example.com")
    clone = _clone(client, tok)
    generic = client.get(f"/api/clones/{clone['id']}/chat-starters",
                         headers=_h(tok)).json()["starters"]
    assert 3 <= len(generic) <= 4
    _memory(client, tok, clone["id"], question="What was your childhood like?",
            answer="Warm and loud.")
    _memory(client, tok, clone["id"], kind="story", title="the village fair",
            body="Every summer we went.")
    starters = client.get(f"/api/clones/{clone['id']}/chat-starters",
                          headers=_h(tok)).json()["starters"]
    assert "What was your childhood like?" in starters
    assert "Tell me about the village fair" in starters
    assert len(starters) <= 4


def test_past_talks_die_with_clone_and_account(client):
    tok = _register(client, "a@example.com")
    clone = _clone(client, tok)
    session_id = _chat(client, tok, clone["id"], "Hello").json()["session_id"]
    # Vault export carries them.
    export = client.post("/api/vault/export", json={"password": PW}, headers=_h(tok))
    assert export.status_code == 200, export.text
    assert export.json()["past_talks"][0]["messages"][0]["text"] == "Hello"
    # Clone deletion takes its past talks with it.
    gone = client.request("DELETE", f"/api/clones/{clone['id']}",
                          json={"password": PW}, headers=_h(tok))
    assert gone.status_code == 200, gone.text
    assert client.get(f"/api/chat-sessions/{session_id}", headers=_h(tok)).status_code == 404
    # Account deletion too.
    clone2 = _clone(client, tok, name="Again")
    session2 = _chat(client, tok, clone2["id"], "Hello").json()["session_id"]
    gone = client.request("DELETE", "/api/auth/me", json={"password": PW}, headers=_h(tok))
    assert gone.status_code == 200, gone.text
    from app import db
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0] == 0
    finally:
        conn.close()
    assert session2  # the id existed; its rows are what matter


def test_stage_is_alive_interruptible_and_camera_optional():
    for present in ('id="chat-stage"', 'id="chat-status"', 'id="chat-hint"',
                    "Tap to interrupt", 'id="chat-camera-toggle"',
                    "Camera", 'id="chat-end"', 'id="chat-starters"', 'id="chat-past"',
                    "Past talks", 'id="chat-new"'):
        assert present in HTML, present
    # Camera preview starts hidden and is never recorded.
    assert 'id="chat-camera" class="chat-camera hidden"' in HTML
    for present in ("interruptChat", "speechSynthesis.cancel()",
                    "setChatMode(\"listening\")", "setChatMode(\"thinking\")",
                    "setChatMode(\"speaking\")", "splitSentences",
                    "onBoundary", "chat-starters", "chat-sessions",
                    "getUserMedia"):
        assert present in JS, present
    # Human timing: a 400–700ms pause before answering.
    assert "400 + Math.random() * 300" not in JS  # replies are not delayed on purpose
    # Idle life: breathing + blinking, nodding while listening.
    for present in ("@keyframes breathe", "@keyframes blink",
                    "#chat-stage.listening .talk-avatar",
                    "prefers-reduced-motion"):
        assert present in CSS, present
    # No competitor or builder names anywhere in the product.
    for banned in ("Nora", "Nuance"):
        assert banned not in HTML and banned not in JS and banned not in CSS


def test_demo_is_labelled_no_signup_and_reaches_no_account_data():
    # Landing offers See how it works under Create my Twin.
    assert 'id="welcome-demo"' in HTML
    assert "See how it works" in HTML
    assert HTML.index('id="welcome-create"') < HTML.index('id="welcome-demo"')
    # The demo screen labels the fictional clone at all times and
    # carries the watermark and the gentle create CTA.
    demo = HTML[HTML.index('id="view-demo"'):HTML.index('id="view-home"')]
    assert demo.count("Demo — a sample clone, not a real person") >= 2
    assert "Meet Maya" in demo
    assert 'class="watermark">TwinVisit' in demo
    assert 'id="demo-create"' in demo and "Create my Twin" in demo
    assert 'id="demo-camera" class="chat-camera hidden"' in demo
    # Replies are scripted on the device; the only network call is
    # the public demo-voice route (server Piper audio, because
    # iPhone drops device speech). No account API, no account data,
    # and nothing a visitor types is stored.
    demo_js = JS[JS.index("DEMO_CLONE"):JS.index(
        "/* ---------- connections, memory, capsules, vault ---------- */")]
    assert "api(" not in demo_js
    assert demo_js.count("fetch(") == 3  # two voice calls use fetchWithTimeout
    assert 'fetchWithTimeout("/api/demo/voice"' in demo_js
    assert 'fetchWithTimeout("/api/demo/voice-audio/"' in demo_js
    assert 'playCloneAudio(bytes, "demo")' in demo_js
    assert "twinvisit-demo-token" in JS
    assert 'fetch("/api/demo/memory"' in demo_js
    assert "sessionStorage" not in demo_js
    for present in ("DEMO_STARTERS", "interruptDemo", "demoReply"):
        assert present in demo_js, present
    # Honest demo labelling lives in the page copy (v58 removed the
    # scripted sample-memory answers that used to carry it in JS).
    for present in ("not a real person", "your own clone, made by you"):
        assert present in HTML, present
    # Demo needs no auth: it is reachable from the landing view
    # list, before any sign-in.
    assert '"demo"' in JS[JS.index("function show(view)"):JS.index("function show(view)") + 400]


def test_demo_fullscreen_call_layout_and_keyboard():
    # Maya demo = same full-screen call as Talk: edge-to-edge cover
    # face, overlays, Talk/Type/End, caption+composer above keyboard.
    assert 'id="demo-talk"' in HTML
    assert 'document.body.classList.toggle("demo-fullscreen", view === "demo")' in JS
    css = (ROOT / "static/style.css").read_text()
    assert "body.demo-fullscreen #demo-stage" in css
    assert "body.demo-fullscreen #demo-avatar .face { object-fit: cover" in css
    assert "body.demo-fullscreen #view-demo .chat-input-row" in css
    assert css.count("var(--kb, 0px)") >= 5
    # Header logo is the finalized Mirror asset, crop-displayed larger.
    assert 'class="brand-logo" src="/logo.webp"' in HTML
    assert ".brand-logo { width: 44px; height: 44px; object-fit: cover" in css


def test_demo_voice_route_is_public_piper_only(client, monkeypatch):
    from app import voice as voice_mod
    seen = {}
    def fake(text, lang="en-US", emotion=""):
        seen.update(text=text, lang=lang)
        return {"status": "ready", "key": "0" * 32, "provider": "clone-fast"}
    monkeypatch.setattr(voice_mod, "request_demo_voice", fake)
    r = client.post("/api/demo/voice", json={"text": "Hello Maya"})
    assert r.status_code == 200 and r.json()["status"] == "ready"
    assert seen == {"text": "Hello Maya", "lang": "en-US"}
    assert client.get("/api/demo/voice-audio/" + "0" * 32).status_code == 404
    assert client.get("/api/demo/voice-audio/nothex").status_code == 404


def test_demo_memory_guest_roundtrip_and_clear(client):
    h = {"X-Demo-Token": "guest-token-1234567890"}
    r = client.get("/api/demo/memory", headers=h)
    assert r.status_code == 200 and r.json()["returning"] is False
    r = client.post("/api/demo/memory", headers=h, json={
        "name": "Dilip", "language": "hi-IN",
        "fact": "I like masala dosa", "visit": True})
    assert r.json()["name"] == "Dilip"
    assert r.json()["facts"] == ["I like masala dosa"]
    # Second visit recalls.
    r = client.get("/api/demo/memory", headers=h)
    assert r.json()["returning"] is True and r.json()["name"] == "Dilip"
    assert r.json()["language"] == "hi-IN"
    # Another guest sees nothing.
    r = client.get("/api/demo/memory",
                   headers={"X-Demo-Token": "other-token-1234567890"})
    assert r.json()["name"] == "" and r.json()["facts"] == []
    # No token refused; clear deletes.
    assert client.get("/api/demo/memory").status_code == 400
    assert client.delete("/api/demo/memory", headers=h).json()["cleared"]
    r = client.get("/api/demo/memory", headers=h)
    assert r.json()["name"] == "" and r.json()["visits"] == 0


def test_demo_chat_brain_memory_aware(client, monkeypatch):
    from app import brain as brain_mod
    seen = {}
    def fake(name, memories, question, history=None, summary="", demo=False, **kw):
        seen.update(name=name, memories=memories, q=question, demo=demo)
        return "I remember, and here is today's answer."
    monkeypatch.setattr(brain_mod, "answer", fake)
    monkeypatch.setattr(brain_mod, "configured", lambda: True)
    monkeypatch.setattr(brain_mod, "provider", lambda: "gemini")
    h = {"X-Demo-Token": "brain-token-1234567890"}
    client.post("/api/demo/memory", headers=h,
                json={"name": "Dilip", "fact": "I like masala dosa"})
    r = client.post("/api/demo/chat", headers=h,
                    json={"question": "What is in the news today?"})
    assert r.status_code == 200
    assert r.json()["source"] == "brain"
    assert seen["name"] == "Maya" and seen["demo"] is True
    assert any("Dilip" in m for m in seen["memories"])
    assert any("masala dosa" in m for m in seen["memories"])


def test_demo_guest_unlimited_no_signin_wall(client, monkeypatch):
    from app import brain as brain_mod, db as db_mod
    monkeypatch.setattr(brain_mod, "answer",
                        lambda *a, **k: "A short answer for you today.")
    monkeypatch.setattr(brain_mod, "configured", lambda: True)
    monkeypatch.setattr(brain_mod, "provider", lambda: "gemini")
    h = {"X-Demo-Token": "meter-token-1234567890"}
    r = client.post("/api/demo/chat", headers=h,
                    json={"question": "hello Maya"})
    assert r.status_code == 200
    assert r.json()["guest"] is True
    assert r.json()["seconds_remaining"] is None
    assert r.json()["warning"] is False
    # Even a huge historical talk_seconds never walls Maya off.
    conn = db_mod.connect()
    try:
        conn.execute("UPDATE demo_memory SET talk_seconds = 999999"
                     " WHERE owner_key LIKE 'guest:%'")
        conn.commit()
    finally:
        conn.close()
    r = client.post("/api/demo/chat", headers=h,
                    json={"question": "hello again"})
    assert r.status_code == 200
    assert r.json()["seconds_remaining"] is None
    # Memory still works and reports unlimited.
    mem = client.get("/api/demo/memory", headers=h).json()
    assert mem["guest_seconds_remaining"] is None
    # No timer pill / wall in the shipped shell.
    html = client.get("/").text
    assert "demo-remaining" not in html and "demo-wall" not in html
    assert "5:00" not in html and "Memory on" in html


def test_bitcoin_single_word_live_price(client, monkeypatch):
    from app import brain as brain_mod
    monkeypatch.setattr(brain_mod, "_fetch_url",
                        lambda url, timeout=8: b'{"data":{"amount":"46905.12"}}')
    brain_mod._CRYPTO_CACHE.clear()
    monkeypatch.setattr(brain_mod, "_live_cache", lambda: {})
    h = {"X-Demo-Token": "btc-token-1234567890"}
    for q in ("bitcoin", "Bitcoin price today"):
        r = client.post("/api/demo/chat", headers=h, json={"question": q})
        assert r.status_code == 200, r.text
        assert "46,905" in r.json()["answer"]
        assert r.json()["source"] == "instant"
    assert not brain_mod.is_news_question("bitcoin")  # price, not news


def test_captions_off_while_speaking_default(client):
    html = client.get("/").text
    assert 'id="demo-captions"' not in html and 'id="demo-caption"' not in html
    assert 'id="chat-captions"' in html
    assert "Captions off" in html
    css = client.get("/style.css").text
    assert 'body:not(.captions-on) #chat-caption' in css
    assert "#demo-caption" not in css
    js = client.get("/app.js").text
    assert "visemeFor" in js and '"mbp"' in js and "toggleCaptions" in js
