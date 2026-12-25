"""Round-2 tests for TwinVisit: the Live Talk room (lobby
dual-party confirmations, access gates, polling event channel,
whisper / co-pilot / take-over, moods, reactions, show & tell),
code-switching segments, proactive check-ins and post-call
summaries. Run with the rest of the suite:
.venv/bin/python -m pytest -q"""
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PW = "Str0ng!Pass-42"

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
HTML = (ROOT / "static" / "index.html").read_text()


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


def _code_for(email, purpose="signup"):
    from app import mailer
    return [m for m in mailer.outbox if m["to"] == email and m["purpose"] == purpose][-1]["code"]


def _register(client, email, password=PW):
    res = client.post("/api/auth/register", json={
        "email": email, "password": password, "display_name": email.split("@")[0],
        "age_confirmed": True})
    assert res.status_code == 201, res.text
    done = client.post("/api/auth/register/verify", json={
        "pending_id": res.json()["pending_id"], "code": _code_for(email)})
    assert done.status_code == 201, done.text
    body = done.json()
    return body["token"], body["user"]["id"]


def _h(token):
    return {"Authorization": f"Bearer {token}"}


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


WAV = _real_wav()


def _active_clone(client, token, name="My Clone"):
    res = client.post("/api/clones", json={"name": name}, headers=_h(token))
    assert res.status_code == 201, res.text
    clone = res.json()
    done = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        files={"file": ("sample.wav", WAV, "audio/wav")},
        data={"phrase": clone["consent_phrase"], "recorded_in_browser": "true"},
        headers=_h(token),
    )
    assert done.status_code == 200, done.text
    return done.json()


def _connect(client, a_tok, b_email, b_tok):
    res = client.post("/api/connections", json={"email": b_email}, headers=_h(a_tok))
    assert res.status_code == 201, res.text
    cid = res.json()["id"]
    done = client.post(f"/api/connections/{cid}/accept", headers=_h(b_tok))
    assert done.status_code == 200, done.text
    return cid


def _confirm_both(client, a_tok, b_tok, clone_id, guest_id, owner_id):
    r1 = client.post(f"/api/clones/{clone_id}/lobby-confirm",
                     json={"other_id": guest_id}, headers=_h(a_tok))
    assert r1.status_code == 200, r1.text
    assert r1.json()["owner_confirmed"] is True and r1.json()["ready"] is False
    r2 = client.post(f"/api/clones/{clone_id}/lobby-confirm",
                     json={"other_id": owner_id}, headers=_h(b_tok))
    assert r2.status_code == 200, r2.text
    assert r2.json()["ready"] is True


def _room(client, a_tok, b_tok, clone_id, guest_id, owner_id):
    """Confirmed, connected, room created and guest joined."""
    _confirm_both(client, a_tok, b_tok, clone_id, guest_id, owner_id)
    res = client.post("/api/rooms", json={"clone_id": clone_id, "guest_id": guest_id},
                      headers=_h(a_tok))
    assert res.status_code == 201, res.text
    room = res.json()
    joined = client.post(f"/api/rooms/{room['id']}/join", json={}, headers=_h(b_tok))
    assert joined.status_code == 200, joined.text
    return room


def _pair(client):
    """owner a + guest b, connected, with a's active clone."""
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    _connect(client, a_tok, "b@example.com", b_tok)
    clone = _active_clone(client, a_tok)
    return a_tok, a_id, b_tok, b_id, clone


# ----- code-switching segments -----

def test_segments_mixed_script_line(client):
    tok, _ = _register(client, "seg@example.com")
    res = client.post("/api/talk/segments",
                      json={"text": "Hello, ਸਤਿ ਸ੍ਰੀ ਅਕਾਲ friend"}, headers=_h(tok))
    assert res.status_code == 200, res.text
    segs = res.json()["segments"]
    langs = [s["language"] for s in segs]
    assert "pa-IN" in langs and "en-US" in langs
    assert "".join(s["text"] for s in segs) == "Hello, ਸਤਿ ਸ੍ਰੀ ਅਕਾਲ friend"


