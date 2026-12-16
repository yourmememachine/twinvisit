"""Email one-time-code tests for TwinVisit: two-step sign-up
(email OTP) and the forgot-password flow. Codes are delivered
through the mailer's capture mode — never the network, and never
an API response. Run with the rest of the suite:
.venv/bin/python -m pytest -q"""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PW = "Str0ng!Pass-42"
PW2 = "newpassword456"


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


def _code_for(email, purpose):
    from app import mailer
    return [m for m in mailer.outbox if m["to"] == email and m["purpose"] == purpose][-1]["code"]


def _wrong_code(real):
    return "000000" if real != "000000" else "111111"


def _start(client, email="sam@example.com", password=PW):
    res = client.post("/api/auth/register", json={
        "email": email, "password": password, "display_name": "Sam", "age_confirmed": True})
    assert res.status_code == 201, res.text
    return res


def _verify(client, pending_id, code):
    return client.post("/api/auth/register/verify", json={"pending_id": pending_id, "code": code})


def _register_full(client, email="sam@example.com", password=PW):
    res = _start(client, email, password)
    done = _verify(client, res.json()["pending_id"], _code_for(email, "signup"))
    assert done.status_code == 201, done.text
    return done.json()["token"]


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _db_update(sql, params):
    from app import db
    conn = db.connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


# ----- sign-up: blocked until the code is verified -----

def test_no_account_or_session_before_otp(client):
    res = _start(client)
    body = res.json()
    assert "token" not in body and body["status"] == "otp_sent"
    # The code itself is never in the response.
    assert _code_for("sam@example.com", "signup") not in res.text
    # No usable account yet: sign-in fails, and there is no session.
    login = client.post("/api/auth/login", json={"email": "sam@example.com", "password": PW})
    assert login.status_code == 401
    assert client.get("/api/auth/me").status_code == 401


def test_verify_creates_account_and_session(client):
    res = _start(client)
    done = _verify(client, res.json()["pending_id"], _code_for("sam@example.com", "signup"))
    assert done.status_code == 201, done.text
    token = done.json()["token"]
    me = client.get("/api/auth/me", headers=_headers(token))
    assert me.status_code == 200 and me.json()["user"]["email"] == "sam@example.com"
    # And ordinary sign-in works from now on.
    login = client.post("/api/auth/login", json={"email": "sam@example.com", "password": PW})
    assert login.status_code == 200


def test_signup_wrong_code_rejected_and_account_stays_absent(client):
    res = _start(client)
    real = _code_for("sam@example.com", "signup")
    bad = _verify(client, res.json()["pending_id"], _wrong_code(real))
    assert bad.status_code == 400
    assert client.post("/api/auth/login", json={"email": "sam@example.com", "password": PW}).status_code == 401
    # One wrong try does not burn the real code.
    assert _verify(client, res.json()["pending_id"], real).status_code == 201


def test_signup_expired_code_rejected(client):
    res = _start(client)
    _db_update("UPDATE pending_registrations SET code_expires_at = 0 WHERE email = ?",
               ("sam@example.com",))
    out = _verify(client, res.json()["pending_id"], _code_for("sam@example.com", "signup"))
    assert out.status_code == 400 and "expired" in out.json()["detail"]


def test_signup_attempt_limit_kills_pending(client):
    res = _start(client)
    real = _code_for("sam@example.com", "signup")
    for _ in range(5):
        assert _verify(client, res.json()["pending_id"], _wrong_code(real)).status_code == 400
    # The pending registration is dead: even the right code fails.
    assert _verify(client, res.json()["pending_id"], real).status_code == 400
    assert client.post("/api/auth/login", json={"email": "sam@example.com", "password": PW}).status_code == 401


def test_signup_resend_cooldown_and_old_code_invalidated(client):
    res = _start(client)
    pending_id = res.json()["pending_id"]
    old = _code_for("sam@example.com", "signup")
    # Too soon: cooldown refuses.
    soon = client.post("/api/auth/register/resend", json={"pending_id": pending_id})
    assert soon.status_code == 429
    # After the cooldown, a fresh code is sent and the old one dies.
    _db_update("UPDATE pending_registrations SET code_sent_at = 0 WHERE email = ?",
               ("sam@example.com",))
    again = client.post("/api/auth/register/resend", json={"pending_id": pending_id})
    assert again.status_code == 200, again.text
    new = _code_for("sam@example.com", "signup")
    if new != old:
        # The resend invalidated the old code.
        assert _verify(client, pending_id, old).status_code == 400
    assert _verify(client, pending_id, new).status_code == 201


def test_signup_restart_replaces_pending_without_leaking(client):
    first = _start(client)
    second = _start(client)  # same shape, no hint a pending existed
    assert first.json().keys() == second.json().keys()
    assert first.json()["pending_id"] != second.json()["pending_id"]
    # The first pending handle is dead; the second one works.
    assert _verify(client, first.json()["pending_id"],
                   _code_for("sam@example.com", "signup")).status_code == 400
    assert _verify(client, second.json()["pending_id"],
                   _code_for("sam@example.com", "signup")).status_code == 201


def test_pending_password_is_stored_only_as_hash(client):
    _start(client)
    from app import db
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT password_hash FROM pending_registrations WHERE email = ?",
            ("sam@example.com",)).fetchone()
    finally:
        conn.close()
    assert row is not None and PW not in row["password_hash"] and "$" in row["password_hash"]


# ----- forgot password -----

GENERIC = {"detail": "If that email has an account, a code is on its way."}


def _request_reset(client, email):
    return client.post("/api/auth/password-reset/request", json={"email": email})


