"""Multilingual Talk tests for TwinVisit.

The owner's order: "it should talk any language." These tests pin:

- the server validates every talk line's language against one
  allowlist (app/languages.py) — real BCP-47 codes are accepted,
  junk is refused with 422 and never stored;
- the language is stored with the line, returned in the list, and
  present in the text export; lines saved without one default to
  English, and a pre-language database gains the column by
  migration with its old lines defaulted;
- the frontend picker offers exactly the server's allowlist plus
  an Auto default, and Auto's detection is done in-house: the
  detect function is executed (via node, when available) against
  sample lines in each script family, and statically checked for
  its script ranges and Latin word hints otherwise;
- speech uses the line's language: the utterance lang is set from
  it, a matching device voice is preferred, and replaying a saved
  line speaks it in ITS language.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import io
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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


def _register(client, email="sam@example.com"):
    res = client.post("/api/auth/register", json={
        "email": email, "password": "Str0ng!Pass-42", "display_name": "Sam", "age_confirmed": True})
    assert res.status_code == 201, res.text
    from app import mailer
    code = [m for m in mailer.outbox if m["to"] == email and m["purpose"] == "signup"][-1]["code"]
    done = client.post("/api/auth/register/verify",
                       json={"pending_id": res.json()["pending_id"], "code": code})
    assert done.status_code == 201, done.text
    return done.json()["token"]


def _headers(token):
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


WAV_BYTES = _real_wav()


def _active_clone(client, token):
    res = client.post("/api/clones", json={"name": "Poly", "look": "Ocean Glow"}, headers=_headers(token))
    assert res.status_code == 201, res.text
    clone = res.json()
    files = {"file": ("sample.wav", io.BytesIO(WAV_BYTES), "audio/wav")}
    data = {"phrase": clone["consent_phrase"], "recorded_in_browser": "true"}
    res = client.post(f"/api/clones/{clone['id']}/voice-sample",
                      files=files, data=data, headers=_headers(token))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "active"
    return res.json()


def _talk(client, token, clone_id, text, language=None):
    body = {"text": text}
    if language is not None:
        body["language"] = language
    return client.post(f"/api/clones/{clone_id}/talks", json=body, headers=_headers(token))


# ----- allowlist validation -----

REQUIRED_CODES = [
    "en-US", "hi-IN", "te-IN", "ta-IN", "pa-IN", "ur-PK", "es-ES",
    "fr-FR", "de-DE", "it-IT", "pt-PT", "ar-SA", "bn-IN", "zh-CN",
    "ja-JP", "ko-KR", "ru-RU",
]


def test_allowlist_covers_the_required_languages():
    from app import languages
    for code in REQUIRED_CODES:
        assert code in languages.ALLOWED_LANGUAGES, code
        assert re.fullmatch(r"[a-z]{2,3}-[A-Z]{2}", code), code


@pytest.mark.parametrize("code", REQUIRED_CODES)
def test_valid_language_codes_accepted(client, code):
    token = _register(client)
    clone = _active_clone(client, token)
    res = _talk(client, token, clone["id"], "a line", code)
    assert res.status_code == 201, res.text
    assert res.json()["language"] == code


@pytest.mark.parametrize("junk", [
    "xx-YY", "english", "en_US", "EN-us", "hi", "", "  ",
    "hi-IN extra", "hi-IN\x00", "<script>", "en-US; DROP TABLE talks",
])
def test_junk_language_rejected(client, junk):
    token = _register(client)
    clone = _active_clone(client, token)
    res = _talk(client, token, clone["id"], "a line", junk)
    assert res.status_code == 422, (junk, res.text)
    talks = client.get(f"/api/clones/{clone['id']}/talks", headers=_headers(token)).json()["talks"]
    assert talks == []  # nothing was stored


def test_language_defaults_to_english_when_omitted(client):
    token = _register(client)
    clone = _active_clone(client, token)
    res = _talk(client, token, clone["id"], "plain line")
    assert res.status_code == 201, res.text
    assert res.json()["language"] == "en-US"


# ----- persistence, history, export -----

def test_language_persisted_listed_and_exported(client):
    token = _register(client)
    clone = _active_clone(client, token)
    assert _talk(client, token, clone["id"], "Namaste doston", "hi-IN").status_code == 201
    assert _talk(client, token, clone["id"], "Hola amigos", "es-ES").status_code == 201
    assert _talk(client, token, clone["id"], "Hello friends").status_code == 201
    talks = client.get(f"/api/clones/{clone['id']}/talks", headers=_headers(token)).json()["talks"]
    assert [(t["text"], t["language"]) for t in talks] == [
        ("Namaste doston", "hi-IN"),
        ("Hola amigos", "es-ES"),
        ("Hello friends", "en-US"),
    ]
    export = client.get(f"/api/clones/{clone['id']}/talks/export", headers=_headers(token))
    assert export.status_code == 200
    assert "(hi-IN) Namaste doston" in export.text
    assert "(es-ES) Hola amigos" in export.text
    assert "(en-US) Hello friends" in export.text


def test_talks_language_column_migrates_old_databases(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    conn = sqlite3.connect(data / "clonemelive.db")
    conn.execute(
        "CREATE TABLE talks (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "clone_id INTEGER NOT NULL, user_id INTEGER NOT NULL, "
        "text TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    conn.execute("INSERT INTO talks (clone_id, user_id, text) VALUES (1, 1, 'old line')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(data))
    from app import db
    db.init_db()
    conn = db.connect()
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(talks)")}
        assert "language" in cols
        row = conn.execute("SELECT text, language FROM talks").fetchone()
        assert row["text"] == "old line"
        assert row["language"] == "en-US"  # pre-language lines default to English
    finally:
        conn.close()


# ----- frontend: picker, detection, speech -----

def _js_language_codes():
    block = JS[JS.index("const TALK_LANGUAGES"):JS.index("];", JS.index("const TALK_LANGUAGES"))]
    return re.findall(r'\["([a-z]{2,3}-[A-Z]{2})",', block)


def test_picker_matches_server_allowlist():
    from app import languages
    assert set(_js_language_codes()) == set(languages.ALLOWED_LANGUAGES)


def test_picker_present_with_auto_default():
    assert 'id="talk-language"' in HTML
    assert '"Auto — match what I type"' in JS or 'auto.textContent = "Auto — match what I type"' in JS
    assert 'auto.value = "auto"' in JS
    assert 'sel.value = "auto"; // Auto is the default' in JS
    # Say it resolves the language through the picker/Auto path.
    assert "talkLanguageFor(text)" in JS
    assert "body: { text, language }" in JS


def test_detection_is_in_house_no_network():
    body = JS[JS.index("function detectLanguage"):JS.index("function talkLanguageFor")]
    assert "fetch(" not in body and "XMLHttpRequest" not in body
    for escape in (r"\u0900-\u097F", r"\u0C00-\u0C7F", r"\u0B80-\u0BFF",
                   r"\u0980-\u09FF", r"\u0600-\u06FF", r"\u4E00-\u9FFF",
                   r"\u3040-\u30FF", r"\uAC00-\uD7AF", r"\u0400-\u04FF"):
        assert escape in body, escape
    assert "LATIN_WORD_HINTS" in JS


DETECT_CASES = [
    ("नमस्ते आप कैसे हैं", "hi-IN"),          # Devanagari
    ("నమస్కారం మీరు ఎలా ఉన్నారు", "te-IN"),      # Telugu
    ("வணக்கம் நீங்கள் எப்படி இருக்கிறீர்கள்", "ta-IN"),  # Tamil
    ("আপনি কেমন আছেন ধন্যবাদ", "bn-IN"),       # Bengali
    ("ਸਤਿ ਸ੍ਰੀ ਅਕਾਲ ਤੁਸੀਂ ਕਿਵੇਂ ਹੋ", "pa-IN"),    # Gurmukhi
    ("السلام علیکم آپ کیسے ہیں ٹھیک", "ur-PK"),  # Arabic script, Urdu letters
    ("مرحبا كيف حالك اليوم", "ar-SA"),         # Arabic
    ("你好吗 谢谢你们", "zh-CN"),               # Han
    ("こんにちは 元気ですか", "ja-JP"),          # Kana (with kanji)
    ("안녕하세요 감사합니다", "ko-KR"),          # Hangul
    ("привет как дела спасибо", "ru-RU"),     # Cyrillic
    ("hola gracias por la fiesta señor", "es-ES"),
    ("bonjour merci beaucoup vous êtes", "fr-FR"),
    ("und ich danke für die hilfe", "de-DE"),
    ("ciao grazie mille buongiorno", "it-IT"),
    ("olá obrigado você muito bom", "pt-PT"),
    ("hello how are you today", "en-US"),
]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_detect_language_executes_correctly():
    start = JS.index("const LATIN_WORD_HINTS")
    end = JS.index("function talkLanguageFor")
    script = JS[start:end] + "\nconst cases = " + json.dumps(
        [list(c) for c in DETECT_CASES], ensure_ascii=False) + ";\n"
    script += (
        "let bad = 0;\n"
        "for (const [text, want] of cases) { const got = detectLanguage(text); "
        "if (got !== want) { bad++; console.log('FAIL', got, 'want', want); } }\n"
        "process.exit(bad ? 1 : 0);\n"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_speech_sets_lang_and_prefers_matching_voice():
    body = JS[JS.index("function speak("):JS.index("async function renderTalkHistory")]
    assert "utter.lang = useLang" in body
    assert "voiceForLanguage(useLang)" in body
    # Fallback chain: matching voice, then default voice, then first.
    assert 'deviceVoices.find((v) => v.default)' in body
    vf = JS[JS.index("function voiceForLanguage"):JS.index("function speak(")]
    assert 'lang.split("-")[0]' in vf  # base-language fallback


def test_replay_speaks_saved_line_in_its_language():
    assert "speak(t.text, cloneById(sel.value), lineLang)" in JS
    assert 'const lineLang = t.language || "en-US";' in JS
    # ...and the history shows the language to the user.
    assert "TALK_LANGUAGE_NAMES[lineLang]" in JS


def test_talk_fine_print_is_honest():
    talk = HTML[HTML.index('id="view-talk"'):HTML.index('id="view-clones"')]
    assert "device's voice for that language" in talk
    assert "labelled backup voice" in talk
    assert "English, Spanish, French, Hindi, Telugu and Chinese" in talk
    assert "not your own cloned voice yet" not in talk
