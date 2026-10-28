"""A track's name in its own language and script (群青, not Gunjou), for finding its audio on YouTube. Everything here is blocking; the bot calls it from worker threads."""

import logging
import unicodedata
from dataclasses import dataclass

from metadata import ALT_SPLIT, BRACKETED, NOT_A_TITLE, VERSION_WORDS

log = logging.getLogger("music-bot.names")


@dataclass(frozen=True)
class OriginalName:
    artist: str
    title: str
    source: str  # "iTunes JP" or "Genius"


def is_native(text: str) -> bool:
    """True if the text has any letter outside the Latin script (Japanese, Cyrillic, Hangul...)."""
    return any(ch.isalpha() and not unicodedata.name(ch, "").startswith("LATIN") for ch in text)


def native_part(text: str) -> str | None:
    """The non-Latin name in a title ("群青 (Gunjou)" → "群青"), keeping version labels; None if there is none.

    Mirrors metadata.english_title: version brackets are set aside, outside-bracket pieces win ties.
    """
    versions = [f"({b})" for b in BRACKETED.findall(text) if VERSION_WORDS.search(b) or NOT_A_TITLE.match(b)]
    core = BRACKETED.sub(lambda m: " " if VERSION_WORDS.search(m[1]) or NOT_A_TITLE.match(m[1]) else m[0], text)

    pieces = [*ALT_SPLIT.split(BRACKETED.sub(" ", core)), *BRACKETED.findall(core)]
    candidates = [
        p
        for p in (piece.strip(" \"'«»“”") for piece in pieces)
        if p and is_native(p) and not NOT_A_TITLE.match(p)
    ]
    if not candidates:
        return None
    best = max(candidates, key=len)  # max keeps the first of equal lengths: outside-bracket pieces win ties
    return " ".join([best, *versions])
