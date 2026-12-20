"""Review round 2 fixes (Gemini re-review).

- room / show-and-tell camera tracks stop on leave/end/enter and
  when the room ends under the client; video elements detach;
- out-of-order speaking replies cannot stale-overwrite room state
  (sequence guard);
- clone-detail loads (connections/memories/capsules) drop stale
  async replies instead of overwriting the active clone;
- end_room's rollback fallback re-takes the write lock before
  re-reading / synthesising the summary;
- CSP + Permissions-Policy ride on ALL responses, including
  404 / 422 errors and static files.

Run: .venv/bin/python -m pytest -q
"""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
MAIN = (ROOT / "app" / "main.py").read_text()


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


def _fn_body(src, start_marker):
    i = src.index(start_marker)
    j = src.index("\n}", i)
    return src[i:j]


# ----- 1. camera tracks die with the room -----

def test_stop_room_streams_stops_tracks_and_detaches():
    body = _fn_body(JS, "function stopRoomStreams()")
    assert "roomState.stream" in body and "roomState.showStream" in body
    assert "getTracks().forEach((t) => t.stop())" in body
    assert "roomState.stream = null" in body
    assert "roomState.showStream = null" in body
    for vid in ("room-you-video", "room-clone-video", "showtell-video"):
        assert vid in body
    assert "srcObject = null" in body


def test_room_teardown_paths_stop_streams():
    # End, Leave, entering another room, and the room ending
    # under the client (poll) all stop the cameras.
    assert JS.count("stopRoomStreams();") >= 4
    end = JS[JS.index('$("room-end")'):JS.index('$("room-leave")')]
    assert "stopRoomStreams();" in end
    leave = JS[JS.index('$("room-leave")'):JS.index("/* ----- proactive")]
    assert "stopRoomStreams();" in leave
    enter = _fn_body(JS, "function enterRoom(view)")
    assert "stopRoomStreams();" in enter
    poll = _fn_body(JS, "async function pollRoom()")
    assert "stopRoomStreams();" in poll


def test_restarting_camera_stops_previous_stream():
    assert JS.count("getTracks().forEach((t) => t.stop())") >= 3


# ----- 2. speaking sequence guard -----

def test_speaking_replies_are_sequence_guarded():
    body = _fn_body(JS, "async function setSpeaking(speaking)")
    assert "const seq = ++roomState.speakingSeq;" in body
    assert "seq !== roomState.speakingSeq" in body
    assert "roomState.room.id !== roomId" in body
    # Both pointer edges route through the guarded helper.
    assert 'talkBtn.addEventListener("pointerdown", () => setSpeaking(true));' in JS
    assert "setSpeaking(false)" in JS


# ----- 3. clone-detail stale-load guards -----

def test_detail_loads_drop_stale_replies():
    sel = _fn_body(JS, "async function selectDetailClone(c)")
    assert "const seq = ++detailLoadSeq;" in sel
    assert "loadMemories(seq)" in sel and "loadCapsules(seq)" in sel
    for fn in ("async function loadMemories(seq)",
               "async function loadCapsules(seq)"):
        body = _fn_body(JS, fn)
        assert "const cloneId = detailCloneId;" in body
        assert "mySeq !== detailLoadSeq || detailCloneId !== cloneId" in body
        # The fetch uses the captured id, not whatever is active
        # by the time the reply lands.
        assert '"/api/clones/" + cloneId +' in body
    conn = _fn_body(JS, "async function loadConnections()")
    assert "const seq = ++connectionsLoadSeq;" in conn
    assert "if (seq !== connectionsLoadSeq) return;" in conn


# ----- 4. end_room rollback re-takes the write lock -----

def test_end_room_fallback_retakes_write_lock():
    body = MAIN[MAIN.index("def end_room("):MAIN.index('@app.get("/api/room-summaries")')]
    # The lost-race fallback rollback (round 3 added an earlier
    # rollback on the existing-summary return, still under lock).
    fallback = body[body.index("if cur.rowcount != 1:"):]
    rollback_at = fallback.index("conn.rollback()")
    after = fallback[rollback_at:]
    # After the rollback the fallback must BEGIN IMMEDIATE before
    # it re-reads the summary / room or synthesises a summary.
    begin_at = after.index('conn.execute("BEGIN IMMEDIATE")')
    assert begin_at < after.index("SELECT * FROM room_summaries")
    assert begin_at < after.index("_make_summary(conn, fresh")


# ----- 5. security headers on every response -----

def _assert_security_headers(res):
    csp = res.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    policy = res.headers["permissions-policy"]
    assert "camera=(self)" in policy
    assert "microphone=(self)" in policy
    assert res.headers["x-content-type-options"] == "nosniff"


def test_security_headers_on_errors_and_static(client):
    # 404: unknown API route and unknown static path.
    for path in ("/api/no-such-route", "/no-such-page.html"):
        res = client.get(path)
        assert res.status_code == 404, (path, res.status_code)
        _assert_security_headers(res)
    # 422: validation error on a real endpoint.
    res = client.post("/api/auth/register", json={"email": "not-an-email"})
    assert res.status_code == 422, res.text
    _assert_security_headers(res)
    # Static shell files.
    for path in ("/", "/app.js", "/style.css", "/sw.js",
                 "/manifest.webmanifest"):
        res = client.get(path)
        assert res.status_code == 200, (path, res.status_code)
        _assert_security_headers(res)
    # 401 on a protected route, for good measure.
    res = client.get("/api/auth/me")
    assert res.status_code in (401, 403)
    _assert_security_headers(res)
