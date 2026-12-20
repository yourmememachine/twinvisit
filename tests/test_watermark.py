"""Watermark-hardening tests for TwinVisit.

The owner's rule: in any case the watermark should not be deleted.
These tests pin the code so it stays true:

- the frame painter paints the "TwinVisit" watermark into every
  recorded frame in three placements (solid corner mark, centre mark
  over the clone figure, faint diagonal tiling), from one painter
  function that takes no options and has no branch that can skip a
  mark;
- no setting, toggle, query parameter, storage flag or API field
  anywhere in the app can disable, hide or weaken the watermark;
- there is no raw-feed fallback: the mirror recorder only ever
  records the painted canvas, and a browser that cannot record the
  canvas is refused with the reason shown, never handed an unmarked
  recording;
- the only downloadable session file is built from the recorded
  canvas chunks;
- the consent camera recording gets exactly the same treatment:
  painted by the same painter onto its own canvas, recorded only
  from that canvas, and refused in plain words when a browser
  cannot record the painted canvas — never an unmarked file.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
HTML = (ROOT / "static" / "index.html").read_text()


def _function_body(src, name):
    """Extract a top-level function's body by brace matching."""
    start = src.index(f"function {name}(")
    i = src.index("{", start)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[start:j + 1]
    raise AssertionError(f"unbalanced braces in {name}")


# ----- (i) the painter always paints, in all three placements -----

def test_painter_signature_takes_no_options():
    # Only the drawing context and the frame size: there is no
    # options/settings argument a caller could use to weaken a mark.
    assert "function paintWatermark(ctx, W, H)" in JS


def test_painter_paints_all_three_placements():
    body = _function_body(JS, "paintWatermark")
    # The label is drawn at least three times: tiled loop, centre,
    # corner.
    assert body.count("fillText(label") >= 3
    # (b) faint diagonal tiling across the whole frame.
    assert "globalAlpha = 0.13" in body
    assert "rotate(" in body
    assert "stepX" in body and "stepY" in body
    # (c) a mark across the centre, over the clone figure's region.
    assert "H * 0.52" in body
    assert "globalAlpha = 0.5" in body
    # (a) a solid legible mark on a backing plate in a bottom corner.
    assert "H - 48" in body
    assert 'fillStyle = "#ffd98a"' in body


def test_painter_has_no_branch_that_can_skip_a_mark():
    body = _function_body(JS, "paintWatermark")
    # No conditionals, no early returns: if the painter runs, every
    # mark is painted. (The tiling uses for-loops only.)
    assert not re.search(r"\bif\b", body)
    assert not re.search(r"\breturn\b", body)
    assert "?" not in body.replace("system-ui, sans-serif", "")
    # The painter consults no outside state that could gate it.
    for gate in ("state.", "localStorage", "sessionStorage",
                 "URLSearchParams", "location.search", "document."):
        assert gate not in body, gate


def test_frame_painter_calls_watermark_unconditionally():
    body = _function_body(JS, "drawRecordFrame")
    # A plain top-level statement in the frame painter — not nested
    # inside any if/else — so every painted frame carries the marks,
    # including frames painted before the camera image is ready.
    assert re.search(r"(?m)^  paintWatermark\(ctx, W, H\);", body)
    call_at = body.index("paintWatermark(ctx, W, H);")
    head = body[:call_at]
    assert "if (state.poseLandmarks)" in head  # pose dots may vary…
    # …but nothing between the video paint and the watermark call
    # returns early or branches around it.
    between = head[head.rindex("poseLandmarks"):]
    assert "return" not in between


# ----- (ii) no toggle surface anywhere -----

TOGGLE_TOKENS = (
    "watermark_off", "watermarkOff", "no_watermark", "noWatermark",
    "disable_watermark", "disableWatermark", "hide_watermark",
    "watermark_enabled", "watermarkEnabled", "watermark_toggle",
    "remove_watermark", "watermark=false", "watermark = false",
    "watermark: false", "watermark: 0", "wm_off", "withoutWatermark",
    "without_watermark",
)


def _shipped_sources():
    for rel in ("static/app.js", "static/index.html", "static/style.css",
                "app/main.py", "app/auth.py", "app/db.py",
                "app/phrases.py", "app/ratelimit.py"):
        yield rel, (ROOT / rel).read_text()


