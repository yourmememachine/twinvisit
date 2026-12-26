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


EMO_STRONG = {
    "angry": "angry furious rage outrage disgusting scam cheating",
    "sad": "sad crying tears grief funeral lonely died death",
    "concerned": "unfortunately worried anxiety scared afraid",
    "playful": "haha hilarious joke laugh funny",
    "happy": "happy wonderful fantastic congratulations yay joyful excited",
    "warm": "welcome home",
    "surprised": "wow shocked unbelievable surprising surprise",
    "thoughtful": "",
}


def emotion_for(text: str) -> str:
    """Strong emotion only (v102 mirror of emotionFor): one strong
    word or two distinct weaker hits, else neutral."""
    t = " " + re.sub(r"[^a-z ]+", " ", (text or "").lower()) + " "
    for emotion, words in EMO_WORDS:
        hits = [w for w in words.split() if f" {w} " in t]
        if not hits:
            continue
        strong = EMO_STRONG.get(emotion, "").split()
        if any(w in strong for w in hits) or len(hits) >= 2:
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
