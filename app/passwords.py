"""Common-password blocklist.

A password that already appears in breach corpora is a password
an attacker tries first, so sign-up, password reset and password
change all refuse a password on this list. The bundled list
(common_passwords.txt, about twelve and a half thousand entries)
is merged from two widely published common-password corpora:
SecLists' "10k most common" and the xato-net 10-million-passwords
top 10,000. Matching is exact after lower-casing — the point is
to stop the known-guessable choices, not to grade strength.
"""
from pathlib import Path

_LIST_PATH = Path(__file__).with_name("common_passwords.txt")


def _load() -> frozenset:
    try:
        lines = _LIST_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return frozenset()
    return frozenset(line.strip().lower() for line in lines if line.strip())


_COMMON = _load()

_COMMON_PASSWORD_MESSAGE = (
    "That password is on the list of passwords exposed in data breaches. "
    "Please choose a different one."
)


def is_common(password) -> bool:
    return isinstance(password, str) and password.lower() in _COMMON


def rejection_message() -> str:
    return _COMMON_PASSWORD_MESSAGE


# The bundled list holds about twelve and a half thousand entries.
# A list that loads with far fewer — the file missing, truncated
# or unreadable — must never silently let every password pass:
# is_common() against an empty set is just "no password is common",
# and nothing would notice. The server checks this at startup
# (see assert_blocklist_ready) and refuses to run without a real
# blocklist behind the password forms.
MIN_BLOCKLIST_ENTRIES = 10_000


def loaded_count() -> int:
    """How many entries the blocklist actually loaded with."""
    return len(_COMMON)


def assert_blocklist_ready() -> None:
    """Raise a loud error when the blocklist did not load in full.

    Called once at server startup. A deployment whose blocklist
    file went missing would otherwise accept the most-guessed
    passwords in the world while looking perfectly healthy."""
    count = loaded_count()
    if count < MIN_BLOCKLIST_ENTRIES:
        raise RuntimeError(
            f"Common-password blocklist loaded only {count} entries "
            f"(expected at least {MIN_BLOCKLIST_ENTRIES}); the list "
            f"file {_LIST_PATH} is missing or incomplete. Refusing "
            "to start without it: an empty blocklist would let "
            "every known-guessable password through."
        )
