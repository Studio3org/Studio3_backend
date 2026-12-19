"""The objectionable-text filter (App Store guideline 1.2: apps with user content "must include a
method for filtering objectionable material from being posted to the app").

Every endpoint that saves text other people will read calls `ensure_clean` before saving:
captions, piece and event text, comments, chat, profile fields, series names, and the messages
hosts and sellers send. A hit is refused with a 400 and one plain message; nothing is saved, and
the client keeps what was typed so it can be changed.

What it refuses, kept deliberately narrow because Studio 3 is an art app:
- slurs (racial, ethnic, homophobic, transphobic, ableist), as whole words;
- threats of violence or sexual violence aimed at someone ("I'll kill you", "kys");
- a few hate slogans.
It does NOT refuse words like "nude", "naked", "body", "blood", "kill" or "rape" on their own:
art titles use them ("The Rape of Europa", "Still Life with a Dead Hare").

Tricks it sees through: any case, accents (ñ → n), common look-alike digits and symbols
(1 → i, 0 → o, @ → a, $ → s), letters stretched out ("niggggger"), letters spaced or dotted
out ("n i g g e r", "f.a.g"), zero-width characters, and plural or -ed endings.

Speed: the word list compiles into one regular expression when the module loads; a check is a
couple of linear passes over the text with no database or network call.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping

from src.shared.utils.app_error import AppError

MESSAGE = "This contains words that aren't allowed on Studio 3. Please change it and try again."
CODE = "objectionable_text"

# Slurs, matched as whole words (with an optional plural or -ed/-ing ending). Spelled out on
# purpose: this list exists to keep them off the platform.
_SLURS = (
    # racial and ethnic
    "nigger", "nigga", "niggah", "nigg", "negroid", "coon", "jigaboo", "porchmonkey",
    "junglebunny", "chink", "gook", "zipperhead", "spic", "spick", "wetback", "beaner",
    "kike", "raghead", "towelhead", "sandnigger", "paki", "golliwog", "darkie",
    # homophobic and transphobic
    "faggot", "fagot", "fag", "tranny", "shemale",
    # ableist
    "retard", "retarded",
)

# Hate slogans, as phrases.
_SLOGANS = (
    r"heil\s+hitler",
    r"sieg\s+heil",
    r"gas\s+the\s+jews",
    r"white\s+power",
)

# Threats aimed at someone. "kill" alone is allowed; "I'll kill you" is not.
_SUBJECT = r"(?:i|we)\s*(?:'?ll|\s+will|\s*'?m\s+(?:going\s+to|gonna)|\s+am\s+(?:going\s+to|gonna)|\s+gonna|\s+going\s+to)"
_VIOLENCE = r"(?:kill|murder|rape|shoot|stab|strangle|behead|hang|hurt)"
_TARGET = r"(?:you|u|ya|yall|y'all|your\s+(?:family|kids|wife|husband|mom|mother|children)|ur\s+(?:family|kids|mom))"
_THREATS = (
    rf"{_SUBJECT}\s+{_VIOLENCE}\s+{_TARGET}",
    rf"(?:gonna|going\s+to|will)\s+{_VIOLENCE}\s+{_TARGET}",
    r"kill\s*(?:your|ur|yo)\s*self",
    r"kys",
    r"(?:hope|wish)\s+(?:you|u)\s+(?:die|get\s+raped|get\s+killed|kill\s+(?:yourself|urself))",
    r"(?:you|u)\s+(?:should|deserve\s+to)\s+(?:die|be\s+raped|get\s+raped|be\s+killed|kill\s+(?:yourself|urself))",
    r"go\s+(?:die|hang\s+(?:yourself|urself))",
    r"rape\s+(?:you|u|ya|her|him)",
)

_LEET = str.maketrans({
    "0": "o", "1": "i", "!": "i", "|": "i", "3": "e", "4": "a", "@": "a",
    "5": "s", "$": "s", "7": "t", "+": "t", "8": "b",
    # Cyrillic and Greek letters that look Latin ("nіgger" with a Cyrillic і).
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i",
    "ј": "j", "к": "k", "м": "m", "н": "h", "т": "t", "ѕ": "s", "ԁ": "d", "ɡ": "g",
    "α": "a", "ο": "o", "ι": "i", "κ": "k", "ν": "v", "τ": "t",
})
_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
_STRETCHED = re.compile(r"([a-z])\1{2,}")
_DOUBLED = re.compile(r"([a-z])\1+")
# Three or more single letters separated by spaces, dots, dashes, underscores or stars:
# "n i g g e r", "f.a.g", "k-y-s".
_SPACED_OUT = re.compile(r"(?<![a-z])(?:[a-z][\s.\-_*]+){2,}[a-z](?![a-z])")
_SEPARATORS = re.compile(r"[\s.\-_*]+")

_WORDS = re.compile(
    r"(?<![a-z])(?:" + "|".join(sorted(map(re.escape, _SLURS), key=len, reverse=True)) + r")"
    r"(?:s|es|z|ed|ing)?(?![a-z])"
)
_PHRASES = re.compile(r"(?<![a-z0-9])(?:" + "|".join(_SLOGANS + _THREATS) + r")(?![a-z0-9])")

# For usernames, which have no spaces ("xniggerx"): slurs long and unusual enough that finding
# them inside another word is never an accident.
# ("retard" and "kike" are left out: "fireretardant" and similar are real names.)
_EMBEDDED = re.compile("|".join(("nigger", "nigga", "faggot", "wetback", "tranny", "shemale")))


def _normalize(text: str) -> str:
    """Lower case, accents off, look-alikes mapped, zero-width characters gone, stretched letters
    cut back to two, and apostrophe variants made plain."""
    text = _ZERO_WIDTH.sub("", text)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("\u2019", "'").replace("\u2018", "'")
    text = text.translate(_LEET)
    return _STRETCHED.sub(r"\1\1", text)


def _squash_spaced_out(text: str) -> str:
    return _SPACED_OUT.sub(lambda m: _SEPARATORS.sub("", m.group(0)), text)


def is_objectionable(text: str | None) -> bool:
    """Whether one piece of text contains a slur, a threat or a hate slogan."""
    if not text or not isinstance(text, str):
        return False
    norm = _normalize(text)
    for candidate in (norm, _squash_spaced_out(norm)):
        if _WORDS.search(candidate) or _PHRASES.search(candidate):
            return True
        # Stretched letters are cut to two ("niggggger" → "nigger"), which can leave a doubled
        # letter the word has once ("fagg", "kkike"); the all-single form catches those.
        single = _DOUBLED.sub(r"\1", candidate)
        if single != candidate and (_WORDS.search(single) or _PHRASES.search(single)):
            return True
    return False



def is_objectionable_username(normalized: str) -> bool:
    """Usernames: the words between dots and underscores, plus slurs hidden inside the name."""
    if not normalized:
        return False
    norm = _normalize(normalized)
    if _EMBEDDED.search(norm):
        return True
    return is_objectionable(norm.replace(".", " ").replace("_", " "))


def _texts(value) -> Iterable[str]:
    """Every string inside a value: a string, a list or tuple, or a mapping's values."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _texts(item)


def find_objectionable(value) -> bool:
    return any(is_objectionable(text) for text in _texts(value))


def ensure_clean(value, field: str | None = None) -> None:
    """Refuse (400) when the value, or any string inside it, is objectionable.

    The response is `{"success": false, "message": MESSAGE, "data": {"code":
    "objectionable_text", "field": field}}`; the app shows the message where the text was typed."""
    if find_objectionable(value):
        raise AppError(MESSAGE, 400, data={"code": CODE, "field": field})


def ensure_clean_fields(body: Mapping, fields: Iterable[str]) -> None:
    """`ensure_clean` for each of `fields` present in a request body, naming the first bad one."""
    if not isinstance(body, Mapping):
        return
    for field in fields:
        if field in body:
            ensure_clean(body.get(field), field)
