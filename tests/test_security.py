"""Security battery for TwinVisit: attack tests for auth abuse,
injection, cross-site scripting, access control, file handling,
web hardening, and consent/age bypasses. Every test here is an
attack that must FAIL. Run with the rest of the suite:
.venv/bin/python -m pytest -q"""
import io
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

def _real_wav(seconds=0.5, rate=8000):
    """A real, minimal PCM WAV (silence) — uploads now enforce a
    minimum size and, for WAV, a minimum duration, so the old
    header-only stub bytes no longer pass as a voice sample."""
    import struct
    data = b"\x00\x00" * int(seconds * rate)
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
            + b"fmt " + struct.pack("<I", 16) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)


WAV_BYTES = _real_wav()
SQLI = ["' OR '1'='1", "' OR 1=1 --", "'; DROP TABLE users; --", "' UNION SELECT * FROM users --", "1; DELETE FROM clones"]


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


def _register(client, email="sam@example.com", password="Str0ng!Pass-42", **extra):
    body = {"email": email, "password": password, "display_name": "Sam", "age_confirmed": True}
    body.update(extra)
    res = client.post("/api/auth/register", json=body)
    assert res.status_code == 201, res.text
    from app import mailer
    code = [m for m in mailer.outbox if m["to"] == email and m["purpose"] == "signup"][-1]["code"]
    done = client.post("/api/auth/register/verify", json={"pending_id": res.json()["pending_id"], "code": code})
    assert done.status_code == 201, done.text
    return done.json()["token"]


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _make_clone(client, token, name="My Clone"):
    res = client.post("/api/clones", json={"name": name, "look": "Ocean Glow"}, headers=_headers(token))
    assert res.status_code == 201, res.text
    return res.json()


def _upload(client, token, clone, data=WAV_BYTES, phrase=None):
    files = {"file": ("sample.wav", io.BytesIO(data), "audio/wav")}
    form = {"phrase": clone["consent_phrase"] if phrase is None else phrase, "recorded_in_browser": "true"}
    return client.post(f"/api/clones/{clone['id']}/voice-sample", files=files, data=form, headers=_headers(token))


def _two_users(client):
    return _register(client, "one@example.com"), _register(client, "two@example.com")


# ----- auth abuse -----

def test_login_unknown_email_and_wrong_password_are_identical(client):
    _register(client)
    unknown = client.post("/api/auth/login", json={"email": "ghost@example.com", "password": "Str0ng!Pass-42"})
    wrong = client.post("/api/auth/login", json={"email": "sam@example.com", "password": "wrongwrong"})
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json() == wrong.json()


def test_login_unknown_email_still_pays_password_hash_cost(client, monkeypatch):
    # Timing must not reveal whether the account exists: the sign-in
    # path runs a password verification even for unknown emails.
    from app import auth
    calls = []
    real = auth.verify_password
    monkeypatch.setattr(auth, "verify_password", lambda pw, stored: calls.append(stored) or real(pw, stored))
    res = client.post("/api/auth/login", json={"email": "ghost@example.com", "password": "Str0ng!Pass-42"})
    assert res.status_code == 401
    assert calls, "no password verification ran for an unknown email"


def test_token_tampering_and_fixation_fail(client):
    token = _register(client)
    for bad in ["x" * 43, token[:10], token + "extra", "attacker-chosen-token"]:
        assert client.get("/api/auth/me", headers=_headers(bad)).status_code == 401, bad
    assert client.get("/api/auth/me", headers={"Authorization": token}).status_code == 401  # no scheme


def test_forwarded_for_rotation_cannot_multiply_register_limit(client, monkeypatch):
    # The client key is the connection's peer address, never a
    # forwarding header (the server is run without proxy-header
    # trust), so rotating X-Forwarded-For changes nothing: the
    # per-source cap still counts every request. A platform-wide
    # cap used to stand as a second line of defence here; it was
    # removed because it let garbage traffic freeze sign-ups for
    # everyone — the peer-address key is the real defence.
    monkeypatch.setenv("TWINVISIT_RL_REGISTER_MAX", "3")
    for i in range(3):
        res = client.post(
            "/api/auth/register",
            json={"email": f"rot{i}@example.com", "password": "Str0ng!Pass-42", "age_confirmed": True},
            headers={"X-Forwarded-For": f"203.0.113.{i}"},
        )
        assert res.status_code == 201, res.text
    res = client.post(
        "/api/auth/register",
        json={"email": "rot3@example.com", "password": "Str0ng!Pass-42", "age_confirmed": True},
        headers={"X-Forwarded-For": "203.0.113.99"},
    )
    assert res.status_code == 429


# ----- injection -----

