from app import brain, languages

def test_explicit_language_request():
    assert languages.resolve("speak in telugu") == "te-IN"
    assert languages.resolve("telugu lo matladu") == "te-IN"
    assert languages.resolve("hindi mein baat karo") == "hi-IN"
    assert languages.resolve("answer in hindi please") == "hi-IN"
    assert languages.resolve("hello how are you") == "en-US"

def test_garble_rejected():
    assert not brain._usable_reply("Hain! Hain! Hain!", "hi-IN")
    assert not brain._usable_reply("సెంపీంచంట్రాబాది స్థానికం మాథి", "te-IN", strict=True)
    assert brain._usable_reply("నేను బాగున్నాను, మీరు ఎలా ఉన్నారు?", "te-IN")
    assert brain._usable_reply("मैं ठीक हूँ, आप कैसे हैं?", "hi-IN")

def test_demo_instant_localized(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path/"data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_LOCAL_BRAIN", "0")
    from fastapi.testclient import TestClient
    from app import db, ratelimit
    ratelimit.reset(); db.init_db()
    from app.main import app
    h={"X-Demo-Token":"testtoken1234567890"}
    with TestClient(app) as c:
        for q,sp,script in [("hello","te-IN","\u0c00"),("speak in telugu","en-US","\u0c00"),
                            ("hindi mein baat karo","en-US","\u0900"),("ela unnaru","en-US","\u0c00")]:
            out=c.post("/api/demo/chat",headers=h,json={"question":q,"spoken_language":sp}).json()
            assert any(script<=ch<=chr(ord(script)+0x7f) for ch in out["answer"]), out
            assert out["language"] in ("te-IN","hi-IN"), out

def test_shell_v60():
    from pathlib import Path
    root=Path(__file__).parent.parent
    assert "twinvisit-shell-v132" in (root/"static/sw.js").read_text()
    assert 'picked !== "en-US" ? picked : (spokenOverride || detected)' in (root/"static/app.js").read_text()
