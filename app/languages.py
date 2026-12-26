"""Talk Mode languages.

One allowlist, shared by the whole app: the server validates every
talk line's language against this list, and the frontend's language
picker is built from the same codes (a test keeps the two in step).

Codes are BCP-47 language tags — the same tags the browser's speech
synthesis expects in an utterance's ``lang`` and on its voices, so a
stored code can be handed straight to the device speech engine.
"""

# (code, display name) in picker order.
LANGUAGES = [
    ("en-US", "English"),
    ("hi-IN", "Hindi"),
    ("te-IN", "Telugu"),
    ("ta-IN", "Tamil"),
    ("pa-IN", "Punjabi"),
    ("ur-PK", "Urdu"),
    ("mr-IN", "Marathi"),
    ("gu-IN", "Gujarati"),
    ("kn-IN", "Kannada"),
    ("ml-IN", "Malayalam"),
    ("bn-IN", "Bengali"),
    ("es-ES", "Spanish"),
    ("fr-FR", "French"),
    ("de-DE", "German"),
    ("it-IT", "Italian"),
    ("pt-PT", "Portuguese"),
    ("nl-NL", "Dutch"),
    ("pl-PL", "Polish"),
    ("tr-TR", "Turkish"),
    ("id-ID", "Indonesian"),
    ("ar-SA", "Arabic"),
    ("ru-RU", "Russian"),
    ("zh-CN", "Mandarin Chinese"),
    ("zh-TW", "Traditional Chinese"),
    ("ja-JP", "Japanese"),
    ("ko-KR", "Korean"),
]

ALLOWED_LANGUAGES = frozenset(code for code, _name in LANGUAGES)

# Lines saved before languages existed, and lines submitted without
# one, are English — the app's original behaviour.
DEFAULT_LANGUAGE = "en-US"


def is_allowed(code) -> bool:
    return isinstance(code, str) and code in ALLOWED_LANGUAGES

import re as _re

_SCRIPTS = [
    ("hi-IN", "\u0900-\u097F"), ("te-IN", "\u0C00-\u0C7F"),
    ("ta-IN", "\u0B80-\u0BFF"), ("pa-IN", "\u0A00-\u0A7F"),
    ("gu-IN", "\u0A80-\u0AFF"), ("kn-IN", "\u0C80-\u0CFF"),
    ("ml-IN", "\u0D00-\u0D7F"), ("bn-IN", "\u0980-\u09FF"),
    ("ur-PK", "\u0600-\u06FF"), ("ru-RU", "\u0400-\u04FF"),
    ("zh-CN", "\u4E00-\u9FFF"), ("ja-JP", "\u3040-\u30FF"),
    ("ko-KR", "\uAC00-\uD7AF"), ("th-TH", "\u0E00-\u0E7F"),
    ("he-IL", "\u0590-\u05FF"), ("el-GR", "\u0370-\u03FF"),
]
_LATIN_HINTS = {
    "es-ES": "hola gracias qué cómo estás quiero dónde cuándo por favor buenos días".split(),
    "fr-FR": "bonjour merci comment allez vous je tu où quand s'il vous plaît".split(),
    "de-DE": "hallo danke wie geht es ich und wo wann bitte guten".split(),
    "it-IT": "ciao grazie stai io dove quando per favore buongiorno".split(),
    "pt-PT": "olá obrigado como você onde quando por favor bom dia".split(),
    "nl-NL": "hallo dank je hoe gaat het ik waar wanneer alsjeblieft".split(),
    "tr-TR": "merhaba teşekkür nasılsın nerede ne zaman lütfen".split(),
    "id-ID": "halo terima kasih apa kabar saya di mana kapan tolong".split(),
    "hi-IN": "namaste namaskar kaise kaisa kaisi hai hain aap tum mera meri mujhe kya kahan kab kyun kaun dhanyavaad shukriya hindi mein baat karo aaj kal abhi nahi haan accha theek batao bolo suno naam ghar khana paani dost bhai behen maa papa".split(),
    "te-IN": "namaskaram namaste ela elaga etla unnaru unnavu unnava vunnav vunnava vunnaru meeru nuvvu nenu naaku naa nee enti evaru ekkada eppudu enduku dhanyavaadaalu dhanyavaadalu telugu matladu matladandi cheppu cheppandi bagunnanu bagunnava bagunnara ivvala repu ippudu kaadu avunu peru illu intiki amma nanna akka chelli tammudu snehitudu annam neellu".split(),
}

