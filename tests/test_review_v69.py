import ast, hashlib, io, random, shutil, subprocess, time, wave
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app import audio_mark, auth, consent, db, main, voice, watermark

FF = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg")


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "d"))
    db.init_db()
    return tmp_path


def test_consent_mode_typo_stops_instead_of_guessing(monkeypatch):
    for value, want in (("", "record"), (" Enforce ", "enforce"), ("off", "off")):
        monkeypatch.setenv("TWINVISIT_CONSENT_CHECK", value)
        assert consent.mode() == want
    monkeypatch.setenv("TWINVISIT_CONSENT_CHECK", "recrod")
    with pytest.raises(RuntimeError):
        consent.mode()


def test_spoken_digits_count_as_the_number():
    assert consent.match("amber river 42 sings quiet", "amber river four two sings quiet")[0]


def test_record_mode_result_is_filled_in_later(data, monkeypatch):
    c = db.connect()
    c.execute("INSERT INTO users (id,email,password_hash) VALUES (1,'a@b.co','x')")
    c.execute("INSERT INTO clones (id,user_id,name,consent_phrase) VALUES (1,1,'n','p')")
    c.execute("INSERT INTO consent_events (clone_id,user_id,kind,phrase_hash,phrase_check,sample_sha256) "
              "VALUES (1,1,'activated','h','pending',?)", (hashlib.sha256(b"abc").hexdigest(),))
    c.commit(); c.close()
    monkeypatch.setattr(main.consent, "check", lambda *a: ("mismatch", 0.2))
    main._record_phrase_check({"id": 1, "consent_phrase": "p"}, 1, b"abc")
    c = db.connect()
    row = c.execute("SELECT kind, phrase_check FROM consent_events").fetchone()
    c.close()
    assert tuple(row) == ("activated", "mismatch")


@pytest.mark.parametrize("clone_id,served", [(0, True), (7, False)])
def test_mark_failure_silences_nobody_but_protects_people(data, monkeypatch, clone_id, served):
    monkeypatch.setenv("TWINVISIT_AUDIO_WATERMARK", "1")

    def broken(path):
        raise OSError("ffmpeg gone")
    monkeypatch.setattr(audio_mark, "embed", broken)
    monkeypatch.setattr(voice, "_transcode_aac", lambda p: None)
    if served:
        voice._marked_wav(clone_id, "a" * 32, lambda p: p.write_bytes(b"x"))
    else:
        with pytest.raises(OSError):
            voice._marked_wav(clone_id, "a" * 32, lambda p: p.write_bytes(b"x"))
    assert bool(list(voice.cache_dir().glob(f"clone{clone_id}-*"))) is served


@FF
def test_watermark_self_test(data):
    assert audio_mark.self_test()


@pytest.mark.parametrize("lang,speaks", [
    ("en-US", True), ("te-IN", True), ("zh-TW", True),
    ("ta-IN", False), ("ar-SA", False), ("pl-PL", False), ("ja-JP", False)])
def test_maya_voice_is_language_gated(data, monkeypatch, lang, speaks):
    asked = []
    monkeypatch.setattr(voice, "provider", lambda: "clone-fast")
    monkeypatch.setattr(voice, "request_voice",
                        lambda *a, **k: asked.append(1) or {"status": "pending"})
    out = voice.request_demo_voice("x", lang=lang)
    assert bool(asked) is speaks
    assert speaks or out["reason"] == "language"


def test_gate_matches_the_installed_voices():
    have = set()  # read, not imported: the worker needs torch
    for node in ast.parse(Path("app/clone_worker.py").read_text()).body:
        if isinstance(node, ast.Assign) and node.targets[0].id in ("PIPER_VOICES", "DEMO_VOICES"):
            have |= set(ast.literal_eval(node.value))
    assert voice.CLONE_FAST_LANGUAGES == have


def test_no_maya_voice_means_a_status_line_never_her_words():
    js = Path("static/app.js").read_text()
    block = js.split("if (demoState.noVoice) {")[1].split("return;\n")[0]
    assert "has no voice for this language" in block
    assert "answer" not in block and "demoBubble" not in block
    assert "speechSynthesis" not in block


@FF
def test_video_has_a_centre_mark(tmp_path):
    src, out = tmp_path / "s.mp4", tmp_path / "o.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=640x480:d=1",
                    "-pix_fmt", "yuv420p", str(src)], check=True)
    assert watermark.burn(src, out)
    centre = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(out), "-frames:v", "1",
         "-vf", "crop=240:80:200:200", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True, check=True).stdout
    assert max(centre) > 40


def test_billing_routes_moved_and_still_served(data):
    api = TestClient(main.app)
    assert api.get("/api/billing/plans").status_code == 200
    assert api.post("/api/billing/checkout", json={}).status_code == 401
    assert '"/api/billing/webhook"' in Path("app/routes_billing.py").read_text()


def test_instant_reply_time_in_process(data):
    api = TestClient(main.app)
    api.post("/api/demo/chat", json={"question": "hello"}, headers={"x-demo-token": "t" * 24})
    start = time.monotonic()
    r = api.post("/api/demo/chat", json={"question": "hello"}, headers={"x-demo-token": "t" * 24})
    assert r.status_code == 200 and time.monotonic() - start < 0.5


@pytest.mark.parametrize("behaviour,status", [("slow", 503), ("wrong", 422), ("right", 200)])
def test_enforce_mode_end_to_end(data, monkeypatch, behaviour, status):
    def check(*a):
        if behaviour == "slow":
            time.sleep(1.0)
        return ("matched" if behaviour != "wrong" else "mismatch"), 1.0
    monkeypatch.setenv("TWINVISIT_CONSENT_CHECK", "enforce")
    monkeypatch.setattr(main.consent, "check", check)
    monkeypatch.setattr(main, "CONSENT_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(main.mailer, "send_notice", lambda *a: None)
    c = db.connect()
    c.execute("INSERT INTO users (id,email,password_hash,age_confirmed) VALUES (1,'a@b.co','x',1)")
    c.execute("INSERT INTO clones (id,user_id,name,consent_phrase) VALUES (1,1,'n','amber river')")
    c.commit(); c.close()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(random.Random(1).randbytes(16000 * 2 * 3))
    wav = buf.getvalue()
    r = TestClient(main.app).post(
        "/api/clones/1/voice-sample",
        headers={"Authorization": "Bearer " + auth.create_session(1)},
        files={"file": ("s.wav", wav, "audio/wav")},
        data={"phrase": "amber river", "recorded_in_browser": "true"})
    assert r.status_code == status, r.text
    if behaviour == "wrong":  # refused for the words, nothing else
        assert "consent phrase" in r.json()["detail"]
