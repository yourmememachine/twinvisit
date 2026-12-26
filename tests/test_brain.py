"""The clone's brain: world answers in persona, honestly grounded.

With no free-tier key configured the chat keeps today's
memory-only behaviour. With a key (mocked here — no real key, no
network), world questions are answered in persona, personal facts
stay grounded in saved memories, and news questions carry today's
headlines into the prompt.
"""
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
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    from app import db, mailer, ratelimit
    ratelimit.reset()
    mailer.outbox.clear()
    db.init_db()
    from app.main import app
    with TestClient(app) as c:
        yield c


def _register(client, email):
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


def _clone_with_memory(client, token):
    clone = client.post("/api/clones", json={"name": "Alex"},
                        headers=_h(token)).json()
    client.post(f"/api/clones/{clone['id']}/memories", json={
        "kind": "qa", "title": "", "body": "",
        "question": "What do you say about family?",
        "answer": "Family first, always. That is the rule.",
        "language": None, "event_date": None}, headers=_h(token))
    return clone


def _chat(client, token, clone_id, question):
    return client.post(f"/api/clones/{clone_id}/chat",
                       json={"question": question}, headers=_h(token))


def test_no_key_means_memory_only_fallback(client):
    tok = _register(client, "a@example.com")
    clone = _clone_with_memory(client, tok)
    out = _chat(client, tok, clone["id"], "Why is the sky blue?").json()
    assert out["source"] == "fallback"
    assert out["brain_configured"] is False
    assert "saved" in out["answer"]


def test_gemini_brain_answers_world_question_in_persona(client, monkeypatch):
    from app import brain
    seen = {}

    def fake_post(url, payload, headers):
        seen["url"] = url
        seen["system"] = payload["systemInstruction"]["parts"][0]["text"]
        seen["question"] = payload["contents"][0]["parts"][0]["text"]
        seen["key_header"] = headers.get("x-goog-api-key")
        return {"candidates": [{"content": {"parts": [
            {"text": "Sunlight scatters in the air, and blue scatters most. "
                     "That is why the sky looks blue to us."}]}}]}

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.setattr(brain, "_post_json", fake_post)
    tok = _register(client, "a@example.com")
    clone = _clone_with_memory(client, tok)
    out = _chat(client, tok, clone["id"], "Why is the sky blue?").json()
    assert out["source"] == "brain"
    assert out["brain_configured"] is True
    assert "blue scatters most" in out["answer"]
    # Persona + grounding rules + memories ride in the prompt.
    assert "You are Alex" in seen["system"]
    assert "never invent a memory" in seen["system"]
    assert "not a human and not alive" in seen["system"]
    assert "Family first, always" in seen["system"]
    assert seen["key_header"] == "test-key-not-real"
    # A saved-memory match still wins over the brain.
    out2 = _chat(client, tok, clone["id"], "Tell me about family").json()
    assert out2["source"] == "memory"
    assert out2["answer"] == "Family first, always. That is the rule."


def test_groq_brain_and_news_headlines_in_prompt(client, monkeypatch):
    from app import brain
    seen = {}

    def fake_post(url, payload, headers):
        seen["url"] = url
        seen["system"] = payload["messages"][0]["content"]
        return {"choices": [{"message": {"content":
            "The big story today is the summit. Leaders agreed on trade."}}]}

    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    monkeypatch.setattr(brain, "_post_json", fake_post)
    monkeypatch.setattr(brain, "_gemini_key", lambda: None)
    monkeypatch.setattr(brain, "web_search", lambda q, limit=6: [])
    monkeypatch.setattr(brain, "fetch_headlines",
                        lambda limit=12, question="": ["Summit reaches trade deal — leaders sign"])
    tok = _register(client, "a@example.com")
    clone = _clone_with_memory(client, tok)
    out = _chat(client, tok, clone["id"],
                "What is happening in the news today?").json()
    assert out["source"] == "brain"
    assert "summit" in out["answer"].lower()
    assert "api.groq.com" in seen["url"]
    assert "Live internet results" in seen["system"]
    assert "Summit reaches trade deal" in seen["system"]


def test_brain_failure_falls_back_honestly(client, monkeypatch):
    from app import brain

    def boom(url, payload, headers):
        raise OSError("network down")

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.setattr(brain, "_post_json", boom)
    tok = _register(client, "a@example.com")
    clone = _clone_with_memory(client, tok)
    out = _chat(client, tok, clone["id"], "Why is the sky blue?").json()
    assert out["source"] == "fallback"
    assert "saved" in out["answer"]


def test_news_detection_and_rss_parse(monkeypatch):
    from app import brain
    assert brain.is_news_question("What happened in the election today?")
    assert not brain.is_news_question("What is my favourite food?")
    rss = b"""<?xml version="1.0"?><rss><channel>
      <item><title>Big story</title><description>Details here</description></item>
      <item><title>Second story</title><description></description></item>
    </channel></rss>"""
    monkeypatch.setattr(brain, "_live_cache", lambda: {})
    monkeypatch.setattr(brain, "_fetch_url", lambda url, timeout=8: rss)
    brain._NEWS_CACHE.update(at=0.0, headlines=[])
    headlines = brain.fetch_headlines()
    assert headlines[0].endswith("Big story — Details here") and "·" in headlines[0]
    assert any("Second story" in h for h in headlines)
