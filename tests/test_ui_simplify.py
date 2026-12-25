"""UI simplification pins.

The create flow is one screen now: name, one recording (consent
attestation and voice sample in a single take), one confirm tick,
one button. These tests pin the pieces that must not drift back:

- audio recording prefers webm/opus over mp4, because Chrome's
  audio/mp4 carries the generic "isom" container brand that the
  server's audio sniffer refuses — recording mp4 in Chrome made
  every voice sample unsavable there;
- no wizard steps, no type-the-phrase-again field, no review step;
- the clone still cannot be created without a recording and the
  explicit confirmation tick;
- the bottom nav stays at five tabs.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
HTML = (ROOT / "static" / "index.html").read_text()


def test_audio_recording_prefers_webm_over_mp4():
    audio_list = JS[JS.index('kind === "audio"'):JS.index('kind === "audio"') + 300]
    assert audio_list.index("audio/webm") < audio_list.index("audio/mp4")


def test_create_is_one_screen_no_wizard():
    for gone in ("create-step-1", "create-step-2", "create-step-3",
                 "create-step-4", "consent-typed", "review-list",
                 "create-next-1", "create-next-2", "create-next-3"):
        assert gone not in HTML, gone
        assert gone not in JS, gone
    for present in ('id="clone-name"', 'id="consent-phrase"',
                    'id="consent-rec-btn"', 'id="consent-confirm"',
                    'id="create-finish"'):
        assert present in HTML, present


def test_create_needs_recording_and_explicit_confirmation():
    # The finish button stays disabled until a sample exists AND
    # the "this recording is me" box is ticked.
    assert '["consent-confirm","consent-ack-circle","consent-ack-watermark"]' in JS
    assert "ready: !!(state.draft && state.sampleBlob && !ticks.length)" in JS
    missing = JS.split("function createMissing")[1].split("\n}")[0]
    assert "state.sampleBlob" in missing and ".checked" in missing
    click = JS.split('$("create-finish").addEventListener("click"')[1][:900]
    assert "createMissing()" in click and "return" in click
    assert "This recording is me, and this clone is mine." in HTML


def test_bottom_nav_is_five_tabs():
    nav = HTML[HTML.index('id="bottom-nav"'):HTML.index("</nav>")]
    assert nav.count("data-go=") == 5
    for view in ("home", "mirror", "talk", "live", "connections"):
        assert f'data-go="{view}"' in nav


def test_home_has_one_state_based_primary():
    home = HTML[HTML.index('id="view-home"'):HTML.index('id="view-create"')]
    assert 'id="home-primary"' in home
    assert "Create my Twin" in home
    assert "Improve my Twin" in home
    assert 'id="view-chat"' in HTML
    assert '"/ask"' in JS or "/ask\"" in JS
