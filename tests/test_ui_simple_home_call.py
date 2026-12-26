"""Simple UI pins: one primary action, decluttered call screen,
Family naming, landing trust row. Watermark plate stays."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static/app.js").read_text()
HTML = (ROOT / "static/index.html").read_text()
CSS = (ROOT / "static/style.css").read_text()


def test_home_state_based_primary_and_three_secondary():
    home = HTML[HTML.index('id="view-home"'):HTML.index('id="view-create"')]
    assert home.count('class="btn primary') == 1
    assert 'id="home-primary"' in home and "Create my Twin" in home
    assert "Improve my Twin" in home
    grid = home[home.index("home-secondary-grid"):]
    grid = grid[:grid.index("</div>")]
    assert grid.count("data-go=") == 3
    for label in ("Family", "Memories", "Settings"):
        assert label in grid
    assert '"Talk to " + act.name' in JS
    assert "loadHomePortrait" in JS and "face-bank/neutral.jpg" in JS


def test_call_screen_decluttered_watermark_kept():
    chat = HTML[HTML.index('id="view-chat"'):HTML.index('id="view-mirror"')]
    assert 'id="chat-talk"' in chat and "Talk" in chat
    assert 'id="chat-type-toggle"' in chat and ">Type</button>" in chat
    assert 'id="chat-more"' in chat and 'id="chat-more-sheet"' in chat
    sheet = chat[chat.index('id="chat-more-sheet"'):]
    for cid in ("chat-mute", "chat-voice", "chat-camera-toggle",
                "chat-test-sound", "chat-diag"):
        assert f'id="{cid}"' in sheet, cid
    assert 'class="call-timer hidden" id="chat-timer"' in chat
    assert 'class="row chat-input-row hidden" id="chat-composer"' in chat
    assert '<span class="watermark">TwinVisit</span>' in chat
    assert "openChatComposer" in JS


def test_landing_one_cta_trust_and_language():
    land = HTML[HTML.index('id="auth-welcome"'):HTML.index('id="auth-card"')]
    assert "Create my Twin" in land and "See how it works" in land
    for t in ("Private", "Family you choose", "Any language",
              "Talk to your twin.", "Your face. Your voice. Private."):
        assert t in land
    assert 'id="landing-language"' in land
    assert "initLandingLanguage" in JS


def test_family_naming_and_guided_stop_note():
    assert "<h1>Family</h1>" in HTML
    assert "My Circle" not in HTML
    assert ">Family</button>" in HTML  # bottom nav
    assert "You can stop at any time" in HTML
    assert "GUIDE_STOP_NOTE" in JS
    # progress bar comes before instruction in the guide banner
    banner = HTML[HTML.index('id="guide-banner"'):]
    assert banner.index("guide-progress") < banner.index("guide-instruction")
    assert banner.index("guide-instruction") < banner.index("guide-step")
    # language picker before the consent phrase
    create = HTML[HTML.index('id="view-create"'):]
    assert create.index('id="record-language-row"') < create.index(
        'id="consent-phrase"')


def test_large_touch_targets_self_hosted_fonts():
    assert ".home-primary { min-height: 76px" in CSS
    assert ".talk-big" in CSS and "min-height: 68px" in CSS
    assert "fonts.googleapis" not in HTML and "fonts.googleapis" not in CSS
