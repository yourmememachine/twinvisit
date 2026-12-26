from app import languages
from app.main import _chat_warm_fallback

def test_detect_any_language():
    assert languages.detect("नमस्ते, आप कैसे हैं?") == "hi-IN"
    assert languages.detect("నమస్కారం, మీరు ఎలా ఉన్నారు?") == "te-IN"
    assert languages.detect("Hola, ¿cómo estás?") == "es-ES"
    assert languages.detect("Bonjour, comment allez-vous ?") == "fr-FR"
    assert languages.detect("สวัสดีครับ") == "th-TH"  # beyond allowlist
    assert languages.detect("Hello there") == "en-US"

def test_fallback_replies_in_asked_language():
    assert "सवाल" in _chat_warm_fallback("मेरा नाम क्या है?", "Twin")
    assert "ప్రశ్న" in _chat_warm_fallback("నా పేరు ఏమిటి?", "Twin")
    assert "pregunta" in _chat_warm_fallback("¿Cómo estás hoy?", "Twin")
    assert "question" in _chat_warm_fallback("Bonjour, comment allez-vous ?", "Twin")

def test_detect_romanized_telugu_hindi():
    assert languages.detect("nuvvu evaru") == "te-IN"
    assert languages.detect("nee peru enti") == "te-IN"
    assert languages.detect("telugu lo matladu") == "te-IN"
    assert languages.detect("ivvala news enti") == "te-IN"
    assert languages.detect("tum kaun ho") == "hi-IN"
    assert languages.detect("aaj kya hua") == "hi-IN"
    assert languages.detect("hello how are you") == "en-US"

def test_resolve_spoken_language_wins_over_english_transcript():
    # English recognizer hearing Telugu -> English-looking text;
    # mic language (clone home) must win.
    assert languages.resolve("Just now", spoken_language="te-IN") == "te-IN"
    assert languages.resolve("Telugu mala", spoken_language="te-IN") == "te-IN"
    # Typed English (no spoken language) stays English.
    assert languages.resolve("hello how are you") == "en-US"
    # Detected language beats spoken mismatch.
    assert languages.resolve("नमस्ते", spoken_language="te-IN") == "hi-IN"

def test_smalltalk_and_fallback_forced_language():
    from app.main import _chat_smalltalk
    assert "నమస్కారం" in _chat_smalltalk("Hello", "Dillu", "te-IN")
    assert "ప్రశ్న" in _chat_warm_fallback("Just now", "Dillu", "te-IN")
    assert "सवाल" in _chat_warm_fallback("kuch batao", "Dillu", "hi-IN")

def test_mic_recognition_uses_clone_language():
    js = open("static/app.js").read()
    assert "chatState.lang = (picked && picked.language) || null" in js
    assert "chatSend(t, l || chatState.lang)" in js
    assert "spoken_language: lang" in js and "language: pickerLang || lang" in js
    # demo mic no longer borrows chat language
    assert 'rec.lang = chatState.lang' not in js

def test_clone_chat_answers_in_spoken_language(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("TWINVISIT_LOCAL_BRAIN", "0")
    from fastapi.testclient import TestClient
    from app import db, mailer, ratelimit
    ratelimit.reset(); mailer.outbox.clear(); db.init_db()
    from app.main import app
    with TestClient(app) as c:
        r = c.post("/api/auth/register", json={
            "email": "lang@example.com", "password": "correct horse battery",
            "display_name": "Lang", "age_confirmed": True})
        assert r.status_code == 201, r.text
        code = [m for m in mailer.outbox if m["purpose"] == "signup"][-1]["code"]
        v = c.post("/api/auth/register/verify", json={
            "pending_id": r.json()["pending_id"], "code": code})
        h = {"Authorization": "Bearer " + v.json()["token"]}
        clone = c.post("/api/clones", json={
            "name": "Dillu", "look": "Ocean Glow", "language": "te-IN"},
            headers=h).json()
        cid = clone["id"]
        # Romanized Telugu typed
        out = c.post(f"/api/clones/{cid}/chat", headers=h, json={
            "question": "nuvvu evaru, nee peru enti"}).json()
        assert out["language"] == "te-IN", out
        assert any("\u0c00" <= ch <= "\u0c7f" for ch in out["answer"]), out
        # English-looking mic transcript, spoken Telugu
        out = c.post(f"/api/clones/{cid}/chat", headers=h, json={
            "question": "Just now", "spoken_language": "te-IN"}).json()
        assert out["language"] == "te-IN", out
        assert any("\u0c00" <= ch <= "\u0c7f" for ch in out["answer"]), out
        # Romanized Hindi typed
        out = c.post(f"/api/clones/{cid}/chat", headers=h, json={
            "question": "tum kaun ho, kuch batao"}).json()
        assert out["language"] == "hi-IN", out
        assert any("\u0900" <= ch <= "\u097f" for ch in out["answer"]), out
        # Selected clone language wins over typed English (v86)
        out = c.post(f"/api/clones/{cid}/chat", headers=h, json={
            "question": "hello, how are you today"}).json()
        assert out["language"] == "te-IN", out
        # Explicit request overrides the selected language
        out = c.post(f"/api/clones/{cid}/chat", headers=h, json={
            "question": "answer in english please, how are you",
            "language": "te-IN"}).json()
        assert out["language"] == "en-US", out
