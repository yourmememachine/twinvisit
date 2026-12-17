"""Phase-17 fix round: what this file pins.

- the request-size guard ends the exchange cleanly when an
  oversized body is only detected after the response has
  started. Headers are already on the wire then, so no 413
  can be sent; the guard used to re-raise its internal signal
  and let it escape as an unhandled error. Now the started
  response stream is terminated, and anything the app tries
  to send after swallowing the signal is suppressed. An
  overflow caught before the response starts still answers
  the same 413 as always (pinned in the Phase-13 file);
- the Authorization header is read by one shared parser with
  one whitespace rule. The two readers used to partition on
  the first space independently, so a header with leading
  whitespace authenticated as one thing and named a different
  token to the session endpoints, and doubled spaces produced
  a token with a leading space that matched nothing. Now
  surrounding whitespace is trimmed, extra spaces between
  scheme and token are tolerated, and anything that is not
  exactly scheme-plus-one-token reads as no token — the same
  answer through every path.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import asyncio

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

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


def _register(client, email="a@example.com"):
    from app import mailer
    res = client.post("/api/auth/register", json={
        "email": email, "password": PW,
        "display_name": email.split("@")[0], "age_confirmed": True})
    assert res.status_code == 201, res.text
    code = [m for m in mailer.outbox
            if m["to"] == email and m["purpose"] == "signup"][-1]["code"]
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": code})
    assert done.status_code == 201, done.text
    return done.json()["token"]


# ----- 1. overflow after the response has started -----

def _drive_guard(inner, chunks):
    """Drive the size-limit middleware with a synthetic ASGI
    scope and the given request-body chunks; return every
    message the guard let through to the client."""
    from app.main import _RequestSizeLimitMiddleware

    sent = []
    queue = [
        {"type": "http.request", "body": chunk,
         "more_body": i < len(chunks) - 1}
        for i, chunk in enumerate(chunks)
    ]

    async def receive():
        return queue.pop(0)

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/api/clones",
             "headers": []}
    asyncio.run(_RequestSizeLimitMiddleware(inner)(scope, receive, send))
    return sent


def _oversized():
    from app.main import _JSON_BODY_LIMIT
    half = b"x" * (_JSON_BODY_LIMIT // 2 + 1)
    return [half, half]


def test_overflow_after_headers_terminates_the_stream(client):
    async def inner(scope, receive, send):
        # Answer first, read the body second: the overflow is
        # only detected with the response already started.
        await send({"type": "http.response.start", "status": 200,
                    "headers": []})
        await send({"type": "http.response.body", "body": b"par",
                    "more_body": True})
        while True:
            message = await receive()
            if not message.get("more_body"):
                break
        await send({"type": "http.response.body", "body": b"tial"})

    # Before the fix the guard's internal signal escaped here
    # as an unhandled exception; now the exchange simply ends.
    sent = _drive_guard(inner, _oversized())
    assert [m["type"] for m in sent] == [
        "http.response.start", "http.response.body", "http.response.body"]
    assert sent[0]["status"] == 200
    assert sent[1]["body"] == b"par"
    # The stream is closed by the guard, not left hanging.
    assert sent[2]["body"] == b""
    assert not sent[2].get("more_body")


def test_app_answering_after_swallowing_overflow_is_suppressed(client):
    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": []})
        try:
            while True:
                message = await receive()
                if not message.get("more_body"):
                    break
        except Exception:
            pass  # the app shrugs off the guard's signal...
        # ...and tries to finish its answer anyway. None of it
        # may reach the client as a second response.
        await send({"type": "http.response.body", "body": b"late"})

    sent = _drive_guard(inner, _oversized())
    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert len(starts) == 1
    assert starts[0]["status"] == 200
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    assert [m["body"] for m in bodies] == [b""]


def test_overflow_after_a_finished_response_stays_quiet(client):
    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": []})
        await send({"type": "http.response.body", "body": b"done"})
        # A stray late read of the oversized body must not
        # disturb the answer already delivered.
        await receive()
        await receive()

    sent = _drive_guard(inner, _oversized())
    assert [m["type"] for m in sent] == [
        "http.response.start", "http.response.body"]
    assert sent[1]["body"] == b"done"


# ----- 2. one Authorization parser, one whitespace rule -----

def test_whitespace_variants_agree_through_both_paths(client):
    from app import auth
    token = _register(client)
    for header in (
        f"Bearer {token}",        # the well-formed header
        f"Bearer  {token}",       # doubled space
        f" Bearer {token}",       # leading whitespace
        f"Bearer {token} ",       # trailing whitespace
        f"  Bearer   {token}  ",  # all of it at once
        f"bearer {token}",        # scheme case is free
        f"BEARER {token}",
    ):
        # The session endpoints act on bearer_token's answer;
        # current_user decides who is signed in. Both must be
        # looking at the same token.
        assert auth.bearer_token(header) == token, repr(header)
        assert auth.current_user(header)["email"] == "a@example.com", repr(header)


def test_malformed_headers_are_refused_through_both_paths(client):
    from app import auth
    token = _register(client)
    for header in (
        "",
        "Bearer",
        "Bearer ",
        token,                          # no scheme at all
        f"Basic {token}",               # a different scheme
        f"Bearer {token} extra",        # whitespace inside the token
        f"Bearer{token}",               # scheme glued to the token
    ):
        assert auth.bearer_token(header) == "", repr(header)
        with pytest.raises(HTTPException) as raised:
            auth.current_user(header)
        assert raised.value.status_code == 401, repr(header)


def test_doubled_space_header_works_over_http(client):
    token = _register(client)
    headers = {"Authorization": f"Bearer  {token}"}
    me = client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    # The sessions list marks the caller's own session by the
    # token bearer_token read: it must be the same session
    # current_user just authenticated.
    sessions = client.get("/api/auth/sessions", headers=headers)
    assert sessions.status_code == 200, sessions.text
    assert [s["current"] for s in sessions.json()["sessions"]] == [True]
