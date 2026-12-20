"""Design-system + installable-app pins.

The front end was rebuilt to a design spec (deep teal, gold used
sparingly, serif emotional headlines) and made installable like a
real app. These tests pin the pieces that must not drift:

- clone creation needs THREE separate acknowledgements plus the
  recording (representation, approved-people-only, permanent
  watermark) — consent behaviour is unchanged, only clearer;
- the manifest is valid, standalone, teal, with 192/512/maskable
  icons that exist on disk;
- the service worker caches only the static shell and never
  touches /api/ or account data;
- fonts are self-hosted: no external request at runtime.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
HTML = (ROOT / "static" / "index.html").read_text()
CSS = (ROOT / "static" / "style.css").read_text()
SW = (ROOT / "static" / "sw.js").read_text()


def test_create_needs_three_acknowledgements_and_recording():
    for present in ('id="consent-confirm"', 'id="consent-ack-circle"',
                    'id="consent-ack-watermark"'):
        assert present in HTML, present
    # Each acknowledgement is its own tick, checked in the gate.
    for needle in ('$("consent-confirm").checked',
                   '$("consent-ack-circle").checked',
                   '$("consent-ack-watermark").checked',
                   "state.sampleBlob"):
        assert needle in JS, needle
    # The words say what each tick means, plainly.
    assert "Only people I approve can ever access my clone." in HTML
    assert "permanent, visible watermark" in HTML


def test_manifest_is_installable_and_icons_exist():
    manifest = json.loads((ROOT / "static" / "manifest.webmanifest").read_text())
    assert manifest["name"] == "TwinVisit"
    assert manifest["display"] == "standalone"
    assert manifest["theme_color"] == "#102F30"
    assert manifest["background_color"] == "#102F30"
    sizes = {(i["sizes"], i["purpose"]) for i in manifest["icons"]}
    assert ("192x192", "any") in sizes
    assert ("512x512", "any") in sizes
    assert ("512x512", "maskable") in sizes
    for icon in manifest["icons"]:
        assert (ROOT / "static" / icon["src"].lstrip("/")).is_file(), icon
    assert (ROOT / "static" / "icons" / "apple-touch-icon.png").is_file()
    assert 'rel="manifest"' in HTML
    assert 'name="theme-color" content="#102F30"' in HTML
    assert "apple-mobile-web-app-capable" in HTML


def test_service_worker_caches_shell_only_never_api():
    assert 'url.pathname.startsWith("/api/")' in SW
    assert 'event.request.method !== "GET"' in SW
    # The shell list is static files only — no API path is cached.
    shell = SW[SW.index("SHELL_FILES"):SW.index("];", SW.index("SHELL_FILES"))]
    assert "/api/" not in shell
    assert "/index.html" in shell and "/style.css" in shell and "/app.js" in shell
    assert 'navigator.serviceWorker.register("/sw.js")' in JS


def test_fonts_self_hosted_no_external_requests():
    for name in ("dm-sans-latin.woff2", "dm-serif-latin.woff2"):
        assert (ROOT / "static" / "fonts" / name).is_file(), name
        assert f"/fonts/{name}" in CSS
    for text, label in ((HTML, "index.html"), (CSS, "style.css")):
        assert "fonts.googleapis.com" not in text, label
        assert "fonts.gstatic.com" not in text, label
        assert "https://" not in text, label


def test_design_tokens_present():
    for token in ("#102F30", "#194344", "#245657", "#D9B875", "#F4EFE5",
                  "DM Sans", "DM Serif Display", "prefers-reduced-motion",
                  "safe-area-inset-bottom"):
        assert token in CSS, token