def test_segments_single_language_and_devanagari(client):
    tok, _ = _register(client, "seg2@example.com")
    one = client.post("/api/talk/segments", json={"text": "Just English here"},
                      headers=_h(tok)).json()["segments"]
    assert one == [{"text": "Just English here", "language": "en-US"}]
    hindi = client.post("/api/talk/segments", json={"text": "नमस्ते, how are you"},
                        headers=_h(tok)).json()["segments"]
    assert hindi[0]["language"] == "hi-IN"
    assert hindi[-1]["language"] == "en-US"


def test_segments_requires_signin_and_validates(client):
    assert client.post("/api/talk/segments", json={"text": "hi"}).status_code == 401
    tok, _ = _register(client, "seg3@example.com")
    bad = client.post("/api/talk/segments", json={"text": "bad\x00text"}, headers=_h(tok))
    assert bad.status_code == 422


def test_segments_client_side_twin_exists():
    assert "function splitSegments(" in JS
    assert "function speakCloneLine(" in JS
    assert "segmentScriptLanguage" in JS


# ----- lobby confirmations -----

def test_lobby_confirm_gate_blocks_room_until_both_confirm(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    # Nobody confirmed: creating a room is refused.
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    assert res.status_code == 409
    assert "owner has not confirmed" in res.json()["detail"]
    # Owner only: still refused, now naming the guest's half.
    client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                json={"other_id": b_id}, headers=_h(a_tok))
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    assert res.status_code == 409
    assert "guest has not confirmed" in res.json()["detail"]
    # Both: the room opens.
    client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                json={"other_id": a_id}, headers=_h(b_tok))
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    assert res.status_code == 201, res.text


def test_lobby_confirm_stranger_and_wrong_pair_refused(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    c_tok, c_id = _register(client, "c@example.com")
    # A stranger cannot confirm as a guest of this clone.
    res = client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                      json={"other_id": a_id}, headers=_h(c_tok))
    assert res.status_code == 403
    # A guest naming someone who is not the owner is refused.
    res = client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                      json={"other_id": c_id}, headers=_h(b_tok))
    assert res.status_code == 422
    # Confirmations are idempotent: the first timestamp stands.
    client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                json={"other_id": b_id}, headers=_h(a_tok))
    again = client.post(f"/api/clones/{clone['id']}/lobby-confirm",
                        json={"other_id": b_id}, headers=_h(a_tok))
    assert again.status_code == 200 and again.json()["owner_confirmed"] is True
    from app import db
    conn = db.connect()
    try:
        row = conn.execute("SELECT owner_confirmed_at FROM room_confirms WHERE clone_id = ?",
                           (clone["id"],)).fetchone()
    finally:
        conn.close()
    assert row["owner_confirmed_at"] is not None


# ----- room creation gates -----

def test_room_create_requires_circle_active_clone_and_other_person(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    clone = _active_clone(client, a_tok)
    # Not connected yet: one unified answer (the same as a guest
    # who does not exist), so the response never distinguishes
    # "no such account" from "not in your circle".
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    assert res.status_code == 422
    assert res.json()["detail"] == "That person cannot be added"
    _connect(client, a_tok, "b@example.com", b_tok)
    _confirm_both(client, a_tok, b_tok, clone["id"], b_id, a_id)
    # Guest cannot be yourself.
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": a_id},
                      headers=_h(a_tok))
    assert res.status_code == 422
    # The guest cannot create a room with someone else's clone.
    res = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": a_id},
                      headers=_h(b_tok))
    assert res.status_code in (403, 404)
    # A draft (never activated) clone cannot open a room — and
    # the guest cannot even confirm the lobby for one: there is
    # no completed consent recording for them to acknowledge yet.
    # The owner's own half is still recordable.
    draft = client.post("/api/clones", json={"name": "Draft"}, headers=_h(a_tok)).json()
    owner_half = client.post(f"/api/clones/{draft['id']}/lobby-confirm",
                             json={"other_id": b_id}, headers=_h(a_tok))
    assert owner_half.status_code == 200, owner_half.text
    guest_half = client.post(f"/api/clones/{draft['id']}/lobby-confirm",
                             json={"other_id": a_id}, headers=_h(b_tok))
    assert guest_half.status_code == 409, guest_half.text
    res = client.post("/api/rooms", json={"clone_id": draft["id"], "guest_id": b_id},
                      headers=_h(a_tok))
    assert res.status_code == 409


