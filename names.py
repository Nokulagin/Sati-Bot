"""A track's name in its own language and script (群青, not Gunjou), for finding its audio on YouTube. Everything here is blocking; the bot calls it from worker threads."""

import logging
import unicodedata
from dataclasses import dataclass

from metadata import (
    ALT_SPLIT,
    BRACKETED,
    NOT_A_TITLE,
    VERSION_WORDS,
    TrackMeta,
    _title_score,
    artists_overlap,
    genius_search,
    http,
    match_score,
    same_version,
)

log = logging.getLogger("music-bot.names")

JP_STOREFRONT = {"country": "jp", "lang": "ja_jp"}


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


def itunes_original(key: str, meta: TrackMeta) -> OriginalName | None:
    """The name iTunes's Japanese storefront sells the track under, if it is not Latin; None otherwise."""
    if key.startswith("it:"):
        resp = http.get("https://itunes.apple.com/lookup", params={"id": key[3:], **JP_STOREFRONT})
        resp.raise_for_status()
        found = next((r for r in resp.json().get("results", []) if r.get("trackName")), None)
        if found:
            title, artist = found["trackName"], found.get("artistName") or ""
            if is_native(title) or is_native(artist):
                return OriginalName(artist, title, "iTunes JP")
            return None  # sold in Japan under Latin names: no original name, no search

    resp = http.get(
        "https://itunes.apple.com/search",
        params={"term": f"{meta.artist} {meta.title}", "entity": "song", "limit": 10, **JP_STOREFRONT},
    )
    resp.raise_for_status()
    for r in resp.json().get("results", []):
        title, artist = r.get("trackName") or "", r.get("artistName") or ""
        if not title or not (is_native(title) or is_native(artist)):
            continue
        millis = r.get("trackTimeMillis")
        candidate = TrackMeta(title=title, artist=artist)
        if match_score(candidate, meta.duration, meta.artist, meta.title, millis // 1000 if millis else None) > 0:
            return OriginalName(artist, title, "iTunes JP")
    return None


def genius_original(meta: TrackMeta) -> OriginalName | None:
    """The original-script name Genius has for the track; the first hit with the same artist and title decides."""
    for song in genius_search(f"{meta.artist} {meta.title}"):
        primary = song["primary_artist"]["name"]
        variants = {primary, BRACKETED.sub(" ", primary).strip(), *BRACKETED.findall(primary)}
        if not any(artists_overlap(meta.artist, v) for v in variants if v):
            continue
        if not (_title_score(meta.title, song["title"]) >= 0.9 and same_version(meta.title, song["title"])):
            continue
        t, a = native_part(song["title"]), native_part(primary)
        return OriginalName(a or meta.artist, t or meta.title, "Genius") if (t or a) else None
    return None
