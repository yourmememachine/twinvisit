"""Watermark-hardening tests for CloneMe Live.

The owner's rule: in any case the watermark should not be deleted.
These tests pin the code so it stays true:

- the frame painter paints the "CloneMe Live" watermark into every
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
  canvas chunks.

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


def test_frontend_reads_no_query_or_storage_flags():
    # No query-parameter or web-storage reads exist in the client at
    # all, so no URL or stored flag can reach the painter.
    for gate in ("URLSearchParams", "location.search",
                 "localStorage", "sessionStorage"):
        assert gate not in JS, gate


def test_api_has_no_watermark_field(tmp_path, monkeypatch):
    monkeypatch.setenv("CLONEMELIVE_DATA_DIR", str(tmp_path / "data"))
    from fastapi.testclient import TestClient
    from app import db, ratelimit
    ratelimit.reset()
    db.init_db()
    from app.main import app
    with TestClient(app) as client:
        schema = client.get("/openapi.json")
        # Schema pages are disabled in this build; if they ever come
        # back, no watermark field may appear in them either.
        if schema.status_code == 200:
            assert "watermark" not in schema.text.lower()
        token = client.post("/api/auth/register", json={
            "email": "wm@example.com", "password": "password123",
            "display_name": "Wm", "age_confirmed": True,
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
    # The refusal returns before any recorder is created.
    handler = _function_body(JS, "drawRecordFrame")  # painter exists
    record_at = JS.index('if (!stream) {')
    refusal = JS[record_at:JS.index("const made = makeRecorder", record_at)]
    assert "return;" in refusal
    assert "mirror-status" in refusal


def test_download_is_built_only_from_recorded_canvas_chunks():
    # One session download name, fed by the recorded chunks of the
    # canvas stream — no second path re-saves or exports the feed.
    assert JS.count("clonemelive-session.") == 1
    assert "new Blob(state.recordedChunks" in JS
    assert '$("mirror-recording").src = url' in JS
    assert '$("mirror-download")' in JS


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
