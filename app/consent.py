"""Was the consent phrase actually spoken in the voice sample?

This checks words, not identity: it cannot tell whose voice it is.
TWINVISIT_CONSENT_CHECK: record (default, store the result),
enforce (refuse when the words are not heard) or off.
"""
from __future__ import annotations

import concurrent.futures
import difflib
import os
import re

from . import asr

_UNITS = ("zero one two three four five six seven eight nine ten eleven twelve "
          "thirteen fourteen fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()


def mode() -> str:
    value = os.environ.get("TWINVISIT_CONSENT_CHECK", "").strip().lower() or "record"
    if value not in ("record", "enforce", "off"):
        # Startup calls this: a typo stops the deploy instead of
        # silently choosing a policy.
        raise RuntimeError("TWINVISIT_CONSENT_CHECK must be record, enforce or off")
    return value


def _tokens(text: str) -> list:
    """Lower-case words, with spoken numbers turned into digits."""
    words = re.findall(r"[a-z]+|\d+", (text or "").lower())
    out, i = [], 0
    while i < len(words):
        word = words[i]
        if word in _TENS:
            value = 20 + 10 * _TENS.index(word)
            if i + 1 < len(words) and words[i + 1] in _UNITS[1:10]:
                value += _UNITS.index(words[i + 1])
                i += 1
            out.append(str(value))
        else:
            out.append(str(_UNITS.index(word)) if word in _UNITS else word)
        i += 1
    return out


def _join_digits(heard: list, want: list) -> list:
    """"four two" is the same number as 42."""
    numbers = {t for t in want if t.isdigit()}
    out, i = [], 0
    while i < len(heard):
        pair = "".join(heard[i:i + 2])
        if len(heard[i:i + 2]) == 2 and pair in numbers and all(x.isdigit() for x in heard[i:i + 2]):
            out.append(pair)
            i += 2
        else:
            out.append(heard[i])
            i += 1
    return out


def match(phrase: str, transcript: str) -> tuple:
    """(matched, score). Needs every number and 3 of 4 words, in order."""
    want = _tokens(phrase)
    heard = _join_digits(_tokens(transcript), want)
    pos, hits, numbers_ok = 0, 0, True
    for token in want:
        found = None
        for j in range(pos, len(heard)):
            if heard[j] == token or (
                    not token.isdigit()
                    and difflib.SequenceMatcher(None, token, heard[j]).ratio() >= 0.75):
                found = j
                break
        if found is None:
            numbers_ok = numbers_ok and not token.isdigit()
        else:
            hits, pos = hits + 1, found + 1
    score = hits / len(want) if want else 0.0
    return (bool(want) and numbers_ok and score >= 0.8), round(score, 2)


def check(audio: bytes, phrase: str) -> tuple:
    """('matched' | 'mismatch' | 'unchecked', score or None)."""
    try:
        # Bounded: creation must not stall on the shared recognizer.
        # On timeout the result is unchecked (record mode proceeds;
        # explicit enforce mode refuses honestly with 503).
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            heard = pool.submit(asr.transcribe, audio, "en-US", True).result(timeout=25)
        text = heard.get("text", "") if isinstance(heard, dict) else str(heard)
    except Exception:  # recognizer missing or failed
        return "unchecked", None
    matched, score = match(phrase, text)
    return ("matched" if matched else "mismatch"), score
