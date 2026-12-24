import shutil, subprocess
import pytest
from app import billing, db, auth, facebank, languages, voice, watermark


@pytest.fixture
def uid(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "d"))
    db.init_db()
    c = db.connect()
    c.execute("INSERT INTO users (id,email,password_hash) VALUES (1,'a@b.co','x')")
    c.commit(); c.close()
    return 1


def ev(i, kind, created, **obj):
    obj.setdefault("metadata", {"user_id": "1", "plan": "plus"})
    return {"id": i, "type": kind, "created": created, "data": {"object": obj}}


def test_failed_apply_is_retried(uid, monkeypatch):
    e = ev("e1", "checkout.session.completed", 1, subscription="s1", payment_status="paid")
    with monkeypatch.context() as m:
        m.setattr(billing, "_apply", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            billing.apply_webhook_event(e)
    assert billing.apply_webhook_event(e) == "plus"


def test_late_update_cannot_revive(uid):
    billing.apply_webhook_event(ev("a", "customer.subscription.created", 10, id="s1", status="active",
                                   items={"data": [{"current_period_end": 4000000000}]}))
    assert billing._row(1)["plan_expires_at"].startswith("2096")
    billing.apply_webhook_event(ev("b", "customer.subscription.deleted", 30, id="s1"))
    assert billing.apply_webhook_event(ev("c", "customer.subscription.updated", 20, id="s1", status="active")) == "stale"
    assert billing._row(1)["plan"] == "free"


def test_null_session_expiry_is_rejected(uid):
    token = "t" * 40
    c = db.connect()  # a migrated database has a nullable column
    c.executescript("DROP TABLE sessions; CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, "
                    "user_id INTEGER, created_at TEXT, expires_at TEXT)")
    c.execute("INSERT INTO sessions (token_hash,user_id) VALUES (?,1)", (auth._hash_token(token),))
    c.commit(); c.close()
    with pytest.raises(Exception):
        auth.current_user("Bearer " + token)


def test_permissions_and_orphans(uid):
    assert db.data_dir().stat().st_mode & 0o077 == 0
    assert db.db_path().stat().st_mode & 0o077 == 0
    gone, demo = voice.cache_dir() / "clone9-x.m4a", voice.cache_dir() / "clone0-x.m4a"
    gone.write_bytes(b"1"); demo.write_bytes(b"1")
    voice.purge_orphan_audio()
    assert demo.exists() and not gone.exists()


def test_languages():
    assert languages.resolve("مرحبا كيف حالك") == "ar-SA"
    assert languages.resolve("Can you come over?") == "en-US"
    assert not languages.looks_english("Dzień dobry, miło cię widzieć.")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")
def test_webm_without_duration_and_watermark(tmp_path):
    src = tmp_path / "v.webm"
    with src.open("wb") as fh:  # piped output: no duration header
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=12:s=320x240",
                        "-c:v", "libvpx", "-f", "webm", "-"], stdout=fh, check=True)
    assert facebank.build_bank(src, tmp_path / "clone")
    assert watermark.burn(src, tmp_path / "m.mp4")


def test_prefetch_matches_page():
    from app import prefetch
    assert prefetch.first_clause("I am so happy to see you again, tell me about your whole day.") == "I am so happy to see you again,"
    assert prefetch.emotion_for("I am so happy!") == "happy"
    assert prefetch.emotion_for("Still here.") == "neutral"
