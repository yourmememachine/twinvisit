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
    assert "400 + Math.random() * 300" in JS
    # Idle life: breathing + blinking, nodding while listening.
    for present in ("@keyframes breathe", "@keyframes blink",
                    "#chat-stage.listening .talk-avatar",
                    "prefers-reduced-motion"):
        assert present in CSS, present
    # No competitor or builder names anywhere in the product.
    for banned in ("Nora", "Nuance"):
        assert banned not in HTML and banned not in JS and banned not in CSS


def test_demo_is_labelled_no_signup_and_reaches_no_account_data():
    # Landing offers the demo under Create my clone.
    assert 'id="welcome-demo"' in HTML
    assert "Try the demo — no sign-up" in HTML
    assert HTML.index('id="welcome-create"') < HTML.index('id="welcome-demo"')
    # The demo screen labels the fictional clone at all times and
    # carries the watermark and the gentle create CTA.
    demo = HTML[HTML.index('id="view-demo"'):HTML.index('id="view-home"')]
    assert demo.count("Demo — a sample clone, not a real person") >= 2
    assert "Meet Maya" in demo
    assert 'class="watermark">TwinVisit' in demo
    assert 'id="demo-create"' in demo and "Create my clone" in demo
    assert 'id="demo-camera" class="chat-camera hidden"' in demo
    # Replies are scripted on the device: the demo code makes no
    # API call at all, so it needs no account and can reach no
    # account data, and nothing a visitor types is stored.
    demo_js = JS[JS.index("DEMO_CLONE"):JS.index(
        "/* ---------- connections, memory, capsules, vault ---------- */")]
    assert "api(" not in demo_js
    assert "fetch(" not in demo_js
    assert "localStorage" not in demo_js and "sessionStorage" not in demo_js
    for present in ("DEMO_MEMORIES", "DEMO_STARTERS", "interruptDemo",
                    "demoReply", "not a real person",
                    "your own clone, made by you"):
        assert present in demo_js, present
    # Demo needs no auth: it is reachable from the landing view
    # list, before any sign-in.
    assert '"demo"' in JS[JS.index("function show(view)"):JS.index("function show(view)") + 400]
