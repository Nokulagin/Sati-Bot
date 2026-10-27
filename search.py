"""Track-search pipeline: parsing what the user typed, and ranking the tracks found (finding them comes in a later piece).

Everything here is blocking (network, yt-dlp, transliteration), so async code
calls it from worker threads with ``asyncio.to_thread``.

A query keeps its version words ("remix", "live", ...): they are a request for
that version, never noise. Only decoration like "official video" or "lyrics"
is removed before the text goes to the providers.
"""

import re
from collections import OrderedDict
from dataclasses import dataclass

import catalog
from metadata import NOISE_BRACKETS, VERSION_WORDS, TrackMeta, _fold, _normalize, guess_artist_title, match_score, romanize
from sources import Track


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


def describe_track(track: Track) -> tuple[str, str]:
    """(artist, title): catalog tracks carry clean fields, uploads are guessed from the video title."""
    if catalog.is_catalog_key(track.key):
        return track.artist, track.title
    return guess_artist_title({"title": track.title, "channel": track.artist})


def _coverage(query: Query, artist: str, title: str) -> float:
    """Share of query tokens found among the candidate's artist and title words."""
    if not query.tokens:
        return 0.0
    have = tokens(f"{artist} {title}")
    joined = "".join(have)
    hits = sum(1 for w in query.tokens if w in have or (len(w) >= 4 and w in joined))
    return hits / len(query.tokens)


def _title_cover(query: Query, title: str) -> float:
    """Share of the title's words (brackets dropped) that the query contains."""
    words = [w for w in (_fold(w) for w in _normalize(romanize(title), drop_brackets=True).split()) if w]
    if not words:
        return 0.0
    joined = "".join(query.tokens)
    return sum(1 for w in words if w in query.tokens or w in joined) / len(words)


def _versions(raw_title: str) -> set[str]:
    return {v.lower() for v in VERSION_WORDS.findall(raw_title)}


def score_candidate(query: Query, artist: str, title: str, raw_title: str) -> float:
    """Relevance in [0, 1]: token coverage and title coverage, minus a penalty for the wrong version."""
    if not query.tokens:
        return 0.0
    score = 0.6 * _coverage(query, artist, title) + 0.4 * _title_cover(query, title)
    cand_versions = _versions(raw_title)
    if cand_versions - query.versions:  # a version the user didn't ask for
        score *= 0.5
    if query.versions - cand_versions:  # the user asked for a version this isn't
        score *= 0.7
    return min(1.0, max(0.0, score))


def fits(query: Query, artist: str, title: str, raw_title: str) -> bool:
    """True when the candidate covers the whole query and the whole title, in the requested version."""
    return (
        _coverage(query, artist, title) == 1
        and _title_cover(query, title) == 1
        and _versions(raw_title) == set(query.versions)
    )


@dataclass
class Candidate:
    track: Track
    artist: str  # describe_track
    title: str  # describe_track
    score: float  # own score, raised to the best linked upload's score
    uploads: list[Track]  # catalog candidates only: linked uploads, best match_score first; [] otherwise


# Uploads rank() linked to each catalog key. A key seen again gets this call's links
# (overwrite, not merge). Bounded like sources._known.
_links: OrderedDict[str, list[Track]] = OrderedDict()


def _remember_links(key: str, uploads: list[Track]) -> None:
    _links[key] = list(uploads)
    _links.move_to_end(key)
    while len(_links) > 5000:
        _links.popitem(last=False)


def linked_uploads(key: str) -> list[Track]:
    """Uploads rank() linked to catalog key ``key``; [] if unknown."""
    return list(_links.get(key, []))


def rank(query: Query, catalog_tracks: list[Track], uploads: list[Track]) -> list[Candidate]:
    """Score every track, fold uploads of a catalog song into it, and order best first. Drops nothing."""
    cands: list[Candidate] = []
    for track in catalog_tracks:
        artist, title = describe_track(track)
        cands.append(Candidate(track, artist, title, score_candidate(query, artist, title, track.title), []))

    # (match_score, upload) per catalog candidate, by candidate index.
    linked: dict[int, list[tuple[float, Track]]] = {i: [] for i in range(len(cands))}
    unlinked: list[Track] = []
    for upload in uploads:
        up_artist, up_title = describe_track(upload)
        best_i, best = -1, 0.0
        for i, c in enumerate(cands):
            m = match_score(
                TrackMeta(title=c.title, artist=c.artist), upload.duration, up_artist, up_title, c.track.duration
            )
            if m > best:  # strict: the earlier catalog position wins a tie
                best_i, best = i, m
        if best_i < 0:
            unlinked.append(upload)
        else:
            linked[best_i].append((best, upload))

    for i, c in enumerate(cands):
        pairs = sorted(linked[i], key=lambda p: -p[0])  # stable
        c.uploads = [u for _, u in pairs]
        for u in c.uploads:
            up_artist, up_title = describe_track(u)
            c.score = max(c.score, score_candidate(query, up_artist, up_title, u.title))
        _remember_links(c.track.key, c.uploads)

    for upload in unlinked:
        artist, title = describe_track(upload)
        cands.append(Candidate(upload, artist, title, score_candidate(query, artist, title, upload.title), []))

    return sorted(cands, key=lambda c: (-c.score, 0 if catalog.is_catalog_key(c.track.key) else 1))
