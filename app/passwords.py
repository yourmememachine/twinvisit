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
