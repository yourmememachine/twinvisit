"""Plans: Free 10 talk minutes total, Plus $7.99/mo or
$59.99/yr, Legacy Family $14.99/mo or $119.99/yr.

Production free caps are set explicitly here (conftest raises
them for the other suites). No real payment keys anywhere:
checkout-absent must say "opening soon", webhook signature
checks use a throwaway secret in the test environment only.
"""
import hashlib
import hmac
import io
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    # Production free-plan values.
    monkeypatch.setenv("TWINVISIT_FREE_MAX_CLONES", "1")
    monkeypatch.setenv("TWINVISIT_FREE_TALK_SECONDS", "600")
    monkeypatch.setenv("TWINVISIT_FREE_MAX_FAMILY", "1")
    monkeypatch.setenv("TWINVISIT_FREE_MAX_MEMORIES", "10")
    from app import db, mailer, ratelimit
    ratelimit.reset()
    mailer.outbox.clear()
    db.init_db()
    from app.main import app
    with TestClient(app) as c:
        yield c


def _register(client, email):
    res = client.post("/api/auth/register", json={
        "email": email, "password": "correct horse battery",
        "display_name": "Sam", "age_confirmed": True})
    assert res.status_code == 201, res.text
    from app import mailer
    code = [m for m in mailer.outbox
            if m["to"] == email and m["purpose"] == "signup"][-1]["code"]
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": code})
    assert done.status_code == 201, done.text
    return done.json()["token"]


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _clone(client, token, name="My Twin"):
    res = client.post("/api/clones", json={"name": name}, headers=_h(token))
    assert res.status_code == 201, res.text
    return res.json()


def _set_plan(email, plan="plus", exempt=0):
    from app import db
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE users SET plan = ?, plan_status = 'active', "
            "billing_exempt = ? WHERE email = ?", (plan, exempt, email))
        conn.commit()
    finally:
        conn.close()


def test_production_defaults():
    from app import billing
    assert billing.PLANS["plus"]["monthly_usd"] == 7.99
    assert billing.PLANS["plus"]["yearly_usd"] == 59.99
    assert billing.PLANS["plus"]["talk_seconds"] == 300 * 60
    assert billing.PLANS["legacy"]["monthly_usd"] == 14.99
    assert billing.PLANS["legacy"]["yearly_usd"] == 119.99
    assert billing.PLANS["legacy"]["talk_seconds"] == 900 * 60
    assert billing.PLANS["legacy"]["max_clones"] == 3
    assert billing.PLANS["legacy"]["max_family"] == 6
    assert billing.PLANS["plus"]["max_family"] == 2
    assert billing.EXTRA_PRICE_USD == 4.99
    assert billing.FREE_TALK_SECONDS_TOTAL == 10 * 60
    assert billing.FREE_MAX_CLONES == 1
    assert billing.FREE_MAX_FAMILY == 1
    assert billing.FREE_MAX_MEMORIES == 10


def test_plans_public_and_me_free(client):
    plans = client.get("/api/billing/plans").json()
    assert plans["headline"] == \
        "Start free. Continue for $5/month billed annually."
    assert plans["plus"]["monthly_usd"] == 7.99
    assert plans["plus"]["yearly_usd"] == 59.99
    assert plans["plus"]["talk_minutes"] == 300
    assert plans["legacy"]["talk_minutes"] == 900
    assert plans["free"]["talk_minutes"] == 10
    assert plans["extra_minutes"] == {"minutes": 100, "price_usd": 4.99}
    assert plans["payments_open"] is False
    token = _register(client, "free@example.com")
    me = client.get("/api/billing/me", headers=_h(token)).json()
    assert me["plan"] == "free"
    assert me["talk_minutes_remaining"] == 10
    assert me["limits"]["max_clones"] == 1


def test_free_one_twin_then_upgrade_prompt(client):
    token = _register(client, "one@example.com")
    _clone(client, token)
    res = client.post("/api/clones", json={"name": "Second"},
                      headers=_h(token))
    assert res.status_code == 402
    assert "$5/month billed annually" in res.json()["detail"]
    # Plus still includes 1 Twin; Legacy Family includes 3.
    _set_plan("one@example.com", plan="plus")
    assert client.post("/api/clones", json={"name": "Second"},
                       headers=_h(token)).status_code == 402
    _set_plan("one@example.com", plan="legacy")
    assert client.post("/api/clones", json={"name": "Second"},
                       headers=_h(token)).status_code == 201
    assert client.post("/api/clones", json={"name": "Third"},
                       headers=_h(token)).status_code == 201
    assert client.post("/api/clones", json={"name": "Fourth"},
                       headers=_h(token)).status_code == 402