def test_sql_injection_everywhere_fails(client):
    token = _register(client)
    for payload in SQLI:
        res = client.post("/api/auth/login", json={"email": payload, "password": payload})
        assert res.status_code in (401, 422), payload
    clone = _make_clone(client, token, name=SQLI[2])
    assert clone["name"] == SQLI[2]  # stored as inert text
    assert client.get("/api/clones/1 OR 1=1", headers=_headers(token)).status_code == 422
    # Tables intact: the account and clone still work afterwards.
    assert client.get("/api/clones", headers=_headers(token)).status_code == 200
    assert client.post("/api/auth/login", json={"email": "sam@example.com", "password": "Str0ng!Pass-42"}).status_code == 200


def test_control_characters_and_export_forgery_rejected(client):
    token = _register(client)
    for bad_name in ["a\x00b", "line\nbreak", "carriage\rreturn"]:
        res = client.post("/api/clones", json={"name": bad_name}, headers=_headers(token))
        assert res.status_code == 422, repr(bad_name)
    res = client.post("/api/auth/register", json={
        "email": "nul\x00@example.com", "password": "Str0ng!Pass-42", "age_confirmed": True})
    assert res.status_code == 422
    clone = _make_clone(client, token)
    assert _upload(client, token, clone).status_code == 200
    # Paragraph breaks are legitimate in a talk line since the
    # long-text relaxation — but every other control character is
    # still refused, in talks as everywhere.
    multiline = "real\n[1999-01-01 00:00:00] second paragraph"
    assert client.post(f"/api/clones/{clone['id']}/talks", json={"text": multiline},
                       headers=_headers(token)).status_code == 201
    for bad_text in ["nul\x00byte", "bell\x07ring"]:
        assert client.post(f"/api/clones/{clone['id']}/talks", json={"text": bad_text},
                           headers=_headers(token)).status_code == 422, repr(bad_text)
    # A carriage return is the one exception: pasted text arrives
    # with CRLF endings, so it is normalised to a newline, not
    # refused.
    crlf = client.post(f"/api/clones/{clone['id']}/talks", json={"text": "one\r\ntwo"},
                       headers=_headers(token))
    assert crlf.status_code == 201 and crlf.json()["text"] == "one\ntwo"
    assert client.post(f"/api/clones/{clone['id']}/talks", json={"text": "   "},
                       headers=_headers(token)).status_code == 422
    assert client.post("/api/clones", json={"name": "   "}, headers=_headers(token)).status_code == 422


def test_legit_unicode_text_still_works(client):
    token = _register(client)
    clone = _make_clone(client, token, name="Clone — café \U0001f600")
    assert clone["name"].startswith("Clone")


# ----- cross-site scripting -----

def test_api_responses_are_json_and_never_leak_secrets(client):
    token = _register(client)
    clone = _make_clone(client, token, name="<img src=x onerror=alert(1)>")
    me = client.get("/api/auth/me", headers=_headers(token))
    assert me.headers["content-type"].startswith("application/json")
    blob = me.text + client.get("/api/clones", headers=_headers(token)).text
    assert "password_hash" not in blob and "600000" not in blob and token not in client.get(
        "/api/clones", headers=_headers(_register(client, "other@example.com"))).text


# ----- access control -----

def test_idor_on_every_clone_surface(client):
    t1, t2 = _two_users(client)
    clone = _make_clone(client, t1)
    assert _upload(client, t1, clone).status_code == 200
    talk = client.post(f"/api/clones/{clone['id']}/talks", json={"text": "mine"}, headers=_headers(t1)).json()
    cid = clone["id"]
    assert client.patch(f"/api/clones/{cid}", json={"pitch": 1.2}, headers=_headers(t2)).status_code == 404
    assert client.get(f"/api/clones/{cid}/voice-sample", headers=_headers(t2)).status_code == 404
    assert client.get(f"/api/clones/{cid}/talks/export", headers=_headers(t2)).status_code == 404
    assert client.post(f"/api/clones/{cid}/talks", json={"text": "intrusion"}, headers=_headers(t2)).status_code == 404
    assert client.post(f"/api/clones/{cid}/voice-sample", files={"file": ("s.wav", io.BytesIO(WAV_BYTES), "audio/wav")},
                       data={"phrase": clone["consent_phrase"], "recorded_in_browser": "true"},
                       headers=_headers(t2)).status_code == 404
    assert client.delete(f"/api/talks/{talk['id']}", headers=_headers(t2)).status_code == 404


def test_mass_assignment_cannot_change_owner_status_or_phrase(client):
    token = _register(client)
    clone = _make_clone(client, token)
    res = client.patch(
        f"/api/clones/{clone['id']}",
        json={"pitch": 1.5, "user_id": 999, "status": "active", "consent_phrase": "hacked phrase",
              "voice_sample_path": "/etc/passwd", "is_admin": True, "id": 999},
        headers=_headers(token),
    )
    assert res.status_code == 200
    after = client.get(f"/api/clones/{clone['id']}", headers=_headers(token)).json()
    assert after["user_id"] != 999 and after["id"] == clone["id"]
    assert after["status"] == "draft" and after["consent_phrase"] == clone["consent_phrase"]
    assert after["has_voice_sample"] is False


