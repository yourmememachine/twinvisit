"""Session-restore tests for TwinVisit.

The bug (found on the owner's real iPhone pass): while recording
with the camera open, iOS Safari reloaded the page under memory
pressure and the owner was thrown back to sign-in mid-recording —
the session token lived only in page memory, so a reload destroyed
it client-side even though the server session was still valid.

The fix pinned here:

- the token is written to sessionStorage (never localStorage) on
  sign-in and on sign-up verification, under one allowlisted key;
- on page load a stored token is restored by asking the server
  (/api/auth/me); a token the server rejects is cleared and the
  sign-in screen shows;
- signing out, deleting the account, and completing a password
  reset all clear the stored token on that device;
- sessionStorage is used for the token key and nothing else, and
  the token is never in localStorage — whose single entry in the
  whole app is the connection-mode picture preference (Round 2),
  under its own key, holding nothing but full/light/voice;
- the docs state the new trade-off plainly and no longer claim the
  token lives only in page memory.

Run with the rest of the suite: .venv/bin/python -m pytest -q
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "static" / "app.js").read_text()
HTML = (ROOT / "static" / "index.html").read_text()
CSS = (ROOT / "static" / "style.css").read_text()


def _flat(rel):
    return re.sub(r"\s+", " ", (ROOT / rel).read_text().replace("*", ""))


def _region(start_marker, end_marker):
    start = JS.index(start_marker)
    end = JS.index(end_marker, start)
    return JS[start:end]


# ----- the token is persisted on sign-in and sign-up verify -----

def test_token_saved_on_login_and_register_verify():
    # Every path that receives a fresh token from the server hands
    # it to the one save helper — sign-in, sign-up verification,
    # and the sign-in step-up completion (which also ends in a
    # fresh session token). There is no fourth assignment path.
    assert JS.count("saveToken(out.token)") == 3
    assert "sessionStorage.setItem(TOKEN_KEY, token)" in JS
    assert 'const TOKEN_KEY = "twinvisit_token";' in JS


def test_save_helper_keeps_page_memory_in_step():
    # state.token stays the live copy the API helper reads; storage
    # is only the reload-proof copy.
    start = JS.index("function saveToken")
    body = JS[start:JS.index("}", start)]
    assert "state.token = token;" in body
    assert "sessionStorage.setItem(TOKEN_KEY, token)" in body


# ----- restore on load -----

def test_boot_restores_stored_token_via_me():
    boot = JS[JS.index("async function boot()"):]
    assert "storedToken()" in boot
    assert "sessionStorage.getItem(TOKEN_KEY)" in JS
    assert 'api("/api/auth/me")' in boot
    assert "state.user = out.user" in boot
    assert "onSignedIn()" in boot


def test_boot_clears_a_token_the_server_rejects():
    boot = JS[JS.index("async function boot()"):]
    # The failure path drops the stored token and shows sign-in;
    # with no stored token the sign-in screen shows straight away.
    assert "clearToken();" in boot
    assert 'show("auth")' in boot
    assert 'if (!saved) { show("auth"); return; }' in boot


# ----- every exit path clears the stored token -----

def test_logout_clears_stored_token():
    region = _region('$("logout-btn")', '$("delete-account-btn")')
    assert "clearToken();" in region
    assert "sessionStorage.removeItem(TOKEN_KEY)" in JS


def test_account_deletion_clears_stored_token():
    region = _region('$("delete-account-btn")', "function onSignedIn")
    assert "clearToken();" in region


def test_password_reset_completion_clears_stored_token():
    region = _region('$("reset-verify")', '$("reset-back")')
    assert "clearToken();" in region


# ----- storage discipline: sessionStorage for the token only -----

def test_localstorage_holds_only_the_conn_mode_preference():
    # HTML and CSS never touch local storage at all.
    for name, text in (("index.html", HTML), ("style.css", CSS)):
        assert "localStorage" not in text, name
    # In the client, every localStorage call is one of the two
    # connection-mode preference calls, under its one key — and
    # the token key never appears in any of them.
    assert 'const CONN_MODE_KEY = "twinvisit_conn_mode";' in JS
    calls = re.findall(r"localStorage\.\w+\([^)]*\)", JS)
    assert calls, "the connection-mode preference must use localStorage"
    for call in calls:
        assert re.fullmatch(
            r"localStorage\.(?:getItem\((?:CONN_MODE_KEY|GUIDE_LANG_KEY|\"twinvisit-talk-\" \+ clone\.id)"
            r"|setItem\((?:CONN_MODE_KEY|GUIDE_LANG_KEY|\"twinvisit-talk-\" \+ clone\.id), [^)]*)\)", call), call
        assert "TOKEN_KEY" not in call and "token" not in call.lower()


def test_sessionstorage_is_used_only_for_the_token_key():
    calls = re.findall(r"sessionStorage\.\w+\([^)]*\)", JS)
    assert calls, "the token helpers must use sessionStorage"
    for call in calls:
        assert re.fullmatch(
            r"sessionStorage\.(?:setItem\(TOKEN_KEY, token"
            r"|getItem\(TOKEN_KEY"
            r"|removeItem\(TOKEN_KEY)\)", call), call
    # Exactly the three helper operations, nothing else.
    assert sorted(c.split("(")[0] for c in calls) == [
        "sessionStorage.getItem",
        "sessionStorage.removeItem",
        "sessionStorage.setItem",
    ]


# ----- docs state the new trade-off, and not the old one -----

def test_docs_state_the_session_storage_tradeoff():
    for rel in ("README.md", "DEPLOY.md", "PRIVACY.md",
                "static/index.html"):
        text = _flat(rel)
        assert "session storage" in text, rel
        assert "local storage" in text, rel
        assert "tab closes" in text or "close the tab" in text, rel


def test_docs_no_longer_claim_page_memory_only():
    for rel in ("README.md", "DEPLOY.md", "PRIVACY.md",
                "static/index.html"):
        text = _flat(rel)
        assert "only in page memory" not in text, rel
        assert "never in web storage" not in text, rel
        assert "not written to browser storage" not in text, rel
        assert "a page reload means signing in again" not in text, rel
