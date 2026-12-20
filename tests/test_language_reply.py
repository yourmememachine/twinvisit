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
