"""Full button sweep regressions (2026-12-20): no dead/disabled buttons."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
CSS = (ROOT / "static" / "style.css").read_text()
HTML = (ROOT / "static" / "index.html").read_text()


def test_demo_typing_never_hides_clone_call_controls():
    # The leak: body.demo-typing hid ALL .call-controls, so after typing
    # to Maya the clone Talk/Type/End buttons vanished on later screens.
    assert "body.demo-typing #view-demo .call-controls" in CSS
    assert "body.demo-typing .call-controls" not in CSS
    # Leaving demo clears typing mode + composer.
    assert 'document.body.classList.remove("demo-typing")' in JS
    # Typing mode has an exit back to Talk/Type/End.
    assert 'id="demo-type-close"' in HTML
    assert '$("demo-type-close").addEventListener' in JS


def test_mirror_record_never_dead_disabled():
    assert 'id="mirror-record" class="mirror-record-btn" disabled' not in HTML
    assert "Starting camera" in JS  # tap explains + starts camera


def test_plan_buy_always_gives_feedback():
    assert "btn.disabled = false" in JS
    assert "Payments opening soon" in JS
    assert "This is your current plan" in JS


def test_say_a_line_screen_reachable():
    assert 'id="chat-lines"' in HTML
    assert 'show("lines")' in JS
    assert 'if (view === "lines") view = "talk"' in JS


def test_family_shared_inbox_buttons_not_css_hidden():
    declutter = CSS[CSS.index("Declutter (owner order)"):]
    assert "#shared-load" not in declutter.split("}")[0]
    assert "#inbox-load" not in declutter.split("}")[0]
    assert 'id="shared-load"' in HTML and 'id="inbox-load"' in HTML


def test_room_owner_tools_visible():
    declutter = CSS[CSS.index("Declutter (owner order)"):]
    assert "#room-owner-tools" not in declutter.split("}")[0]