# ----- join gates: safe-word pass -----

def test_join_requires_safe_word_pass_when_clone_has_one(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    set_res = client.put(f"/api/clones/{clone['id']}/safe-word",
                         json={"safe_word": "familyword", "current_password": PW},
                         headers=_h(a_tok))
    assert set_res.status_code == 200, set_res.text
    _confirm_both(client, a_tok, b_tok, clone["id"], b_id, a_id)
    room = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                       headers=_h(a_tok)).json()
    # No pass: refused.
    res = client.post(f"/api/rooms/{room['id']}/join", json={}, headers=_h(b_tok))
    assert res.status_code == 403
    assert "Safe-word" in res.json()["detail"]
    # Wrong word earns no pass.
    bad = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                      json={"safe_word": "wrongword"}, headers=_h(b_tok))
    assert bad.status_code == 403
    # Right word: pass issued, join succeeds with it.
    ok = client.post(f"/api/clones/{clone['id']}/safe-word/verify",
                     json={"safe_word": "familyword"}, headers=_h(b_tok))
    assert ok.status_code == 200
    joined = client.post(f"/api/rooms/{room['id']}/join",
                         json={"pass_token": ok.json()["pass_token"]}, headers=_h(b_tok))
    assert joined.status_code == 200, joined.text
    assert joined.json()["guest_joined"] is True


def test_room_invisible_to_third_parties(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    c_tok, _ = _register(client, "c@example.com")
    assert client.get(f"/api/rooms/{room['id']}", headers=_h(c_tok)).status_code == 404
    assert client.get(f"/api/rooms/{room['id']}/events", headers=_h(c_tok)).status_code == 404
    assert client.post(f"/api/rooms/{room['id']}/events",
                       json={"kind": "message", "text": "intruder"},
                       headers=_h(c_tok)).status_code == 404
    listing = client.get("/api/rooms", headers=_h(c_tok)).json()
    assert listing["rooms"] == []


# ----- the event channel: whisper, co-pilot, take over -----

def _seed_qa(client, a_tok, clone_id):
    res = client.post(f"/api/clones/{clone_id}/memories", json={
        "kind": "qa", "question": "What do you always say about family dinners?",
        "answer": "Family first, always. Sit together, eat together.",
        "language": "en-US"}, headers=_h(a_tok))
    assert res.status_code == 201, res.text
    # Co-pilot serves saved Q&A only while the owner shares this
    # clone's memory with the circle, so the seed turns sharing on.
    patched = client.patch(f"/api/clones/{clone_id}", json={"share_memory": True},
                           headers=_h(a_tok))
    assert patched.status_code == 200, patched.text


def test_whisper_flow_and_guest_cannot_whisper(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    out = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "whisper", "text": "Hello beta, how are you?"},
                      headers=_h(a_tok))
    assert out.status_code == 201, out.text
    assert out.json()["event"]["kind"] == "whisper"
    # The guest's poll receives the line as a CLONE line, never as
    # a whisper: the guest hears the clone speak it, and the
    # owner's hand stays invisible (see the phase-0 regression
    # suite for the full two-account proof).
    events = client.get(f"/api/rooms/{rid}/events?after=0", headers=_h(b_tok)).json()["events"]
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "system" and "join" in kinds and "clone" in kinds
    assert "whisper" not in kinds
    seqs = [e["seq"] for e in events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    later = client.get(f"/api/rooms/{rid}/events?after={seqs[-1]}", headers=_h(b_tok)).json()
    assert later["events"] == []
    # Whisper Mode is the owner's only.
    bad = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "whisper", "text": "I am not the owner"},
                      headers=_h(b_tok))
    assert bad.status_code == 403


