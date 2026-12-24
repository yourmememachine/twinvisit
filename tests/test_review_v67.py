"""Failure injection for the critical paths."""
import hashlib, json, subprocess, threading, time
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app import auth, billing, db, facebank, mailer, voice, watermark
from app import main

PW = "correct-horse-battery-9"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    db.init_db()

    def user(email="a@b.co"):
        c = db.connect()
        uid = c.execute("INSERT INTO users (email,password_hash,age_confirmed) VALUES (?,?,1)",
                        (email, auth.hash_password(PW))).lastrowid
        c.commit(); c.close()
        return uid, {"Authorization": "Bearer " + auth.create_session(uid)}
    return user, TestClient(main.app)


def sql(q, *a):
    c = db.connect()
    try:
        rows = c.execute(q, a).fetchall(); c.commit(); return rows
    finally:
        c.close()


def clone(uid, sample=None):
    sql("INSERT INTO clones (user_id,name,consent_phrase,voice_sample_path) VALUES (?,?,?,?)",
        uid, "n", "p", sample)
    return sql("SELECT max(id) FROM clones")[0][0]


def test_wrong_password_destroys_nothing(env):
    user, api = env
    uid, h = user(); cid = clone(uid)
    f = voice.cache_dir() / f"clone{cid}-x.m4a"; f.write_bytes(b"1")
    r = api.request("DELETE", f"/api/clones/{cid}", headers=h, json={"password": "wrong-pass-1"})
    assert r.status_code >= 400 and f.exists() and sql("SELECT 1 FROM clones")


def test_billing_cancel_failure_blocks_account_delete(env, monkeypatch):
    user, api = env
    uid, h = user()
    sql("UPDATE users SET stripe_subscription_id='s1' WHERE id=?", uid)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    r = api.request("DELETE", "/api/auth/me", headers=h, json={"password": PW})
    assert r.status_code == 502 and sql("SELECT 1 FROM users")


def event(i, kind, **obj):
    obj.setdefault("metadata", {"user_id": "1", "plan": "plus"})
    return {"id": i, "type": kind, "created": int(time.time()), "data": {"object": obj}}


END = {"data": [{"current_period_end": 4000000000}]}


def test_late_invoice_keeps_canceling(env):
    env[0]()
    billing.apply_webhook_event(event("a", "customer.subscription.updated", id="s1",
                                      status="active", cancel_at_period_end=True, items=END))
    billing.apply_webhook_event(event("b", "invoice.paid", subscription="s1"))
    assert sql("SELECT plan_status FROM users")[0][0] == "canceling"


def test_second_subscription_is_cancelled_not_adopted(env, monkeypatch):
    env[0]()
    billing.apply_webhook_event(event("a", "customer.subscription.created", id="s1",
                                      status="active", items=END))
    second = event("b", "checkout.session.completed", subscription="s2", payment_status="paid")

    def down(sub):
        raise RuntimeError("provider down")
    monkeypatch.setattr(billing, "_delete_subscription", down)
    with pytest.raises(RuntimeError):
        billing.apply_webhook_event(second)
    assert not sql("SELECT 1 FROM billing_events WHERE id='b'")  # retried later
    gone = []
    monkeypatch.setattr(billing, "_delete_subscription", gone.append)
    assert billing.apply_webhook_event(second) == "duplicate-subscription"
    assert gone == ["s2"] and sql("SELECT stripe_subscription_id FROM users")[0][0] == "s1"


def test_password_change_kills_pending_codes(env):
    user, api = env
    uid, h = user()
    sql("INSERT INTO login_challenges (handle_hash,user_id,code_hash,code_sent_at,code_expires_at,expires_at) "
        "VALUES ('x',?,'',0,9e9,9e9)", uid)
    r = api.post("/api/auth/change-password", headers=h,
                 json={"current_password": PW, "new_password": PW + "-new"})
    assert r.status_code == 200 and not sql("SELECT 1 FROM login_challenges")


def test_family_cap_survives_parallel_invites(env, monkeypatch):
    user, api = env
    uid, h = user()
    for i in range(6):
        user(f"f{i}@b.co")
    monkeypatch.setattr(billing, "is_exempt", lambda u, row=None: False)
    # pause between counting and inserting: the race window
    monkeypatch.setattr(billing, "max_family_for", lambda p: (time.sleep(.1), 1)[1])
    seen = []

    def invite(i):
        r = api.post("/api/connections", headers=h, json={"email": f"f{i}@b.co"})
        seen.append((r.status_code, r.text))
    threads = [threading.Thread(target=invite, args=(i,)) for i in range(6)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert sql("SELECT count(*) FROM connections")[0][0] == 1


def test_voiceprints_follow_the_sample(env, tmp_path):
    uid, _ = env[0]()
    sample = tmp_path / "s.webm"; sample.write_bytes(b"voice")
    clone(uid, str(sample))
    d = voice.cache_dir()
    keep = d / f"se-v3-{hashlib.sha256(b'voice').hexdigest()[:32]}.pth"
    stale, ref = d / ("se-v3-" + "0" * 32 + ".pth"), d / ("se-v3-" + "1" * 32 + ".wav")
    for f in (keep, stale, ref):
        f.write_bytes(b"1")
    voice.purge_voiceprints()
    assert keep.exists() and not stale.exists() and not ref.exists()


def test_queued_codes_expire(env, tmp_path, monkeypatch):
    box = tmp_path / "out.jsonl"
    monkeypatch.setenv("TWINVISIT_MAIL_OUTBOX", str(box))
    rows = [{"id": "1", "ts": 0, "purpose": "reset", "body": "12345"},
            {"id": "2", "ts": 0, "purpose": "notice", "body": "hi"}]
    box.write_text("".join(json.dumps(r) + "\n" for r in rows))
    mailer.purge_expired_codes()
    assert "12345" not in box.read_text() and '"hi"' in box.read_text()


def test_worker_keeps_library_prints_off_the_protocol():
    src = Path("app/clone_worker.py").read_text()
    body = src[src.index("def main()"):]
    assert "sys.stdout = sys.stderr" in body and body.count("file=proto") == 2


def test_export_has_demo_memory(env):
    user, api = env
    uid, h = user()
    sql("INSERT INTO demo_memory (owner_key,name) VALUES (?, 'Sam')", f"user:{uid}")
    r = api.post("/api/vault/export", headers=h, json={"password": PW})
    assert r.json()["maya_demo_memory"][0]["name"] == "Sam"


def test_clone_deleted_during_face_build_stays_deleted(tmp_path, monkeypatch):
    import shutil
    folder = tmp_path / "clone"; video = tmp_path / "v.mp4"; video.write_bytes(b"1")

    def build(v, stage, windows):
        shutil.rmtree(folder)  # deletion lands mid-build
        return {"ok": 1}
    monkeypatch.setattr(facebank, "_build", build)
    monkeypatch.setattr(facebank.shutil, "which", lambda n: "/x")
    with pytest.raises(OSError):
        facebank.build_bank(video, folder)
    assert not folder.exists()


def test_watermark_failure_is_closed(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("ffmpeg", 1)
    monkeypatch.setattr(watermark.subprocess, "run", boom)
    assert watermark.burn(tmp_path / "a", tmp_path / "b") is False


def test_touch_events_prime_audio():
    js = Path("static/app.js").read_text()
    assert '["pointerup", "touchend", "click", "keydown"]' in js
