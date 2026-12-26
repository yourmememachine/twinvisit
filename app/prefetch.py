"""Mirror of emotionFor/splitClauses in static/app.js, so the server's
prefetched audio has the same cache key the page will ask for."""
import re

EMO_WORDS = (
    ('angry',
     'angry furious rage unfair injustice cheating scam hate terrible outrage disgusting'),
    ('sad',
     'sad crying cry tears missing lonely grief died death funeral hurt pain sick ill hospital scared afraid worried anxiety'),
    ('concerned',
     'sorry problem trouble difficult hard struggle help worried concern unfortunately'),
    ('playful',
     'haha lol funny joke laugh silly hilarious tease'),
    ('happy',
     'happy great wonderful amazing love lovely beautiful congratulations yay excited joy glad fantastic awesome'),
    ('warm',
     'thank thanks welcome home family mother father grandmother grandfather love care miss'),
    ('surprised',
     'wow really surprising surprise shocked unbelievable incredible'),
    ('thoughtful',
     'why how think meaning life future remember wonder question explain understand'),
)


def emotion_for(text: str) -> str:
    t = " " + re.sub(r"[^a-z ]+", " ", (text or "").lower()) + " "
    for emotion, words in EMO_WORDS:
        if any(f" {w} " in t for w in words.split()):
            return emotion
    return "neutral"


_SENTENCE = re.compile(r"""[^.!?…]+[.!?…]+["')\]]*\s*|[^.!?…]+$""")


def first_clause(answer: str) -> str:
    parts = _SENTENCE.findall(str(answer or "")) or [str(answer or "")]
    first = next((p.strip() for p in parts if p.strip()), "")
    if len(first) > 45:
        m = re.match(r"^(.{15,}?[,;:])\s+(.+)$", first)
        if m:
            first = m.group(1)
    return first[:500]
