"""Phase-4 fix round: what this file pins.

- a capsule PATCH that changes only the timezone (zone name or
  fixed offset) re-reads the SAME wall-clock moment in the new
  zone: the stored UTC instant moves by the zone difference,
  instead of staying pinned to the old zone's reading. A change
  that would land the moment in a daylight-saving gap, or in
  the past, is refused and leaves the capsule untouched;
- the audio sniffer's ISO BMFF branch accepts only the audio
  brands (M4A/M4B/M4P): an MP4 video or a HEIC/AVIF image
  container is not a voice sample;
- two account deletions racing for the same account delete it
  once: one 200, one 404, and exactly one "Deleted account"
  placeholder is created between them;
- safe-word verification for a clone that does not exist is a
  404 (the guard already stood; this pins it).

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

PW = "Str0ng!Pass-42"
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


def _ftyp(brand: bytes) -> bytes:
    return b"\x00\x00\x00\x18" + b"ftyp" + brand + b"\x00" * 600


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


def _h(token):
    return {"Authorization": f"Bearer {token}"}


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


def _db(sql, params=()):
    from app import db
    conn = db.connect()
    try:
        rows = conn.execute(sql, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _clone(client, token, name="My Clone"):
    res = client.post("/api/clones", json={"name": name}, headers=_h(token))
    assert res.status_code == 201, res.text
    return res.json()


def _activate(client, token, clone, data=WAV, filename="sample.wav", media="audio/wav"):
    res = client.post(
        f"/api/clones/{clone['id']}/voice-sample",
        files={"file": (filename, io.BytesIO(data), media)},
        data={"phrase": clone["consent_phrase"], "recorded_in_browser": "true"},
        headers=_h(token),
    )
    return res


def _active_clone(client, token, name="My Clone"):
    clone = _clone(client, token, name)
    res = _activate(client, token, clone)
    assert res.status_code == 200, res.text
    return res.json()


def _connect(client, a_tok, b_email, b_tok):
    res = client.post("/api/connections", json={"email": b_email}, headers=_h(a_tok))
    assert res.status_code == 201, res.text
    cid = res.json()["id"]
    done = client.post(f"/api/connections/{cid}/accept", headers=_h(b_tok))
    assert done.status_code == 200, done.text
    return cid


def _pair(client):
    a_tok, a_id = _register(client, "a@example.com")
    b_tok, b_id = _register(client, "b@example.com")
    clone = _active_clone(client, a_tok)
    _connect(client, a_tok, "b@example.com", b_tok)
    return a_tok, a_id, b_tok, b_id, clone


def _capsule(client, token, clone_id, recipient_id, **overrides):
    body = {"recipient_id": recipient_id, "text": "For later.",
            "deliver_at": "2030-06-15T09:00", "tz_offset_minutes": 0}
    body.update(overrides)
    res = client.post(f"/api/clones/{clone_id}/capsules", json=body, headers=_h(token))
    assert res.status_code == 201, res.text
    return res.json()


# ----- 1. capsule timezone-only patches -----

def test_capsule_zone_only_patch_reinterprets_the_wall_time(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    cap = _capsule(client, a_tok, clone["id"], b_id, tz_name="UTC")
    assert cap["deliver_at_utc"] == "2030-06-15 09:00:00"
    # Same 09:00, new zone: Kolkata is UTC+5:30 all year, so the
    # stored instant moves five and a half hours earlier.
    patched = client.patch(f"/api/capsules/{cap['id']}",
                           json={"tz_name": "Asia/Kolkata"}, headers=_h(a_tok))
    assert patched.status_code == 200, patched.text
    assert patched.json()["tz_name"] == "Asia/Kolkata"
    assert patched.json()["deliver_at_utc"] == "2030-06-15 03:30:00"


def test_capsule_offset_only_patch_reinterprets_the_wall_time(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    cap = _capsule(client, a_tok, clone["id"], b_id)
    assert cap["tz_name"] is None
    assert cap["deliver_at_utc"] == "2030-06-15 09:00:00"
    patched = client.patch(f"/api/capsules/{cap['id']}",
                           json={"tz_offset_minutes": 330}, headers=_h(a_tok))
    assert patched.status_code == 200, patched.text
    assert patched.json()["deliver_at_utc"] == "2030-06-15 03:30:00"


def test_capsule_zone_and_deliver_at_patch_reads_the_new_moment(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    cap = _capsule(client, a_tok, clone["id"], b_id, tz_name="UTC")
    # Both together keep the long-standing behaviour: the NEW
    # deliver_at is read in the NEW zone.
    patched = client.patch(
        f"/api/capsules/{cap['id']}",
        json={"deliver_at": "2030-06-16T10:00", "tz_name": "Asia/Kolkata"},
        headers=_h(a_tok))
    assert patched.status_code == 200, patched.text
    assert patched.json()["deliver_at_utc"] == "2030-06-16 04:30:00"


def test_capsule_zone_only_patch_into_a_dst_gap_is_refused(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    # 02:30 UTC is a real moment; read as a New York wall time on
    # 2030-03-10 it never occurs (the spring-forward gap).
    cap = _capsule(client, a_tok, clone["id"], b_id,
                   deliver_at="2030-03-10T02:30", tz_name="UTC")
    assert cap["deliver_at_utc"] == "2030-03-10 02:30:00"
    patched = client.patch(f"/api/capsules/{cap['id']}",
                           json={"tz_name": "America/New_York"}, headers=_h(a_tok))
    assert patched.status_code == 422, patched.text
    assert "does not occur" in patched.json()["detail"]
    row = _db("SELECT deliver_at_utc, tz_name FROM capsules WHERE id = ?",
              (cap["id"],))[0]
    assert row["deliver_at_utc"] == "2030-03-10 02:30:00"
    assert row["tz_name"] == "UTC"


def test_capsule_zone_only_patch_into_the_past_is_refused(client):
    a_tok, a_id, b_tok, b_id, clone = _pair(client)
    wall = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    cap = _capsule(client, a_tok, clone["id"], b_id,
                   deliver_at=wall, tz_name="UTC")
    # Clearing the zone and falling back to UTC+14 reads the same
    # wall time fourteen hours earlier in UTC — already gone.
    patched = client.patch(f"/api/capsules/{cap['id']}",
                           json={"tz_name": None, "tz_offset_minutes": 840},
                           headers=_h(a_tok))
    assert patched.status_code == 422, patched.text
    row = _db("SELECT deliver_at_utc, tz_name FROM capsules WHERE id = ?",
              (cap["id"],))[0]
    assert row["deliver_at_utc"] == cap["deliver_at_utc"]
    assert row["tz_name"] == "UTC"


# ----- 2. ISO BMFF brands -----

def test_sniff_audio_accepts_only_audio_ftyp_brands():
    from app.main import sniff_audio
    for brand in (b"M4A ", b"M4B ", b"M4P "):
        assert sniff_audio(_ftyp(brand)) == (".m4a", "audio/mp4")
    # Video and image containers share the ftyp box; none of them
    # is a voice sample.
    for brand in (b"isom", b"iso2", b"avc1", b"mp41", b"mp42", b"heic", b"avif"):
        assert sniff_audio(_ftyp(brand)) is None


def test_voice_sample_rejects_an_image_container(client):
    tok, _uid = _register(client, "a@example.com")
    clone = _clone(client, tok)
    res = _activate(client, tok, clone, data=_ftyp(b"heic"),
                    filename="sample.m4a", media="audio/mp4")
    assert res.status_code == 422, res.text
    still = client.get(f"/api/clones/{clone['id']}", headers=_h(tok)).json()
    assert still["status"] == "draft" and still["has_voice_sample"] is False


def test_voice_sample_accepts_an_m4a_container(client):
    tok, _uid = _register(client, "a@example.com")
    clone = _clone(client, tok)
    res = _activate(client, tok, clone, data=_ftyp(b"M4A "),
                    filename="sample.m4a", media="audio/mp4")
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "active"
    got = client.get(f"/api/clones/{clone['id']}/voice-sample", headers=_h(tok))
    assert got.status_code == 200
    assert got.headers["content-type"].startswith("audio/mp4")


# ----- 3. racing account deletions -----

def test_racing_account_deletions_delete_once(client):
    tok, _uid = _register(client, "a@example.com")

    def _placeholders():
        return _db("SELECT COUNT(*) AS n FROM users "
                   "WHERE email LIKE 'deleted-%@deleted.invalid'")[0]["n"]

    before = _placeholders()
    from app.main import app
    barrier = threading.Barrier(2)
    results = []

    def _delete():
        with TestClient(app) as c:
            barrier.wait(timeout=30)
            res = c.request("DELETE", "/api/auth/me",
                            json={"password": PW}, headers=_h(tok))
            results.append(res.status_code)

    threads = [threading.Thread(target=_delete) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    # One deletion wins; the other finds the account already gone.
    assert sorted(results) == [200, 404]
    # And only one placeholder was created between them.
    assert _placeholders() == before + 1


# ----- 4. safe-word verify: unknown clone -----

def test_safe_word_verify_unknown_clone_is_404(client):
    tok, _uid = _register(client, "a@example.com")
    res = client.post("/api/clones/999999/safe-word/verify",
                      json={"safe_word": "purple mango"}, headers=_h(tok))
    assert res.status_code == 404, res.text