def test_method_tampering_and_forced_browsing(client):
    token = _register(client)
    clone = _make_clone(client, token)
    assert client.put(f"/api/clones/{clone['id']}", json={"name": "x"}, headers=_headers(token)).status_code == 405
    assert client.delete("/api/auth/login", headers=_headers(token)).status_code == 405
    assert client.request("TRACE", "/api/clones", headers=_headers(token)).status_code == 405
    for path in ["/admin", "/debug", "/.git/config", "/.env", "/api/admin", "/metrics",
                 "/data/clonemelive.db", "/app/main.py", "/static/../app/main.py"]:
        assert client.get(path).status_code == 404, path


# ----- files -----

def test_polyglot_sample_download_is_inert_attachment(client):
    token = _register(client)
    clone = _make_clone(client, token)
    polyglot = WAV_BYTES + b"<script>alert(1)</script>"
    assert _upload(client, token, clone, data=polyglot).status_code == 200
    got = client.get(f"/api/clones/{clone['id']}/voice-sample", headers=_headers(token))
    assert got.status_code == 200
    assert got.headers["content-type"].startswith("audio/")
    assert got.headers["content-disposition"].startswith("attachment")
    assert got.headers["x-content-type-options"] == "nosniff"


def test_oversized_bodies_refused_before_parsing(client):
    big_json = b'{"email":"a@b.com","password":"Str0ng!Pass-42","pad":"' + b"x" * (100 * 1024) + b'"}'
    res = client.post("/api/auth/login", content=big_json, headers={"Content-Type": "application/json"})
    assert res.status_code == 413
    token = _register(client)
    clone = _make_clone(client, token)
    big_sample = WAV_BYTES + b"\x00" * (7 * 1024 * 1024)
    assert _upload(client, token, clone, data=big_sample).status_code == 413


def test_unbounded_fields_capped(client):
    assert client.post("/api/auth/register", json={
        "email": "a@b.com", "password": "p" * 129, "age_confirmed": True}).status_code == 422
    assert client.post("/api/auth/register", json={
        "email": "a@b.com", "password": "Str0ng!Pass-42", "display_name": "n" * 81,
        "age_confirmed": True}).status_code == 422
    token = _register(client)
    assert client.post("/api/clones", json={"name": "ok", "look": "L" * 61},
                       headers=_headers(token)).status_code == 422


def test_clone_quota_holds_under_parallel_requests(client, tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_MAX_CLONES_PER_USER", "3")
    token = _register(client)
    _make_clone(client, token, "Seed 1")
    _make_clone(client, token, "Seed 2")

    def attempt(i):
        with TestClient(client.app) as tc:
            return tc.post("/api/clones", json={"name": f"racer{i}"}, headers=_headers(token)).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(attempt, range(8)))
    assert codes.count(201) == 1, codes
    total = client.get("/api/clones", headers=_headers(token)).json()["clones"]
    assert len(total) == 3


# ----- web hardening -----

def test_no_cors_reads_and_no_cookie_csrf_surface(client):
    res = client.get("/", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in res.headers
    pre = client.options("/api/clones", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in pre.headers
    # Auth is a bearer header, not a cookie: a cross-site form post
    # carries no credentials and is refused.
    form = client.post("/api/clones", data={"name": "forged"}, headers={"Cookie": "session=attacker"})
    assert form.status_code == 401


def test_authenticated_responses_are_no_store_and_docs_hidden(client):
    token = _register(client)
    for path in ["/api/auth/me", "/api/clones"]:
        res = client.get(path, headers=_headers(token))
        assert res.headers.get("cache-control") == "no-store", path
    for path in ["/docs", "/redoc", "/openapi.json"]:
        assert client.get(path).status_code == 404, path
    missing = client.get("/definitely-not-here")
    assert missing.headers["x-frame-options"] == "DENY"
    assert missing.headers["x-content-type-options"] == "nosniff"


def test_malformed_json_is_a_clean_422(client):
    res = client.post("/api/auth/login", content=b'{"email": broken',
                      headers={"Content-Type": "application/json"})
    assert res.status_code == 422
    assert "Traceback" not in res.text and "uvicorn" not in res.text.lower()


# ----- consent / age bypass -----

def test_consent_cross_clone_phrase_replay_fails(client):
    token = _register(client)
    a = _make_clone(client, token, "Clone A")
    b = _make_clone(client, token, "Clone B")
    assert _upload(client, token, b, phrase=a["consent_phrase"]).status_code == 400
    still = client.get(f"/api/clones/{b['id']}", headers=_headers(token)).json()
    assert still["status"] == "draft" and still["has_voice_sample"] is False


def test_age_gate_direct_api_bypass_fails(client):
    for body in [
        {"email": "kid@example.com", "password": "Str0ng!Pass-42"},
        {"email": "kid@example.com", "password": "Str0ng!Pass-42", "age_confirmed": False},
        {"email": "kid@example.com", "password": "Str0ng!Pass-42", "age_confirmed": 0},
    ]:
        assert client.post("/api/auth/register", json=body).status_code == 422, body
