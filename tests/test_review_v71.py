import csv, hashlib, hmac, io, json, shutil, subprocess, sys, time
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app import consent, db, languages, main, watermark

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "d"))
    db.init_db()
    return TestClient(main.app)


def heldout():
    text = (ROOT / "docs/consent-heldout.tsv").read_text()
    return list(csv.DictReader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE))


def test_consent_error_rates_on_heldout_transcripts():
    """Synthetic speakers. A regression gate, not proof for real voices."""
    rows = heldout()
    honest = [r for r in rows if r["kind"] == "yes"]
    other = [r for r in rows if r["kind"] != "yes"]
    assert len(honest) == 90 and len(other) == 60
    assert sum(not consent.match(r["phrase"], r["heard"])[0] for r in honest) <= 9
    assert not any(consent.match(r["phrase"], r["heard"])[0] for r in other)


def test_consent_number_is_still_exact():
    assert consent.match("calm window 72 waits bright", "Calm Windows 72 weight sprite.")[0]
    assert not consent.match("calm window 72 waits bright", "Calm window 71 waits bright.")[0]


@pytest.mark.parametrize("question", ["hello", "who are you", "thank you",
                                      "how are you", "tell me a joke"])
def test_every_language_answers_in_itself(api, monkeypatch, question):
    monkeypatch.setattr(main, "_rate", lambda *a, **k: None)
    for item in languages.LANGUAGES:
        code = item if isinstance(item, str) else item[0]
        body = api.post("/api/demo/chat",
                        json={"question": question, "spoken_language": code},
                        headers={"x-demo-token": "t" * 24}).json()
        assert body["language"] == code
        assert code.startswith("en") or not languages.looks_english(body["answer"]), (code, body)


def signed(payload: bytes, secret: str, stamp: int) -> str:
    digest = hmac.new(secret.encode(), f"{stamp}.".encode() + payload, hashlib.sha256)
    return f"t={stamp},v1={digest.hexdigest()}"


def test_signed_webhook_through_the_route(api, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    c = db.connect()
    c.execute("INSERT INTO users (id,email,password_hash) VALUES (1,'a@b.co','x')")
    c.commit(); c.close()
    body = json.dumps({"id": "evt_1", "type": "checkout.session.completed", "created": 1,
                       "data": {"object": {"subscription": "sub_1", "payment_status": "paid",
                                           "metadata": {"user_id": "1", "plan": "plus"}}}}).encode()

    def send(header):
        return api.post("/api/billing/webhook", content=body,
                        headers={"stripe-signature": header})
    now = int(time.time())
    assert send(signed(body, "wrong", now)).status_code == 400
    assert send(signed(body, "whsec_test", now - 3600)).status_code == 400
    assert send(signed(body, "whsec_test", now)).json()["outcome"] == "plus"
    assert send(signed(body, "whsec_test", now)).json()["outcome"] == "duplicate"


def test_moved_routes_are_registered_once():
    seen = [(r.path, m) for r in main.app.routes if hasattr(r, "methods") for m in r.methods]
    assert len(seen) == len(set(seen))
    paths = {p for p, _ in seen}
    assert {"/api/capsules/inbox", "/api/checkins/due",
            "/api/clones/{clone_id}/safe-word/verify"} <= paths


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")
def test_remark_old_videos(api, tmp_path):
    folder = db.data_dir() / "uploads" / "user_1" / "clone_1"
    folder.mkdir(parents=True)
    old = folder / "video.webm"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=320x240:d=1",
                    "-c:v", "libvpx", str(old)], check=True)
    c = db.connect()
    c.execute("INSERT INTO users (id,email,password_hash) VALUES (1,'a@b.co','x')")
    c.execute("INSERT INTO clones (id,user_id,name,consent_phrase,clone_video_path) "
              "VALUES (1,1,'n','p',?)", (str(old),))
    c.commit(); c.close()

    def run(*extra):
        return subprocess.run([sys.executable, str(ROOT / "scripts/remark_videos.py"),
                               "2999-01-01", *extra], capture_output=True, text=True)
    assert "would mark" in run().stdout and old.exists()
    done = run("--apply")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not old.exists() and (folder / "video.mp4").stat().st_size > 0
    c = db.connect()
    stored = c.execute("SELECT clone_video_path FROM clones").fetchone()[0]
    c.close()
    assert stored.endswith("video.mp4")


def test_eval_script_refuses_small_samples():
    sys.path.insert(0, str(ROOT / "scripts"))
    import consent_eval
    assert "95% CI" in consent_eval.interval(1, 10)
    assert consent_eval.interval(0, 0) == "no samples"