def test_no_watermark_toggle_in_any_shipped_source():
    for rel, text in _shipped_sources():
        for token in TOGGLE_TOKENS:
            assert token not in text, (rel, token)


def test_frontend_reads_no_query_flags_and_storage_is_token_only():
    # No query-parameter reads exist in the client at all, so no URL
    # flag can reach the painter.
    for gate in ("URLSearchParams", "location.search"):
        assert gate not in JS, gate
    # localStorage holds exactly one thing in the client — the
    # connection-mode picture preference under its own key — so no
    # stored flag can reach the painter from there either. Every
    # localStorage call must be one of the two preference calls,
    # and the painter itself consults no storage (checked above).
    assert 'const CONN_MODE_KEY = "twinvisit_conn_mode";' in JS
    ls_calls = re.findall(r"localStorage\.\w+\([^)]*\)", JS)
    assert ls_calls, "the connection-mode preference must use localStorage"
    for call in ls_calls:
        assert re.fullmatch(
            r"localStorage\.(?:getItem\((?:CONN_MODE_KEY|GUIDE_LANG_KEY|\"twinvisit-talk-\" \+ clone\.id)"
            r"|setItem\((?:CONN_MODE_KEY|GUIDE_LANG_KEY|\"twinvisit-talk-\" \+ clone\.id), [^)]*)\)", call), call
    # sessionStorage exists for exactly one thing — the session
    # token, under its one allowlisted key — so no stored flag can
    # reach the painter either. Every sessionStorage call in the
    # client must be one of the three token-helper calls.
    calls = re.findall(r"sessionStorage\.\w+\([^)]*\)", JS)
    assert calls, "the token helpers must use sessionStorage"
    for call in calls:
        assert re.fullmatch(
            r"sessionStorage\.(?:setItem\(TOKEN_KEY, token"
            r"|getItem\(TOKEN_KEY"
            r"|removeItem\(TOKEN_KEY)\)", call), call
    assert 'const TOKEN_KEY = "twinvisit_token";' in JS


def test_api_has_no_watermark_field(tmp_path, monkeypatch):
    monkeypatch.setenv("TWINVISIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TWINVISIT_MAIL_MODE", "capture")
    monkeypatch.setenv("TWINVISIT_ALLOW_CAPTURE", "1")
    from fastapi.testclient import TestClient
    from app import db, mailer, ratelimit
    ratelimit.reset()
    mailer.outbox.clear()
    db.init_db()
    from app.main import app
    with TestClient(app) as client:
        schema = client.get("/openapi.json")
        # Schema pages are disabled in this build; if they ever come
        # back, no watermark field may appear in them either.
        if schema.status_code == 200:
            assert "watermark" not in schema.text.lower()
        started = client.post("/api/auth/register", json={
            "email": "wm@example.com", "password": "Str0ng!Pass-42",
            "display_name": "Wm", "age_confirmed": True,
        })
        assert started.status_code == 201, started.text
        code = [m for m in mailer.outbox
                if m["to"] == "wm@example.com" and m["purpose"] == "signup"][-1]["code"]
        token = client.post("/api/auth/register/verify", json={
            "pending_id": started.json()["pending_id"], "code": code,
        }).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        # Mass-assignment attempt: watermark fields are ignored, and
        # the clone carries no watermark state to flip.
        res = client.post("/api/clones", headers=headers, json={
            "name": "Marked", "look": "Violet Beam", "pitch": 1.0,
            "speed": 1.0, "watermark": False, "watermark_off": True,
        })
        assert res.status_code == 201, res.text
        clone = res.json()
        assert "watermark" not in clone
        got = client.get(f"/api/clones/{clone['id']}", headers=headers)
        assert "watermark" not in got.json()


# ----- (iii) no unmarked fallback, no clean copy -----

def test_recorder_only_ever_records_the_painted_canvas():
    # Exactly one canvas capture for the session recording, and the
    # raw camera stream is never handed to a recorder.
    assert JS.count("recordCanvas.captureStream(30)") == 1
    assert "stream = state.mirrorStream" not in JS
    assert "makeRecorder(state.mirrorStream" not in JS
    assert "makeRecorder(stream, \"video\")" in JS