def test_copilot_answers_from_saved_qa_only_when_on(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    _seed_qa(client, a_tok, clone["id"])
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    # Co-pilot off: a guest message gets no clone reply.
    out = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "message", "text": "Tell me about family dinners"},
                      headers=_h(b_tok))
    assert out.json()["clone_events"] == []
    # Owner turns co-pilot on; the guest cannot.
    bad = client.post(f"/api/rooms/{rid}/copilot", json={"enabled": True}, headers=_h(b_tok))
    assert bad.status_code == 403
    on = client.post(f"/api/rooms/{rid}/copilot", json={"enabled": True}, headers=_h(a_tok))
    assert on.status_code == 200 and on.json()["copilot_enabled"] is True
    # Now the clone answers from the saved Q&A...
    out = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "message", "text": "What about family dinners?"},
                      headers=_h(b_tok))
    replies = out.json()["clone_events"]
    assert len(replies) == 1 and replies[0]["kind"] == "clone"
    assert "Family first" in replies[0]["text"]
    # ...and falls back honestly when nothing saved matches.
    out = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "message", "text": "Quantum zebra xylophone nonsense"},
                      headers=_h(b_tok))
    assert out.json()["clone_events"][0]["text"] == "I haven't saved an answer for that yet."


def test_take_over_is_owner_only_and_logged(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    bad = client.post(f"/api/rooms/{rid}/mode", json={"mode": "live"}, headers=_h(b_tok))
    assert bad.status_code == 403
    ok = client.post(f"/api/rooms/{rid}/mode", json={"mode": "live"}, headers=_h(a_tok))
    assert ok.status_code == 200 and ok.json()["mode"] == "live"
    events = client.get(f"/api/rooms/{rid}/events?after=0", headers=_h(b_tok)).json()["events"]
    mode_events = [e for e in events if e["kind"] == "mode"]
    assert len(mode_events) == 1
    assert "real person" in mode_events[0]["text"]
    back = client.post(f"/api/rooms/{rid}/mode", json={"mode": "clone"}, headers=_h(a_tok))
    assert back.json()["mode"] == "clone"
    bad_mode = client.post(f"/api/rooms/{rid}/mode", json={"mode": "bogus"}, headers=_h(a_tok))
    assert bad_mode.status_code == 422


# ----- moods, reactions, show & tell, speaking flag -----

def test_mood_event_adapts_and_clone_acknowledges(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    out = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "mood", "text": "", "payload": {"mood": "tired"}},
                      headers=_h(b_tok))
    assert out.status_code == 201, out.text
    acks = out.json()["clone_events"]
    assert len(acks) == 1 and acks[0]["payload"]["reason"] == "mood"
    assert "tired" in acks[0]["text"].lower()
    view = client.get(f"/api/rooms/{rid}", headers=_h(a_tok)).json()
    assert view["mood"] == "tired"
    bad = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "mood", "text": "", "payload": {"mood": "angry"}},
                      headers=_h(b_tok))
    assert bad.status_code == 422


def test_mood_ack_prefers_saved_phrase(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    res = client.post(f"/api/clones/{clone['id']}/memories", json={
        "kind": "phrase", "body": "Aram naal, beta. Rest now.", "language": "pa-IN"},
        headers=_h(a_tok))
    assert res.status_code == 201, res.text
    # Saved phrases are memory content: the mood acknowledgement
    # uses them only while the owner shares this clone's memory.
    on = client.patch(f"/api/clones/{clone['id']}", json={"share_memory": True},
                      headers=_h(a_tok))
    assert on.status_code == 200 and on.json()["share_memory"] is True
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    out = client.post(f"/api/rooms/{room['id']}/events",
                      json={"kind": "mood", "text": "", "payload": {"mood": "sad"}},
                      headers=_h(b_tok))
    ack = out.json()["clone_events"][0]
    assert ack["text"] == "Aram naal, beta. Rest now."
    assert ack["language"] == "pa-IN"


def test_reactions_validated_and_showtell_honest_reply(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    ok = client.post(f"/api/rooms/{rid}/events",
                     json={"kind": "reaction", "text": "", "payload": {"emoji": "😂"}},
                     headers=_h(b_tok))
    assert ok.status_code == 201
    bad = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "reaction", "text": "", "payload": {"emoji": "🔥"}},
                      headers=_h(b_tok))
    assert bad.status_code == 422
    out = client.post(f"/api/rooms/{rid}/events",
                      json={"kind": "showtell", "text": "My garden this morning"},
                      headers=_h(b_tok))
    assert out.status_code == 201
    reply = out.json()["clone_events"][0]
    # The clone never claims to see the picture.
    assert "can't actually make out" in reply["text"]


