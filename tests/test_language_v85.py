from pathlib import Path
from app import brain
ROOT = Path(__file__).resolve().parent.parent

def test_shell85():
    assert "SHELL_VERSION = 104" in (ROOT/"app/main.py").read_text()
    assert "twinvisit-shell-v104" in (ROOT/"static/sw.js").read_text()

def test_cloud_science_answers_pass_gate():
    # Correct Gemini answers the old common-word quota rejected.
    assert brain._usable_reply(
        "కిరణజన్య సంయోగక్రియ అంటే మొక్కలు సూర్యకాంతి, నీరు మరియు కార్బన్ డై ఆక్సైడ్ సహాయంతో తమ ఆహారాన్ని తాము తయారు చేసుకునే ప్రక్రియ. ఈ సమయంలో మొక్కలు ఆక్సిజన్‌ను విడుదల చేస్తాయి.",
        "te-IN", "కిరణజన్య సంయోగక్రియ అంటే ఏమిటి?")
    assert brain._usable_reply(
        "प्रकाश संश्लेषण वह प्रक्रिया है जिसके द्वारा हरे पौधे सूर्य के प्रकाश, पानी और कार्बन डाइऑक्साइड का उपयोग करके अपना भोजन बनाते हैं।",
        "hi-IN", "प्रकाश संश्लेषण क्या है?")
    assert brain._usable_reply(
        "La fotosíntesis es el proceso en el que las plantas usan la luz del sol, el agua y el dióxido de carbono para producir su propio alimento.",
        "es-ES", "¿Qué es la fotosíntesis?")
    assert brain._usable_reply(
        "ஒளிச்சேர்க்கை என்பது தாவரங்கள் சூரிய ஒளி, நீர் மற்றும் கார்பன் டை ஆக்சைடைப் பயன்படுத்தி உணவைத் தயாரிக்கும் செயல்முறையாகும்.",
        "ta-IN", "ஒளிச்சேர்க்கை என்றால் என்ன?")

def test_english_leak_and_repetition_still_rejected():
    assert not brain._usable_reply(
        "Photosynthesis is how green plants use sunlight and water to make food and oxygen.",
        "te-IN")
    assert not brain._usable_reply(
        "Photosynthesis is how green plants use sunlight and water to make food and oxygen.",
        "es-ES")
    assert not brain._usable_reply("Hain! Hain! Hain!", "hi-IN")
    assert not brain._usable_reply("", "te-IN")

def test_local_strict_garble_still_rejected():
    assert not brain._usable_reply("आसमान है र नी भी नहीं है।", "hi-IN", strict=True)

def test_soft_language_rule():
    r = brain._strict_language_rule("te-IN")
    assert "mainly in" in r and "technical terms" in r
    assert "Never use English words" not in r

def test_gemini_retry_wired():
    src = (ROOT/"app/brain.py").read_text()
    assert "attempts = 2" in src and "short-prompt retry" in src
