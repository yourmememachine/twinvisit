import base64
import socket

import pytest

from app import mailer


class FakeSock:
    def __init__(self, response=b"HTTP/1.1 200 Connection Established\r\n\r\n"):
        self.response = response
        self.sent = b""
        self.closed = False

    def sendall(self, data):
        self.sent += data

    def recv(self, n):
        chunk, self.response = self.response, b""
        return chunk

    def close(self):
        self.closed = True


def test_connect_sends_connect_and_auth(monkeypatch):
    fake = FakeSock()
    seen = {}

    def fake_create(addr, timeout=None):
        seen["addr"] = addr
        return fake

    monkeypatch.setattr(socket, "create_connection", fake_create)
    sock = mailer._connect_via_proxy(
        "http://user:pass@proxy.example:3128", "smtp.example", 587, 5)
    assert sock is fake
    assert seen["addr"] == ("proxy.example", 3128)
    assert fake.sent.startswith(b"CONNECT smtp.example:587 HTTP/1.1\r\n")
    token = base64.b64encode(b"user:pass").decode()
    assert f"Proxy-Authorization: Basic {token}".encode() in fake.sent


def test_connect_rejects_non_200(monkeypatch):
    fake = FakeSock(b"HTTP/1.1 403 Forbidden\r\n\r\n")
    monkeypatch.setattr(socket, "create_connection",
                        lambda addr, timeout=None: fake)
    with pytest.raises(mailer.MailDeliveryError):
        mailer._connect_via_proxy(
            "http://proxy.example:3128", "smtp.example", 587, 5)
    assert fake.closed


def test_no_proxy_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TWINVISIT_PROXY_ENV", str(tmp_path / "missing.env"))
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    assert mailer._proxy_url() == ""
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    assert mailer._proxy_url() == "http://proxy.example:3128"
