"""Random consent phrases.

Each clone gets its own phrase. The owner reads that exact phrase on
camera to confirm the clone is of themselves, and only then can the
clone be activated.
"""
import secrets

_ADJECTIVES = ["amber", "blue", "bright", "calm", "coral", "gentle", "golden", "quiet", "silver", "velvet"]
_NOUNS = ["harbor", "lantern", "meadow", "mirror", "orchard", "river", "summit", "valley", "willow", "window"]
_VERBS = ["dances", "glows", "listens", "ripples", "shines", "sings", "travels", "waits", "wanders", "watches"]


def new_phrase() -> str:
    return " ".join(
        [
            secrets.choice(_ADJECTIVES),
            secrets.choice(_NOUNS),
            str(secrets.randbelow(90) + 10),
            secrets.choice(_VERBS),
            secrets.choice(_ADJECTIVES),
        ]
    )


def normalize(phrase: str) -> str:
    return " ".join(phrase.strip().lower().split())