def test_unmarked_recording_is_refused_with_the_reason_shown():
    assert "never records without the watermark burned in" in JS
    assert "Recording is off in this browser" in JS
    # The refusal returns before any recorder is created. (Scoped to
    # the mirror handler: the consent handler carries the same
    # refusal, pinned separately below.)
    handler_at = JS.index('$("mirror-record")')
    record_at = JS.index('if (!stream) {', handler_at)
    refusal = JS[record_at:JS.index("const made = makeRecorder", record_at)]
    assert "return;" in refusal
    assert "mirror-status" in refusal


def test_download_is_built_only_from_recorded_canvas_chunks():
    # One session download name, fed by the recorded chunks of the
    # canvas stream — no second path re-saves or exports the feed.
    assert JS.count("twinvisit-session.") == 1
    assert "new Blob(state.recordedChunks" in JS
    assert '$("mirror-recording").src = url' in JS
    assert '$("mirror-download")' in JS


# ----- the consent recording gets the same treatment -----

def _consent_region():
    """The consent-recording code: canvas painter + record handler,
    from the consent canvas declaration to the mirror section."""
    start = JS.index("const consentCanvas")
    end = JS.index("/* ---------- mirror ---------- */", start)
    return JS[start:end]


def test_consent_frame_painter_uses_the_same_watermark_painter():
    body = _function_body(JS, "drawConsentFrame")
    # A plain top-level statement in the consent frame painter — not
    # nested inside any if/else — so every painted consent frame
    # carries all three marks from the one shared painter.
    assert re.search(r"(?m)^  paintWatermark\(ctx, W, H\);", body)
    call_at = body.index("paintWatermark(ctx, W, H);")
    head = body[:call_at]
    # The camera image may lag; nothing before the watermark call
    # returns early or branches around it.
    assert "return" not in head[head.index("const video"):]


def test_consent_recorder_never_records_the_raw_stream():
    region = _consent_region()
    # The only stream the consent recorder is built from is the
    # painted consent canvas; the raw camera stream is never handed
    # to a recorder on this path either.
    assert "makeRecorder(consentStream" not in JS
    assert "makeRecorder(consentCanvas" not in JS
    assert JS.count("consentCanvas.captureStream(30)") == 1
    assert region.count("captureStream(30)") == 1
    # The canvas stream is what the recorder is made from, and the
    # live mic track is mixed into that canvas stream.
    assert 'const { rec, mime } = makeRecorder(stream, "video");' in region
    assert "stream.addTrack(audio[0])" in region


def test_consent_recording_refused_when_canvas_cannot_be_recorded():
    region = _consent_region()
    # Same plain-words refusal as the mirror path, shown in the
    # create screen's own error line, returning before any recorder
    # is created.
    refusal_at = region.index("if (!stream) {")
    refusal = region[refusal_at:region.index("makeRecorder", refusal_at)]
    assert "create-error" in refusal
    assert "never records without the watermark burned in" in refusal
    assert "marked consent view" in refusal
    assert "return;" in refusal


def test_consent_download_built_only_from_painted_canvas_chunks():
    region = _consent_region()
    # One consent download name, fed by the chunks recorded from the
    # painted canvas stream — no second path saves the raw feed.
    assert JS.count("twinvisit-consent.") == 1
    assert "new Blob(chunks" in region
    assert "consentDrawing = true;" in region
    assert "drawConsentFrame();" in region


def test_docs_cover_consent_recordings_under_the_watermark():
    for rel in ("PRIVACY.md", "README.md", "static/index.html"):
        text = _flat(rel)
        assert "consent camera recording" in text, rel


# ----- docs state the rule, without overclaiming -----

def _flat(rel):
    return re.sub(r"\s+", " ", (ROOT / rel).read_text().replace("*", ""))


def test_docs_state_always_on_no_off_switch():
    for rel in ("PRIVACY.md", "README.md", "static/index.html"):
        text = _flat(rel)
        assert "no off switch" in text, rel
        assert "burned into" in text, rel


def test_docs_are_honest_about_the_limit():
    # The rule is strong inside the app; the docs must not claim it
    # defeats a determined external video editor.
    for rel in ("PRIVACY.md", "README.md", "static/index.html"):
        text = _flat(rel).lower()
        assert "outside software" in text or "external video editor" in text, rel
