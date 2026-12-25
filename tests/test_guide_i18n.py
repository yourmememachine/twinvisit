"""Guided enrollment in any language: picker, localized prompts,
copy-the-face cues, RTL, persisted clone language."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()
HTML = (ROOT / "static/index.html").read_text()
CSS = (ROOT / "static/style.css").read_text()
MAIN = (ROOT / "app/main.py").read_text()
DB = (ROOT / "app/db.py").read_text()

GUIDE_CODES = ["en-US", "hi-IN", "te-IN", "es-ES", "fr-FR", "ar-SA",
               "ur-PK", "pa-IN", "ta-IN", "bn-IN", "pt-PT", "de-DE",
               "zh-CN", "zh-TW"]
KEYS = ["picker", "copy", "step", "neutral", "smile", "happy",
        "surprised", "sad", "thinking", "stern", "blink", "done",
        "show", "hold", "light", "bright", "closer", "straight",
        "hear", "cant", "noVoice", "louder", "follow", "quick",
        "intro", "checking", "silence", "good", "recorded",
        "tooDark", "tooBright"]


def _i18n_block():
    start = JS.index("const GUIDE_I18N = {")
    end = JS.index("\n};", start)
    return JS[start:end]


def test_all_guide_languages_complete():
    block = _i18n_block()
    for code in GUIDE_CODES:
        assert f'"{code}": {{' in block, code
        # each language carries every prompt key + 5 read lines
        seg = block.split(f'"{code}": {{', 1)[1]
        seg = seg.split('\n"', 1)[0] if code != GUIDE_CODES[-1] else seg
        for key in KEYS:
            assert re.search(rf"\b{key}:", seg), (code, key)
        assert seg.count("read:[") == 1, code
    # native picker names (no English needed to find your language)
    for name in ("हिन्दी", "తెలుగు", "Español", "Français", "العربية",
                 "اردو", "ਪੰਜਾਬੀ", "தமிழ்", "বাংলা", "Português", "Deutsch",
                 "简体中文", "繁體中文"):
        assert name in JS, name


def test_picker_cue_rtl_and_persistence():
    assert 'id="record-language"' in HTML
    assert 'id="guide-cue"' in HTML and 'id="guide-cue-preview"' in HTML
    assert "guideFaceCue" in JS and "setGuideCue(step.name)" in JS
    for expr in ("neutral", "read", "smile", "happy", "surprised",
                 "sad", "thinking", "stern", "blink", "done"):
        assert re.search(rf"\b{expr}:\s*{{", JS), expr
    assert 'GUIDE_RTL = new Set(["ar-SA", "ur-PK"])' in JS
    assert 'setAttribute("dir", dir)' in JS
    assert "twinvisit_guide_language" in JS  # device persistence
    assert "initGuideLanguage(draft)" in JS  # clone-language default
    assert 'form.append("language", guideLang())' in JS
    assert ".guide-cue" in CSS and "cueTalk" in CSS


def test_clone_language_backend():
    assert '"language": "TEXT NOT NULL DEFAULT' in DB  # migration
    assert "language TEXT NOT NULL DEFAULT 'en-US'" in DB  # schema
    # create + patch validate against the allowlist
    assert MAIN.count("class CloneBody") == 1
    assert "body.language" in MAIN
    assert "language: str = Form(languages.DEFAULT_LANGUAGE)" in MAIN
    assert "languages.is_allowed(language)" in MAIN
    # voice reply base-language fallback to clone home language
    assert 'clone.get("language")' in MAIN


def test_shell_v29():
    from app.main import SHELL_VERSION as v
    assert f"twinvisit-shell-v{v}" in (ROOT / "static/sw.js").read_text()
    assert f"/app.js?v={v}" in HTML