def test_talk_metering_and_exhaustion(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_FREE_TALK_SECONDS", "10")
    token = _register(client, "talk@example.com")
    clone = _clone(client, token)
    res = client.post(f"/api/clones/{clone['id']}/chat",
                      json={"question": "hello"}, headers=_h(token))
    assert res.status_code == 200, res.text
    billing_view = res.json()["billing"]
    assert billing_view["talk_seconds_used"] >= 5
    assert billing_view["talk_minutes_remaining"] < 1
    # Burn the rest of the allowance directly, then chat refuses
    # with the upgrade prompt — no silent cut-off.
    from app import billing, db
    conn = db.connect()
    uid = conn.execute("SELECT id FROM users WHERE email = ?",
                       ("talk@example.com",)).fetchone()["id"]
    conn.close()
    billing.debit_talk(uid, 60)
    res = client.post(f"/api/clones/{clone['id']}/chat",
                      json={"question": "hello again"}, headers=_h(token))
    assert res.status_code == 402
    assert "My Twin" in res.json()["detail"]  # prompt names the Twin
    # Plus talks on within its 300 monthly minutes.
    _set_plan("talk@example.com")
    res = client.post(f"/api/clones/{clone['id']}/chat",
                      json={"question": "hello again"}, headers=_h(token))
    assert res.status_code == 200
    view = res.json()["billing"]
    assert view["plan"] == "plus" and view["talk_period"] == "month"
    assert 290 < view["talk_minutes_remaining"] <= 300


def test_owner_exempt_unlimited(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_FREE_TALK_SECONDS", "0")
    token = _register(client, "owner@example.com")
    _set_plan("owner@example.com", plan="free", exempt=1)
    clone = _clone(client, token)
    _clone(client, token, "Second Twin")
    res = client.post(f"/api/clones/{clone['id']}/chat",
                      json={"question": "hello"}, headers=_h(token))
    assert res.status_code == 200
    me = client.get("/api/billing/me", headers=_h(token)).json()
    assert me["exempt"] is True
    assert me["talk_minutes_remaining"] is None
    # Owner-email env exempts too.
    token2 = _register(client, "boss@example.com")
    monkeypatch.setenv("TWINVISIT_OWNER_EMAILS", "boss@example.com")
    me2 = client.get("/api/billing/me", headers=_h(token2)).json()
    assert me2["exempt"] is True


def test_family_and_memory_gates(client):
    token = _register(client, "fam@example.com")
    _register(client, "aunt@example.com")
    _register(client, "uncle@example.com")
    assert client.post("/api/connections",
                       json={"email": "aunt@example.com"},
                       headers=_h(token)).status_code == 201
    res = client.post("/api/connections",
                      json={"email": "uncle@example.com"}, headers=_h(token))
    assert res.status_code == 402
    clone = _clone(client, token)
    for i in range(10):
        res = client.post(f"/api/clones/{clone['id']}/memories",
                          json={"kind": "story", "title": f"S{i}",
                                "body": "once upon a time"},
                          headers=_h(token))
        assert res.status_code == 201, res.text
    res = client.post(f"/api/clones/{clone['id']}/memories",
                      json={"kind": "story", "title": "S11", "body": "more"},
                      headers=_h(token))
    assert res.status_code == 402
    _set_plan("fam@example.com")
    assert client.post("/api/connections",
                       json={"email": "uncle@example.com"},
                       headers=_h(token)).status_code == 201
    assert client.post(f"/api/clones/{clone['id']}/memories",
                       json={"kind": "story", "title": "S11", "body": "more"},
                       headers=_h(token)).status_code == 201


def test_checkout_absent_is_honest(client):
    token = _register(client, "pay@example.com")
    res = client.post("/api/billing/checkout", json={}, headers=_h(token))
    assert res.status_code == 503
    assert "opening soon" in res.json()["detail"]
    me = client.get("/api/billing/me", headers=_h(token)).json()
    assert me["plan"] == "free"  # never a pretend upgrade


def test_checkout_with_keys_creates_session(client, monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_throwaway")
    monkeypatch.setenv("STRIPE_PRICE_PLUS_YEARLY", "price_throwaway")
    from app import billing
    seen = {}

    def fake_post(path, fields):
        seen["path"] = path
        seen["fields"] = fields
        return {"url": "https://checkout.example/session"}

    monkeypatch.setattr(billing, "_stripe_post", fake_post)
    token = _register(client, "buyer@example.com")
    res = client.post("/api/billing/checkout",
                      json={"plan": "plus", "interval": "year"},
                      headers=_h(token))
    assert res.status_code == 200, res.text
    assert res.json()["url"].startswith("https://")
    assert seen["path"] == "/v1/checkout/sessions"
    assert seen["fields"]["mode"] == "subscription"
    assert seen["fields"]["line_items[0][price]"] == "price_throwaway"
    assert "sk_test" not in res.text


def _signed(payload: bytes, secret: str, stamp=None):
    stamp = int(time.time()) if stamp is None else stamp
    sig = hmac.new(secret.encode(), f"{stamp}.".encode() + payload,
                   hashlib.sha256).hexdigest()
    return f"t={stamp},v1={sig}"


def test_webhook_signature_and_upgrade(client, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_throwaway")
    token = _register(client, "hook@example.com")
    from app import db
    conn = db.connect()
    uid = conn.execute("SELECT id FROM users WHERE email = ?",
                       ("hook@example.com",)).fetchone()["id"]
    conn.close()
    event = {"id": "evt_1", "type": "checkout.session.completed",
             "data": {"object": {"client_reference_id": str(uid),
                                 "payment_status": "paid",
                                 "customer": "cus_1",
                                 "subscription": "sub_1",
                                 "metadata": {"plan": "legacy",
                                              "interval": "year"}}}}
    payload = json.dumps(event).encode()
    # Bad signature refused, plan unchanged.
    res = client.post("/api/billing/webhook", content=payload,
                      headers={"stripe-signature": "t=1,v1=bad"})
    assert res.status_code == 400
    assert client.get("/api/billing/me",
                      headers=_h(token)).json()["plan"] == "free"
    # Good signature upgrades; replay is a duplicate no-op.
    headers = {"stripe-signature": _signed(payload, "whsec_throwaway")}
    res = client.post("/api/billing/webhook", content=payload,
                      headers=headers)
    assert res.status_code == 200 and res.json()["outcome"] == "legacy"
    me = client.get("/api/billing/me", headers=_h(token)).json()
    assert me["plan"] == "legacy" and me["billing_interval"] == "year"
    assert me["limits"]["max_clones"] == 3
    assert me["limits"]["max_family"] == 6
    res = client.post("/api/billing/webhook", content=payload,
                      headers=headers)
    assert res.json()["outcome"] == "duplicate"
    # Subscription deleted downgrades back to free.
    event2 = {"id": "evt_2", "type": "customer.subscription.deleted",
              "data": {"object": {"id": "sub_1", "customer": "cus_1",
                                  "metadata": {"user_id": str(uid)}}}}
    payload2 = json.dumps(event2).encode()
    res = client.post(
        "/api/billing/webhook", content=payload2,
        headers={"stripe-signature": _signed(payload2, "whsec_throwaway")})
    assert res.json()["outcome"] == "free"
    assert client.get("/api/billing/me",
                      headers=_h(token)).json()["plan"] == "free"


def test_webhook_unconfigured_and_cancel_free(client):
    res = client.post("/api/billing/webhook", content=b"{}",
                      headers={"stripe-signature": "t=1,v1=x"})
    assert res.status_code == 503
    token = _register(client, "cancel@example.com")
    res = client.post("/api/billing/cancel", json={}, headers=_h(token))
    assert res.status_code == 409


def test_pricing_ui_present():
    html = (ROOT / "static/index.html").read_text()
    js = (ROOT / "static/app.js").read_text()
    assert "10 minutes free" in html
    assert "Start free. Continue for $5/month billed annually." in html
    assert "$7.99" in html and "$59.99" in html
    assert "$14.99" in html and "$119.99" in html
    assert "$4.99 per 100" in html
    assert "Export your memories" in html or "export your memories" in html
    assert 'id="view-plans"' in html
    assert "talk_minutes_remaining" in js
    assert "PRICE_I18N" in js
    for code in ("hi-IN", "te-IN", "zh-CN", "ar-SA"):
        assert code in js.split("PRICE_I18N")[1].split("};")[0]
    assert "twinvisit-shell-v100" in (ROOT / "static/sw.js").read_text()
    # No payment secrets in the repo surface.
    for path in ("app/billing.py", "static/app.js", "static/index.html"):
        text = (ROOT / path).read_text()
        assert "sk_live" not in text and "whsec_" not in text


def test_two_minute_warning_and_extra_minutes(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_FREE_TALK_SECONDS", "600")
    token = _register(client, "warn@example.com")
    from app import billing, db
    conn = db.connect()
    uid = conn.execute("SELECT id FROM users WHERE email = ?",
                       ("warn@example.com",)).fetchone()["id"]
    conn.close()
    billing.debit_talk(uid, 500)  # 100s left: inside the warning
    me = client.get("/api/billing/me", headers=_h(token)).json()
    assert me["talk_warning"] is True
    assert me["talk_minutes_remaining"] == 1.7
    # Extra-minutes checkout absent keys: honest opening soon.
    res = client.post("/api/billing/checkout",
                      json={"plan": "extra", "interval": "once"},
                      headers=_h(token))
    assert res.status_code == 503
    # Webhook for extra minutes adds 100 minutes of balance.
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_throwaway")
    event = {"id": "evt_extra", "type": "checkout.session.completed",
             "data": {"object": {"client_reference_id": str(uid),
                                 "payment_status": "paid",
                                 "customer": "cus_x",
                                 "metadata": {"plan": "extra"}}}}
    payload = json.dumps(event).encode()
    res = client.post(
        "/api/billing/webhook", content=payload,
        headers={"stripe-signature": _signed(payload, "whsec_throwaway")})
    assert res.json()["outcome"] == "extra"
    me = client.get("/api/billing/me", headers=_h(token)).json()
    assert me["extra_talk_seconds"] == 100 * 60
    assert me["talk_warning"] is False