def detect(text):
    """Best-effort BCP-47 tag for any language, not only the picker
    allowlist: script first, then Latin word hints."""
    if not text:
        return DEFAULT_LANGUAGE
    best, best_n = None, 0
    for code, rng in _SCRIPTS:
        n = len(_re.findall(f"[{rng}]", text))
        if n > best_n:
            best, best_n = code, n
    if best and best_n >= 2:
        if best == "ur-PK" and not _re.search("[\u0679\u0688\u0691\u06BA\u06BE\u06C1\u06D2]", text):
            return "ar-SA"  # no Urdu-only letter
        return best
    words = set(_re.findall(r"[^\W\d_]+", text.lower(), flags=_re.UNICODE))
    best, best_n = None, 0
    for code, hints in _LATIN_HINTS.items():
        n = sum(1 for h in hints if h in words)
        if n > best_n:
            best, best_n = code, n
    return best if best_n >= 1 else DEFAULT_LANGUAGE


_LANG_REQUEST = {
    "te-IN": ("telugu", "తెలుగు"), "hi-IN": ("hindi", "हिंदी", "हिन्दी"),
    "es-ES": ("spanish", "español", "espanol"), "fr-FR": ("french", "français", "francais"),
    "zh-CN": ("chinese", "mandarin", "中文"), "ta-IN": ("tamil", "தமிழ்"),
    "bn-IN": ("bengali", "বাংলা"), "ar-SA": ("arabic", "العربية"),
    "de-DE": ("german", "deutsch"), "pt-PT": ("portuguese", "português"),
    "en-US": ("english",),
}
_REQUEST_VERBS = ("speak", "talk", "answer", "reply", "chat", "matladu",
                  "matladandi", "baat karo", "bolo", "habla", "parle")

def requested_language(text):
    """Explicit 'speak in Telugu' / 'telugu lo matladu' wins over
    the English words the request itself is written in."""
    q = (text or "").lower()
    if not any(v in q for v in _REQUEST_VERBS):
        return None
    for code, names in _LANG_REQUEST.items():
        if any(n in q for n in names):
            return code
    return None

def resolve(text, spoken_language=None, clone_language=None,
            picker_language=None):
    """Reply language for one talk turn (v86 picker-wins).

    Priority: explicit request in the text ("answer in Hindi")
    > native-script detection > selected picker language >
    spoken/mic language > Latin word-hint detection. So typed
    English with Telugu selected answers in Telugu, while
    "answer in Hindi" still overrides the Telugu picker.
    Picker English is the default, so it does not block a
    detected non-English language. Clone home language applies
    only when no picker was sent at all."""
    asked = requested_language(text)
    if asked:
        return asked
    # Voice turn: picker and mic language agree (both sent by the
    # page) — that beats transcript script, because ASR can render
    # Telugu speech in Devanagari and must not flip the reply to
    # Hindi (v90). Typed native script has no such agreement.
    if is_allowed(picker_language) and picker_language == spoken_language \
            and picker_language != DEFAULT_LANGUAGE:
        return picker_language
    detected = detect(text)
    if detected != DEFAULT_LANGUAGE and _re.search(
            r"[^\u0000-\u024F]", text or ""):
        return detected
    for cand in (picker_language, spoken_language):
        if is_allowed(cand) and cand != DEFAULT_LANGUAGE:
            return cand
    if detected != DEFAULT_LANGUAGE:
        return detected
    if picker_language is None and is_allowed(clone_language) \
            and clone_language != DEFAULT_LANGUAGE:
        return clone_language
    return detected


_ENGLISH = frozenset("the and is are you i it of to that this what with for have "
                     "your my me we not can how be am was do in on".split())


def looks_english(text) -> bool:
    words = _re.findall(r"[^\W\d_]+", (text or "").lower())
    return bool(words) and sum(w in _ENGLISH for w in words) / len(words) >= 0.2
