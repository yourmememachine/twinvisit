"""v135 (owner): Messages text-only — no people-call UI anywhere
visible; no Plans/pricing UI anywhere visible; billing dormant,
no metering prompt blocks use. Maya/clone Talk unchanged."""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HTML = (ROOT / "static/index.html").read_text()
JS = (ROOT / "static/app.js").read_text()


def test_no_people_call_ui_in_dom():
    for needle in ("social-call-video", "social-call-audio",
                   "social-call-overlay", "social-call-accept",
                   "social-call-end", "social-call-mute",
                   "social-call-camera", "social-call-speaker",
                   "social-test-call-btn", "social-test-call-note",
                   "Test audio call", "Call test", "Voice call",
                   "Video call"):
        assert needle not in HTML, needle
    # Messages text surface intact.
    for needle in ('id="social-input"', 'id="social-send"',
                   'id="social-attach"', 'id="social-voice"',
                   'id="social-new-group"', 'id="social-settings-btn"',
                   'id="social-peer-sub"'):
        assert needle in HTML, needle
    assert "const SOCIAL_CALLS_ENABLED = false" in JS
    incoming = JS.split("function startIncomingCallPolling")[1]
    assert incoming.index("if (!SOCIAL_CALLS_ENABLED) return;") < \
        incoming.index("setInterval")
    start = JS.split("async function startSocialCall")[1]
    assert "if (!SOCIAL_CALLS_ENABLED) return;" in start[:200]
    assert "new messages and calls" not in JS


def test_no_pricing_ui_in_dom():
    for needle in ('id="view-plans"', "See plans", "plan-buy",
                   "Your plan", "settings-plan-line", "chat-plan-line",
                   "$5/month", "$7.99", "$59.99", "$14.99", "$119.99",
                   "$4.99", "Extra minutes", "Payments opening soon"):
        assert needle not in HTML, needle
    assert "const PRICING_UI_ENABLED = false" in JS
    assert 'if (view === "plans") view = "home"' in JS
    assert 'show("plans")' not in JS.split("const PRICING_UI_ENABLED")[0]
    # Maya Call / clone Talk are the product, untouched.
    assert 'id="maya-tab-call"' in HTML and 'id="demo-talk"' in HTML


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    monkeypatch.delenv("TWINVISIT_BILLING_ENFORCEMENT", raising=False)
    # Even production-tight caps must not block while dormant.
    monkeypatch.setenv("TWINVISIT_FREE_MAX_CLONES", "1")
    monkeypatch.setenv("TWINVISIT_FREE_TALK_SECONDS", "0")
    from app import db, mailer, ratelimit
    ratelimit.reset()
    mailer.outbox.clear()
    db.init_db()
    from app.main import app
    with TestClient(app) as c:
        yield c


def test_billing_dormant_nothing_blocks(client):
    res = client.post("/api/auth/register", json={
        "email": "free@example.com", "password": "correct horse battery",
        "display_name": "Sam", "age_confirmed": True})
    assert res.status_code == 201, res.text
    from app import mailer
    code = [m for m in mailer.outbox
            if m["to"] == "free@example.com"
            and m["purpose"] == "signup"][-1]["code"]
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": code})
    assert done.status_code == 201, done.text
    h = {"Authorization": f"Bearer {done.json()['token']}"}
    # Second Twin: no 402 upgrade prompt.
    c1 = client.post("/api/clones", json={"name": "One"}, headers=h)
    assert c1.status_code == 201, c1.text
    c2 = client.post("/api/clones", json={"name": "Two"}, headers=h)
    assert c2.status_code == 201, c2.text
    # Talk with zero allowance: no metering block.
    chat = client.post(f"/api/clones/{c1.json()['id']}/chat",
                       json={"question": "hello"}, headers=h)
    assert chat.status_code == 200, chat.text
    me = client.get("/api/billing/me", headers=h).json()
    assert me["exempt"] is True and me["talk_minutes_remaining"] is None


def test_shell_135():
    assert "SHELL_VERSION = 136" in (ROOT / "app/main.py").read_text()
    assert "SHELL_VERSION = 136" in JS
    assert "twinvisit-shell-v136" in (ROOT / "static/sw.js").read_text()
    assert "/app.js?v=136" in HTML and "/style.css?v=136" in HTML
