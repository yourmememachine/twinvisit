"""TwinVisit Brain API: our own key, rotation behind it."""
import hashlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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


def _token(client, email="brain@example.com"):
    from app import mailer
    res = client.post("/api/auth/register", json={
        "email": email, "password": PW,
        "display_name": "Alex", "age_confirmed": True})
    code = [m for m in mailer.outbox if m["to"] == email][-1]["code"]
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": code})
    return done.json()["token"]


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _key(client, token):
    res = client.post("/api/brain/keys", json={"name": "test"},
                      headers=_h(token))
    assert res.status_code == 200, res.text
    return res.json()


def test_brain_api_requires_auth(client):
    assert client.post("/api/brain/chat",
                       json={"message": "hi"}).status_code == 401
    assert client.post("/api/brain/chat", json={"message": "hi"},
                       headers=_h("tv_live_wrong")).status_code == 401
    assert client.get("/api/brain/docs").status_code == 401


def test_key_shown_once_stored_hashed(client):
    token = _token(client)
    made = _key(client, token)
    assert made["key"].startswith("tv_live_")
    listed = client.get("/api/brain/keys", headers=_h(token)).json()["keys"]
    assert listed[0]["prefix"] == made["key"][:16]
    assert made["key"] not in str(listed)
    from app import db
    conn = db.connect()
    try:
        row = conn.execute("SELECT key_hash FROM brain_api_keys").fetchone()
    finally:
        conn.close()
    assert row["key_hash"] == hashlib.sha256(
        made["key"].encode()).hexdigest()
    assert made["key"] not in row["key_hash"]


def test_brain_chat_instant_correct_no_provider_names(client):
    token = _token(client)
    key = _key(client, token)["key"]
    res = client.post("/api/brain/chat",
                      json={"message": "What is the capital of India?"},
                      headers=_h(key))
    assert res.status_code == 200, res.text
    body = res.json()
    assert "New Delhi" in body["answer"]
    assert body["model"] == "twinvisit-brain-1"
    for name in ("gemini", "groq", "openrouter", "api_key", "tv_live_"):
        assert name not in str(body).lower()


def test_openai_compatible_and_models(client):
    token = _token(client)
    key = _key(client, token)["key"]
    res = client.post("/v1/chat/completions", json={
        "model": "twinvisit-brain-1",
        "messages": [{"role": "user",
                      "content": "What is the largest planet?"}]},
        headers=_h(key))
    assert res.status_code == 200, res.text
    assert "Jupiter" in res.json()["choices"][0]["message"]["content"]
    models = client.get("/v1/models", headers=_h(key)).json()
    assert models["data"][0]["id"] == "twinvisit-brain-1"


def test_session_token_works_and_revoked_key_dies(client):
    token = _token(client)
    made = _key(client, token)
    ok = client.post("/api/brain/chat", json={"message": "2 plus 2"},
                     headers=_h(token))
    assert ok.status_code == 200 and "4" in ok.json()["answer"]
    assert client.delete(f"/api/brain/keys/{made['id']}",
                         headers=_h(token)).status_code == 200
    dead = client.post("/api/brain/chat", json={"message": "hi"},
                       headers=_h(made["key"]))
    assert dead.status_code == 401


def test_docs_internal_with_auth(client):
    token = _token(client)
    res = client.get("/api/brain/docs", headers=_h(token))
    assert res.status_code == 200
    assert "/api/brain/chat" in res.text
    assert "tv_live_" in res.text  # placeholder only, no real key