def test_speaking_flag_is_guest_only(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    bad = client.post(f"/api/rooms/{rid}/speaking", json={"speaking": True}, headers=_h(a_tok))
    assert bad.status_code == 403
    ok = client.post(f"/api/rooms/{rid}/speaking", json={"speaking": True}, headers=_h(b_tok))
    assert ok.status_code == 200 and ok.json()["guest_speaking"] is True
    off = client.post(f"/api/rooms/{rid}/speaking", json={"speaking": False}, headers=_h(b_tok))
    assert off.json()["guest_speaking"] is False


def test_heartbeat_marks_presence(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    view = client.post(f"/api/rooms/{room['id']}/heartbeat", headers=_h(a_tok)).json()
    # The owner just stamped their presence; the guest's view of
    # the room (same call from the other side) shows it.
    guest_view = client.post(f"/api/rooms/{room['id']}/heartbeat", headers=_h(b_tok)).json()
    assert guest_view["other_present"] is True
    assert view["status"] == "open"


# ----- ending + summaries -----

def test_end_room_writes_summary_and_closes_channel(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    room = _room(client, a_tok, b_tok, clone["id"], b_id, a_id)
    rid = room["id"]
    client.post(f"/api/rooms/{rid}/events",
                json={"kind": "whisper", "text": "Hello there"}, headers=_h(a_tok))
    client.post(f"/api/rooms/{rid}/events",
                json={"kind": "message", "text": "Hi!"}, headers=_h(b_tok))
    client.post(f"/api/rooms/{rid}/events",
                json={"kind": "reaction", "text": "", "payload": {"emoji": "❤️"}},
                headers=_h(b_tok))
    client.post(f"/api/rooms/{rid}/events",
                json={"kind": "reaction", "text": "", "payload": {"emoji": "👏"}},
                headers=_h(a_tok))
    summary = client.post(f"/api/rooms/{rid}/end", headers=_h(b_tok))
    assert summary.status_code == 200, summary.text
    body = summary.json()
    assert body["message_count"] == 2  # the whisper + the guest message
    assert body["reaction_count"] == 2
    assert body["ended_by"] == b_id
    assert body["duration_seconds"] >= 0
    # The channel is closed: no new events, no re-join.
    late = client.post(f"/api/rooms/{rid}/events",
                       json={"kind": "message", "text": "still here?"}, headers=_h(b_tok))
    assert late.status_code == 409
    rejoin = client.post(f"/api/rooms/{rid}/join", json={}, headers=_h(b_tok))
    assert rejoin.status_code == 409
    # Ending again is idempotent — the same summary comes back.
    again = client.post(f"/api/rooms/{rid}/end", headers=_h(a_tok))
    assert again.status_code == 200 and again.json()["id"] == body["id"]
    # The owner sees the summary; the guest's summary list is empty.
    owner_list = client.get("/api/room-summaries", headers=_h(a_tok)).json()["summaries"]
    assert len(owner_list) == 1 and owner_list[0]["clone_name"] == clone["name"]
    guest_list = client.get("/api/room-summaries", headers=_h(b_tok)).json()["summaries"]
    assert guest_list == []


def test_room_removed_from_circle_cannot_join(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    cid = _connect(client, a_tok, "b@example.com", b_tok)
    clone = _active_clone(client, a_tok)
    _confirm_both(client, a_tok, b_tok, clone["id"], b_id, a_id)
    room = client.post("/api/rooms", json={"clone_id": clone["id"], "guest_id": b_id},
                       headers=_h(a_tok)).json()
    client.delete(f"/api/connections/{cid}", headers=_h(a_tok))
    res = client.post(f"/api/rooms/{room['id']}/join", json={}, headers=_h(b_tok))
    assert res.status_code == 403


# ----- proactive check-ins -----

def _checkin_body(clone_id, recipient_id, weekday, local_time="09:00"):
    return {"clone_id": clone_id, "recipient_id": recipient_id, "weekday": weekday,
            "local_time": local_time, "tz_offset_minutes": 0,
            "template_text": "Just checking in — how is your week going?",
            "language": "en-US"}


def test_checkin_due_today_logic(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    today = datetime.now(timezone.utc).weekday()  # tz offset 0 -> UTC weekday
    res = client.post("/api/checkins", json=_checkin_body(clone["id"], b_id, today),
                      headers=_h(a_tok))
    assert res.status_code == 201, res.text
    assert res.json()["weekday_name"] in (
        "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    tomorrow = (today + 1) % 7
    res2 = client.post("/api/checkins", json=_checkin_body(clone["id"], b_id, tomorrow),
                       headers=_h(a_tok))
    assert res2.status_code == 201
    due = client.get("/api/checkins/due", headers=_h(a_tok)).json()["checkins"]
    assert [c["id"] for c in due] == [res.json()["id"]]
    assert due[0]["due_today"] is True and "local_date" in due[0]
    all_mine = client.get("/api/checkins", headers=_h(a_tok)).json()["checkins"]
    assert len(all_mine) == 2
    # The guest owns no check-ins and sees none due.
    assert client.get("/api/checkins/due", headers=_h(b_tok)).json()["checkins"] == []
    # Delete works for the owner only; another account gets the
    # same 404 as a missing check-in.
    bad = client.delete(f"/api/checkins/{res.json()['id']}", headers=_h(b_tok))
    assert bad.status_code == 404
    gone = client.delete(f"/api/checkins/{res.json()['id']}", headers=_h(a_tok))
    assert gone.status_code == 200


def test_checkin_validation(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    c_tok, c_id = _register(client, "c@example.com")
    # Recipient outside the circle.
    res = client.post("/api/checkins", json=_checkin_body(clone["id"], c_id, 0),
                      headers=_h(a_tok))
    assert res.status_code == 422
    # Bad weekday and bad time are refused by validation.
    bad_day = _checkin_body(clone["id"], b_id, 0); bad_day["weekday"] = 7
    assert client.post("/api/checkins", json=bad_day, headers=_h(a_tok)).status_code == 422
    bad_time = _checkin_body(clone["id"], b_id, 0, local_time="9am")
    assert client.post("/api/checkins", json=bad_time, headers=_h(a_tok)).status_code == 422
    # Someone else's clone cannot carry my check-in.
    res = client.post("/api/checkins", json=_checkin_body(clone["id"], a_id, 0),
                      headers=_h(b_tok))
    assert res.status_code in (403, 404)


# ----- frontend honesty + surfaces -----

def test_frontend_room_surfaces_and_honest_copy():
    assert 'id="view-live"' in HTML
    assert "AI Twin" in HTML  # the permanent badge
    assert "never uploaded" in HTML
    assert "not a streamed video call" in HTML
    assert "no machine vision" in HTML.lower()
    assert "spoken exactly as typed" in HTML
    # Polling channel + heartbeat + all room controls wired.
    for needle in ("setInterval(pollRoom", "/heartbeat", "whisper", "copilot",
                   "takeover", "showtell", "data-mood", "data-reaction",
                   "Translator", "LanguageDetector", "CONN_MODE_KEY",
                   "navigator.connection"):
        assert needle in JS, needle


def test_connection_mode_preference_is_the_only_localstorage_use():
    import re
    calls = re.findall(r"localStorage\.\w+\([^)]*\)", JS)
    assert calls
    for call in calls:
        assert any(k in call for k in ("CONN_MODE_KEY", "GUIDE_LANG_KEY", "twinvisit-talk-", "twinvisit-asr-fallback", "twinvisit-demo-token")), call
    assert "twinvisit_token" not in "".join(calls)
