"""Phase-13 fix round: what this file pins.

- the request-size guard reads the declared Content-Length
  whatever case the header name arrives in. Header names are
  case-insensitive, but the guard compared the raw ASGI name
  against b"content-length" exactly, so a capitalised header
  slipped past the early refusal and only the streaming byte
  count stood between an oversized body and the app. The
  streaming count stays as the backstop; the early refusal
  now fires for any casing;
- the file-cleanup sweep lets the removal itself judge
  existence. It used to ask Path.exists() first — and exists()
  answers False for ANY stat failure, not just a missing
  folder, so a transient failure (a permission error, say)
  cleared the queue row while the deleted account's folder
  still stood, and no later sweep would ever retry it. Now a
  folder already gone is the one "failure" that clears the
  row; every other filesystem error keeps it for the next
  sweep, exactly as a failed removal always did.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import asyncio
import time

import pytest
from fastapi.testclient import TestClient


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


def _db(sql, params=()):
    from app import db
    conn = db.connect()
    try:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


# ----- 1. the size guard reads Content-Length in any case -----

def _run_guard(headers, chunks=()):
    """Drive the size-limit middleware with a synthetic ASGI
    scope. The inner app drains the request body like a real
    endpoint would, then answers 200 — so a 413 in the sent
    messages can only have come from the guard."""
    from app.main import _RequestSizeLimitMiddleware

    sent = []
    calls = {"app": 0}

    async def inner(scope, receive, send):
        calls["app"] += 1
        while True:
            message = await receive()
            if message["type"] == "http.request" and not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    queue = [
        {"type": "http.request", "body": chunk, "more_body": i < len(chunks) - 1}
        for i, chunk in enumerate(chunks)
    ] or [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive():
        return queue.pop(0)

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/api/clones",
             "headers": headers}
    asyncio.run(_RequestSizeLimitMiddleware(inner)(scope, receive, send))
    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert len(starts) == 1
    return starts[0]["status"], calls["app"]


def test_oversized_declared_length_is_refused_in_any_case(client):
    from app.main import _JSON_BODY_LIMIT
    over = str(_JSON_BODY_LIMIT + 1).encode()
    for name in (b"content-length", b"Content-Length",
                 b"CONTENT-LENGTH", b"CoNtEnT-LeNgTh"):
        status, app_calls = _run_guard([(name, over)], chunks=[b"{}"])
        # The early refusal: 413, and the app never saw the
        # request at all. Before the fix only the lowercase
        # name got this answer; the other casings were waved
        # through to the app because the body itself was small.
        assert status == 413, name
        assert app_calls == 0, name


def test_declared_length_within_the_limit_passes_in_any_case(client):
    status, app_calls = _run_guard([(b"Content-Length", b"2")], chunks=[b"{}"])
    assert status == 200
    assert app_calls == 1


def test_undeclared_oversized_body_is_still_counted_and_refused(client):
    from app.main import _JSON_BODY_LIMIT
    half = b"x" * (_JSON_BODY_LIMIT // 2 + 1)
    status, _ = _run_guard([], chunks=[half, half])
    # No length to check up front: the streaming count remains
    # the backstop and still answers 413.
    assert status == 413


# ----- 2. the cleanup sweep: removal itself judges existence -----

def _queued_folder(client):
    from app import db
    folder = db.data_dir() / "uploads" / "user_999"
    folder.mkdir(parents=True)
    (folder / "sample.wav").write_bytes(b"voice")
    _db("INSERT INTO pending_file_cleanups (path, created_at) VALUES (?, ?)",
        (str(folder), time.time()))
    return folder


def test_cleanup_survives_a_transient_stat_failure(client, monkeypatch):
    import pathlib

    import app.main as main
    folder = _queued_folder(client)
    real_exists = pathlib.Path.exists

    def _stat_fails(self):
        # What Path.exists() effectively answers when the stat
        # fails transiently: it swallows the error and reports
        # the path as not there.
        return False

    monkeypatch.setattr(pathlib.Path, "exists", _stat_fails)
    main._attempt_file_cleanups()
    # The folder was really there, so the cleanup was still
    # owed — and is now done, by the removal itself.
    assert not real_exists(folder)
    assert _db("SELECT * FROM pending_file_cleanups") == []


def test_cleanup_row_for_a_folder_already_gone_is_cleared(client):
    import app.main as main
    from app import db
    missing = db.data_dir() / "uploads" / "user_998"
    assert not missing.exists()
    _db("INSERT INTO pending_file_cleanups (path, created_at) VALUES (?, ?)",
        (str(missing), time.time()))
    main._attempt_file_cleanups()
    # Nothing to remove is a finished cleanup, not a failure:
    # the row clears and no later sweep trips over it.
    assert _db("SELECT * FROM pending_file_cleanups") == []
