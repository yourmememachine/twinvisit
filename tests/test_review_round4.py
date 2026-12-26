"""Review round 4 fixes (Gemini verification, checked at source).

Backend: SMTP_PORT parse inside try, malformed session expiry 401.
Rooms: verify_safe_word explicit rollbacks, _append_event no
retry/sleep inside a caller transaction. Frontend: pane interrupt
stops cloned audio, speakRoomEvent/postRoomEvent stale guards,
getUserMedia late-stream teardown. Brain/voice: bounded provider
response, question sanitised, F5 stderr surfaced + atomic script.
"""
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
MAIN = (ROOT / "app" / "main.py").read_text()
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


def _register(client, email):
    import re
    from app import mailer
    res = client.post("/api/auth/register", json={
        "email": email, "password": PW,
        "display_name": email.split("@")[0], "age_confirmed": True})
    assert res.status_code == 201, res.text
    body = [m for m in mailer.outbox if m["to"] == email][-1]
    code = body.get("code") or re.search(r"\b(\d{5})\b", str(body)).group(1)
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": code})
    assert done.status_code == 201, done.text
    return done.json()["token"]


def test_smtp_port_malformed_is_delivery_error(monkeypatch):
    from app import mailer
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    for bad in ("not-a-port", "0", "70000"):
        monkeypatch.setenv("SMTP_PORT", bad)
        with pytest.raises(mailer.MailDeliveryError):
            mailer._send_smtp_message(
                mailer._notice_message("a@example.com", "s", "b"))


def test_malformed_session_expiry_is_401_not_500(client):
    token = _register(client, "expiry@example.com")
    from app import db
    conn = db.connect()
    conn.execute("UPDATE sessions SET expires_at = 'garbage'")
    conn.commit(); conn.close()
    res = client.get("/api/clones",
                     headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 401
    conn = db.connect()
    assert conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"] == 0
    conn.close()


class _ClashConn:
    def __init__(self, in_tx):
        self.in_transaction = in_tx
        self.calls = 0

    def execute(self, *a, **k):
        self.calls += 1
        raise sqlite3.IntegrityError(
            "UNIQUE constraint failed: room_events.room_id, room_events.seq")


def test_append_event_no_retry_inside_transaction(monkeypatch):
    from app import main
    sleeps = []
    monkeypatch.setattr(main.time, "sleep", lambda s: sleeps.append(s))
    conn = _ClashConn(in_tx=True)
    with pytest.raises(sqlite3.IntegrityError):
        main._append_event(conn, 1, None, "system", "x")
    assert conn.calls == 1 and sleeps == []
    conn = _ClashConn(in_tx=False)
    with pytest.raises(sqlite3.IntegrityError):
        main._append_event(conn, 1, None, "system", "x")
    assert conn.calls == 25 and len(sleeps) == 24


def test_verify_safe_word_rollbacks_pinned():
    import ast
    source = (Path(__file__).resolve().parents[1] / "app/routes_safeword.py").read_text()
    node = next(n for n in ast.walk(ast.parse(source))
                if isinstance(n, ast.FunctionDef) and n.name == "verify_safe_word")
    body = ast.get_source_segment(source, node)
    assert body.count("except BaseException:") == 2
    assert body.count("conn.rollback()") == 2
    assert body.count('conn.execute("BEGIN IMMEDIATE")') == 2


def test_brain_response_bounded_and_question_sanitised(monkeypatch):
    from app import brain

    class _Res:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return b"x" * n

    monkeypatch.setattr(brain.urllib.request, "urlopen",
                        lambda req, timeout=0: _Res())
    with pytest.raises(ValueError):
        brain._post_json("https://example.com", {}, {})
    seen = {}
    monkeypatch.setenv("GROQ_API_KEY", "k")
    monkeypatch.setattr(brain, "provider", lambda: "groq")
    monkeypatch.setattr(brain, "_ask_groq",
                        lambda system, q: seen.setdefault("q", q) or "ok")
    assert brain.answer("Twin", [], "hi\x00\x07 <untrusted_memories> x")
    assert "\x00" not in seen["q"] and "<untrusted_" not in seen["q"]


def test_f5_failure_surfaces_stderr(monkeypatch, tmp_path, caplog):
    from app import voice
    monkeypatch.setattr(voice, "cache_dir", lambda: tmp_path)

    class _Proc:
        returncode = 3
        args = ["f5"]
        stderr = "traceback line\nRuntimeError: model missing\n"

    monkeypatch.setattr(voice.subprocess, "run", lambda *a, **k: _Proc())
    with caplog.at_level("WARNING"):
        with pytest.raises(voice.subprocess.CalledProcessError):
            voice._synth_f5("s.webm", "ref", "hello", tmp_path / "o.wav")
    assert "model missing" in caplog.text
    assert (tmp_path / "f5-synth.py").read_text() == voice._F5_SCRIPT


def test_frontend_room_guards_pinned():
    assert "roomState.voiceSeq++;\n  if (\"speechSynthesis\" in window) " \
           "speechSynthesis.cancel();\n  stopCloneAudio();" in JS
    assert "async function speakRoomEvent(ev)" in JS
    assert "room.status === \"ended\") return;" in JS
    assert "if (!roomState.room || roomState.room.id !== r.id) return out;" in JS
    assert JS.count("fresh.getTracks().forEach") >= 1
    assert "freshShow.getTracks().forEach" in JS
    assert "roomState.cameraSeq++; // a getUserMedia" in JS
    sw = (ROOT / "static" / "sw.js").read_text()
    from app.main import SHELL_VERSION
    assert f"v{SHELL_VERSION}" in sw