def _verify_reset(client, email, code, new_password=PW2):
    return client.post("/api/auth/password-reset/verify", json={
        "email": email, "code": code, "new_password": new_password})


def test_reset_request_generic_for_unknown_email(client):
    _register_full(client)
    known = _request_reset(client, "sam@example.com")
    unknown = _request_reset(client, "ghost@example.com")
    assert known.status_code == unknown.status_code == 200
    assert known.content == unknown.content  # byte-identical
    assert known.json() == GENERIC
    # No code was "sent" for the unknown email.
    from app import mailer
    assert [m for m in mailer.outbox if m["to"] == "ghost@example.com"] == []


def test_reset_wrong_and_expired_code_rejected(client):
    _register_full(client)
    _request_reset(client, "sam@example.com")
    real = _code_for("sam@example.com", "reset")
    assert _verify_reset(client, "sam@example.com", _wrong_code(real)).status_code == 400
    _db_update("UPDATE password_resets SET code_expires_at = 0 WHERE email = ?",
               ("sam@example.com",))
    out = _verify_reset(client, "sam@example.com", real)
    assert out.status_code == 400 and out.json() == {"detail": "That code is wrong or has expired."}
    # Password untouched by the failed attempts.
    assert client.post("/api/auth/login", json={"email": "sam@example.com", "password": PW}).status_code == 200


def test_reset_success_kills_sessions_and_old_password(client):
    token = _register_full(client)
    second = client.post("/api/auth/login", json={"email": "sam@example.com", "password": PW}).json()["token"]
    _request_reset(client, "sam@example.com")
    out = _verify_reset(client, "sam@example.com", _code_for("sam@example.com", "reset"))
    assert out.status_code == 200, out.text
    # Every old session is dead.
    assert client.get("/api/auth/me", headers=_headers(token)).status_code == 401
    assert client.get("/api/auth/me", headers=_headers(second)).status_code == 401
    # Old password fails, new password works.
    assert client.post("/api/auth/login", json={"email": "sam@example.com", "password": PW}).status_code == 401
    ok = client.post("/api/auth/login", json={"email": "sam@example.com", "password": PW2})
    assert ok.status_code == 200 and ok.json()["token"]


def test_reset_attempt_limit_kills_code(client):
    _register_full(client)
    _request_reset(client, "sam@example.com")
    real = _code_for("sam@example.com", "reset")
    for _ in range(5):
        assert _verify_reset(client, "sam@example.com", _wrong_code(real)).status_code == 400
    assert _verify_reset(client, "sam@example.com", real).status_code == 400
    assert client.post("/api/auth/login", json={"email": "sam@example.com", "password": PW}).status_code == 200


def test_reset_request_rate_limited_without_leaking(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_RESET_EMAIL_MAX", "2")
    _register_full(client)
    assert _request_reset(client, "sam@example.com").status_code == 200
    _db_update("UPDATE password_resets SET code_sent_at = 0 WHERE email = ?",
               ("sam@example.com",))
    assert _request_reset(client, "sam@example.com").status_code == 200
    assert _request_reset(client, "sam@example.com").status_code == 429
    # The same limit, keyed by the submitted string, applies to an
    # email with no account — the 429 itself reveals nothing.
    assert _request_reset(client, "ghost@example.com").status_code == 200
    assert _request_reset(client, "ghost@example.com").status_code == 200
    assert _request_reset(client, "ghost@example.com").status_code == 429


def test_reset_verify_rate_limited(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_RESET_VERIFY_IP_MAX", "3")
    _register_full(client)
    _request_reset(client, "sam@example.com")
    real = _code_for("sam@example.com", "reset")
    for _ in range(3):
        assert _verify_reset(client, "sam@example.com", _wrong_code(real)).status_code == 400
    assert _verify_reset(client, "sam@example.com", real).status_code == 429


def test_signup_verify_rate_limited(client, monkeypatch):
    monkeypatch.setenv("TWINVISIT_RL_OTP_VERIFY_IP_MAX", "3")
    res = _start(client)
    real = _code_for("sam@example.com", "signup")
    for _ in range(3):
        assert _verify(client, res.json()["pending_id"], _wrong_code(real)).status_code == 400
    assert _verify(client, res.json()["pending_id"], real).status_code == 429


# ----- mailer modes -----

def test_mailer_mode_selection(monkeypatch):
    from app import mailer
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("TWINVISIT_MAIL_MODE", raising=False)
    # Nothing configured and nothing chosen: NO silent log fallback.
    assert mailer.mode() == "unconfigured"
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    assert mailer.mode() == "smtp"
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    assert mailer.mode() == "capture"  # explicit mode wins
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "log")
    assert mailer.mode() == "log"  # log mode exists only when chosen


def test_mailer_unconfigured_fails_loudly(monkeypatch):
    from app import mailer
    mailer.outbox.clear()
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("TWINVISIT_MAIL_MODE", raising=False)
    with pytest.raises(mailer.MailDeliveryError):
        mailer.send_code("someone@example.com", "424242", "signup")
    assert mailer.outbox == []


def test_mailer_log_mode_marks_the_code_line(client, caplog, monkeypatch):
    import logging
    from app import mailer
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "log")
    mailer.outbox.clear()
    with caplog.at_level(logging.WARNING, logger="twinvisit"):
        mailer.send_code("someone@example.com", "424242", "signup")
    assert any("[EMAIL-OTP LOG MODE]" in r.message and "424242" in r.message
               for r in caplog.records)
    assert mailer.outbox == []  # log mode never fills the capture box
