"""Brevo HTTP API mail mode: payload, headers, mode selection.

Outbound SMTP is blocked on some hosts, so when BREVO_API_KEY is
set the mailer sends over HTTPS instead. urlopen is mocked —
nothing here touches the network.
"""
import json
import urllib.error

import pytest

from app import mailer


class _Response:
    def __init__(self, status=201):
        self.status = status

    def read(self, _n=-1):
        return b'{"messageId": "test-message-id"}'

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def api_env(monkeypatch):
    monkeypatch.delenv("TWINVISIT_MAIL_MODE", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("BREVO_API_KEY", "test-key-not-real")
    monkeypatch.setenv("SMTP_FROM", "TwinVisit <hello@twinvisit.com>")


def _capture(monkeypatch, status=201):
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["request"] = request
        seen["timeout"] = timeout
        return _Response(status)

    monkeypatch.setattr(mailer, "_api_open", fake_urlopen)
    return seen


def test_api_mode_selected_by_key(api_env):
    assert mailer.mode() == "api"


def test_api_mode_beats_smtp_host(api_env, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp-relay.brevo.com")
    assert mailer.mode() == "api"


def test_explicit_mode_beats_api_key(api_env, monkeypatch):
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "log")
    assert mailer.mode() == "log"
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "api")
    assert mailer.mode() == "api"


def test_no_key_no_smtp_is_unconfigured(monkeypatch):
    monkeypatch.delenv("TWINVISIT_MAIL_MODE", raising=False)
    monkeypatch.delenv("BREVO_API_KEY", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    assert mailer.mode() == "unconfigured"


def test_send_code_payload_and_headers(api_env, monkeypatch):
    seen = _capture(monkeypatch)
    mailer.send_code("user@example.com", "12345", "reset")
    request = seen["request"]
    assert request.full_url == "https://api.brevo.com/v3/smtp/email"
    assert request.get_method() == "POST"
    assert seen["timeout"] == 10
    assert request.get_header("Api-key") == "test-key-not-real"
    assert request.get_header("Content-type") == "application/json"
    payload = json.loads(request.data.decode("utf-8"))
    assert payload["sender"] == {
        "name": "TwinVisit", "email": "hello@twinvisit.com"}
    assert payload["to"] == [{"email": "user@example.com"}]
    assert payload["subject"] == "Your TwinVisit password reset code"
    assert "12345" in payload["textContent"]


def test_sender_parses_bare_address(api_env, monkeypatch):
    monkeypatch.setenv("SMTP_FROM", "hello@twinvisit.com")
    seen = _capture(monkeypatch)
    mailer.send_code("user@example.com", "12345", "signup")
    payload = json.loads(seen["request"].data.decode("utf-8"))
    assert payload["sender"] == {
        "name": "TwinVisit", "email": "hello@twinvisit.com"}


def test_send_notice_uses_api(api_env, monkeypatch):
    seen = _capture(monkeypatch)
    assert mailer.send_notice("user@example.com", "Heads up", "Body.") is True
    payload = json.loads(seen["request"].data.decode("utf-8"))
    assert payload["subject"] == "Heads up"
    assert payload["textContent"].strip() == "Body."


def test_api_http_error_raises_and_logs_type_only(api_env, monkeypatch, caplog):
    def boom(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 401, "unauthorized", {}, None)

    monkeypatch.setattr(mailer, "_api_open", boom)
    with caplog.at_level("ERROR", logger="twinvisit"):
        with pytest.raises(mailer.MailDeliveryError):
            mailer.send_code("user@example.com", "12345", "login")
    assert "HTTPError" in caplog.text
    assert "test-key-not-real" not in caplog.text
    assert "12345" not in caplog.text


def test_api_non_2xx_raises(api_env, monkeypatch):
    _capture(monkeypatch, status=500)
    with pytest.raises(mailer.MailDeliveryError):
        mailer.send_code("user@example.com", "12345", "login")


def test_notice_failure_is_best_effort(api_env, monkeypatch):
    def boom(request, timeout=None):
        raise urllib.error.URLError("blocked")

    monkeypatch.setattr(mailer, "_api_open", boom)
    assert mailer.send_notice("user@example.com", "S", "B") is False


def test_fresh_proxy_env_wins_over_stale_process_env(monkeypatch, tmp_path):
    proxy_file = tmp_path / "proxy.env"
    proxy_file.write_text("https_proxy=http://fresh.invalid:3128\n")
    monkeypatch.setenv("TWINVISIT_PROXY_ENV", str(proxy_file))
    monkeypatch.setenv("https_proxy", "http://stale.invalid:3128")
    assert mailer._proxy_url() == "http://fresh.invalid:3128"


def test_api_candidates_prefer_stable_egress(monkeypatch, tmp_path):
    proxy_file = tmp_path / "proxy.env"
    proxy_file.write_text("https_proxy=http://fresh.invalid:3128\n")
    monkeypatch.setenv("TWINVISIT_PROXY_ENV", str(proxy_file))
    candidates = mailer._api_proxy_candidates()
    assert candidates[-1] == (None, None)
    assert ("http://fresh.invalid:3128", None) in candidates
