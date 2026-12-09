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
    ("ja-JP", "Japanese"),
    ("ko-KR", "Korean"),
]

ALLOWED_LANGUAGES = frozenset(code for code, _name in LANGUAGES)

# Lines saved before languages existed, and lines submitted without
# one, are English — the app's original behaviour.
DEFAULT_LANGUAGE = "en-US"


def is_allowed(code) -> bool:
    return isinstance(code, str) and code in ALLOWED_LANGUAGES
