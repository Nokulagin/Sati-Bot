"""Track-search pipeline: parsing what the user typed, and (in later pieces) finding and ranking tracks.

Everything here is blocking (network, yt-dlp, transliteration), so async code
calls it from worker threads with ``asyncio.to_thread``.

A query keeps its version words ("remix", "live", ...): they are a request for
that version, never noise. Only decoration like "official video" or "lyrics"
is removed before the text goes to the providers.
"""

import re
from dataclasses import dataclass

from metadata import NOISE_BRACKETS, VERSION_WORDS, _fold, _normalize, romanize


@dataclass(frozen=True)
class Query:
    raw: str  # as typed, stripped
    text: str  # sent to every provider: noise removed, whitespace collapsed; never empty
    tokens: tuple[str, ...]  # tokens(text)
    versions: frozenset[str]  # lowercased VERSION_WORDS matches in raw, e.g. frozenset({"live"})


def tokens(text: str) -> list[str]:
    """Folded words: [_fold(w) for w in _normalize(romanize(text)).split()], empties dropped."""
    return [t for t in (_fold(w) for w in _normalize(romanize(text)).split()) if t]


# Noise anywhere in the query, as whole words (\b is unreliable next to Cyrillic, digits and "/").
_NOISE_ANYWHERE = re.compile(
    r"(?<!\w)(?:lyrics|lyric|hd|hq|4k|8k|текст|клип)(?!\w)",
    re.I,
)
# Words that are noise only at the end of the query ("Video Games" must survive).
_TRAILING_ITEMS = ("official", "music video", "video", "audio", "mv", "m/v", "visualizer", "visualiser",
                   "remastered", "explicit")
_NOISE_TRAILING = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(w) for w in _TRAILING_ITEMS) + r")(?!\w)[\s\-–—|]*$",
    re.I,
)
_SEPARATORS = " -–—|"


def _bracket_replacement(match: re.Match) -> str:
    """A noise bracket becomes a space, or the version words inside it ("(Official Remix Video)" -> " remix")."""
    versions = [w.lower() for w in VERSION_WORDS.findall(match.group())]
    return " " + " ".join(versions) if versions else " "


def parse_query(raw: str) -> Query:
    raw = raw.strip()
    text = NOISE_BRACKETS.sub(_bracket_replacement, raw)
    text = _NOISE_ANYWHERE.sub(" ", text)
    while True:
        cleaned = " ".join(text.split()).strip(_SEPARATORS)
        cleaned = _NOISE_TRAILING.sub("", cleaned)
        if cleaned == text:
            break
        text = cleaned
    text = " ".join(text.split()).strip(_SEPARATORS) or raw
    versions = frozenset(w.lower() for w in VERSION_WORDS.findall(raw))
    return Query(raw=raw, text=text, tokens=tuple(tokens(text)), versions=versions)
