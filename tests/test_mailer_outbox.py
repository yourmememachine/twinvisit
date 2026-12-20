"""Mail outbox relay: SMTP failure queues, sender drains."""
import json
import os
import stat

import pytest

from app import mailer


@pytest.fixture
def smtp_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "smtp")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.delenv("TWINVISIT_MAIL_NO_QUEUE", raising=False)
    outbox = tmp_path / "mail-outbox.jsonl"
    monkeypatch.setenv("TWINVISIT_MAIL_OUTBOX", str(outbox))
    return outbox


def _fail(monkeypatch):
    def boom(msg):
        raise mailer.MailDeliveryError("blocked")
    monkeypatch.setattr(mailer, "_send_smtp_message", boom)


def _entries(path):
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def test_code_queued_on_smtp_failure(smtp_env, monkeypatch):
    _fail(monkeypatch)
    mailer.send_code("a@example.com", "12345", "reset")  # must not raise
    entries = _entries(smtp_env)
    assert len(entries) == 1
    assert entries[0]["to"] == "a@example.com"
    assert entries[0]["purpose"] == "reset"
    assert "12345" in entries[0]["body"]
    assert entries[0]["attempts"] == 0 and entries[0]["id"] and entries[0]["ts"]
    assert stat.S_IMODE(os.stat(smtp_env).st_mode) == 0o600


def test_notice_queued_on_smtp_failure(smtp_env, monkeypatch):
    _fail(monkeypatch)
    assert mailer.send_notice("a@example.com", "Hi", "Body") is True
    entries = _entries(smtp_env)
    assert entries[0]["purpose"] == "notice"
    assert entries[0]["subject"] == "Hi"


def test_no_queue_env_raises(smtp_env, monkeypatch):
    _fail(monkeypatch)
    monkeypatch.setenv("TWINVISIT_MAIL_NO_QUEUE", "1")
    with pytest.raises(mailer.MailDeliveryError):
        mailer.send_code("a@example.com", "12345", "login")
    assert mailer.send_notice("a@example.com", "Hi", "Body") is False
    assert not smtp_env.exists()


def test_drain_sends_and_removes(smtp_env, monkeypatch):
    _fail(monkeypatch)
    mailer.send_code("a@example.com", "12345", "signup")
    mailer.send_notice("b@example.com", "Hi", "Body")
    sent = []
    result = mailer.drain_outbox(send=lambda e: sent.append(e["to"]))
    assert result == {"sent": 2, "kept": 0, "dropped": 0}
    assert sent == ["a@example.com", "b@example.com"]
    assert _entries(smtp_env) == []


def test_drain_failure_attempts_cap(smtp_env, monkeypatch):
    _fail(monkeypatch)
    mailer.send_notice("a@example.com", "Hi", "Body")

    def boom(entry):
        raise RuntimeError("still blocked")

    for expected_attempts in (1, 2, 3, 4):
        result = mailer.drain_outbox(send=boom)
        assert result["kept"] == 1
        assert _entries(smtp_env)[0]["attempts"] == expected_attempts
    result = mailer.drain_outbox(send=boom)
    assert result == {"sent": 0, "kept": 0, "dropped": 1}
    assert _entries(smtp_env) == []
