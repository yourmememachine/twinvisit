"""Code-switching: split a line into per-language segments.

People mix languages inside one sentence — English with a Punjabi
phrase dropped in, Hindi with an English ending. Speaking the whole
line with one utterance language flattens that. This splitter walks
the text by script (the same Unicode ranges the browser-side
detector in static/app.js uses), groups consecutive characters of
one script, and labels each group with the BCP-47 code from
app/languages.py that the device speech engine should use for it.

Latin-script runs carry no script signal of their own, so they are
labelled by the same small common-word hints the frontend uses.
Punctuation, digits and spaces attach to the segment before them
(or to the next segment when the line starts with them), so the
segments always join back into the original line.

Everything here is in-house: no external service ever sees the
text. Device voices vary by language — a segment is spoken with
its language set on the utterance whether or not the device has a
matching voice, exactly like the rest of Talk Mode.
"""
import re

from . import languages

# Script ranges -> allowlist language code. Mirrors detectLanguage()
# in static/app.js range for range.
_SCRIPT_RANGES = [
    (0x0900, 0x097F, "hi-IN"),   # Devanagari
    (0x0980, 0x09FF, "bn-IN"),   # Bengali
    (0x0A00, 0x0A7F, "pa-IN"),   # Gurmukhi
    (0x0A80, 0x0AFF, "gu-IN"),   # Gujarati
    (0x0B80, 0x0BFF, "ta-IN"),   # Tamil
    (0x0C00, 0x0C7F, "te-IN"),   # Telugu
    (0x0C80, 0x0CFF, "kn-IN"),   # Kannada
    (0x0D00, 0x0D7F, "ml-IN"),   # Malayalam
    (0x3040, 0x30FF, "ja-JP"),   # Kana (before Han: Japanese mixes both)
    (0x4E00, 0x9FFF, "zh-CN"),   # Han
    (0xAC00, 0xD7AF, "ko-KR"),   # Hangul
    (0x0400, 0x04FF, "ru-RU"),   # Cyrillic
]

# Urdu-only letters inside the Arabic block (same rule as the
# frontend detector); otherwise an Arabic-script run is Arabic.
_URDU_MARKERS = frozenset("ٹڈڑںھے")
_ARABIC_LO, _ARABIC_HI = 0x0600, 0x06FF

# Common-word hints for Latin-script languages — the same small
# sets the frontend detector uses, so both sides agree. Frozen at
# import so _latin_language does not rebuild sets on every call.
_LATIN_WORD_HINTS = [
    ("es-ES", frozenset("hola gracias el los las por para una del al es está muy buenos buenas señor señora también porque fiesta".split())),
    ("fr-FR", frozenset("bonjour merci les des est je vous nous pour avec dans qui sur aux être mon mes très oui monsieur madame".split())),
    ("de-DE", frozenset("und die das der den ist ich nicht ein eine mit für auf sich auch von zu haben danke wie wenn aber schon noch".split())),
    ("it-IT", frozenset("il lo gli le di che un una per con sono del della questo questa anche come più grazie ciao buongiorno non ma".split())),
    ("pt-PT", frozenset("o a os as de que um uma para com por do da dos das em é obrigado obrigada olá você não mais muito bom boa".split())),
]

_WORD_RE = re.compile(r"[^\W\d_]+", flags=re.UNICODE)


def _script_language(char: str):
    """The allowlist code for one character's script, or None when
    the character is script-neutral (Latin, digit, space, mark)."""
    code_point = ord(char)
    if _ARABIC_LO <= code_point <= _ARABIC_HI:
        return "ur-PK" if char in _URDU_MARKERS else "ar-SA"
    for low, high, code in _SCRIPT_RANGES:
        if low <= code_point <= high:
            return code
    return None


def _latin_language(text: str) -> str:
    words = _WORD_RE.findall(text.lower())
    best, best_score = languages.DEFAULT_LANGUAGE, 0
    for code, hints in _LATIN_WORD_HINTS:
        score = sum(1 for w in words if w in hints)
        if score > best_score:
            best, best_score = code, score
    return best


def split_segments(text: str) -> list:
    """Split ``text`` into [{text, language}] segments.

    Segments join back into the original text exactly. A line in a
    single script/language comes back as one segment. An empty line
    returns no segments.
    """
    if not text:
        return []
    # First pass: runs of (script-language or None for neutral).
    runs = []  # [language-or-None, text]
    for char in text:
        lang = _script_language(char)
        if runs and runs[-1][0] == lang:
            runs[-1][1] += char
        else:
            runs.append([lang, char])
    # Neutral runs split two ways. A run with no letters at all
    # (spaces, punctuation, digits between words of one script)
    # belongs to the segment before it. A run WITH letters — Latin
    # words between two scripts, or a line that starts in Latin —
    # is its own segment, labelled by its words.
    merged = []
    for lang, chunk in runs:
        if lang is None and not _WORD_RE.search(chunk) and merged:
            merged[-1][1] += chunk
        else:
            merged.append([lang, chunk])
    segments = []
    for lang, chunk in merged:
        if lang is None:
            lang = _latin_language(chunk)
        if segments and segments[-1]["language"] == lang:
            segments[-1]["text"] += chunk
        else:
            segments.append({"text": chunk, "language": lang})
    return segments
