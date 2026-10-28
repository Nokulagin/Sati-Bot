"""Track-search pipeline: parsing what the user typed, finding tracks at every provider concurrently, and ranking them.

Everything here is blocking (network, yt-dlp, transliteration), so async code
calls it from worker threads with ``asyncio.to_thread``.

A query keeps its version words ("remix", "live", ...): they are a request for
that version, never noise. Only decoration like "official video" or "lyrics"
is removed before the text goes to the providers.
"""

import concurrent.futures
import logging
import re
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import catalog
import sources
from metadata import NOISE_WORDS, NOISE_BRACKETS, VERSION_WORDS, TrackMeta, _fold, _normalize, artists_overlap, guess_artist_title, match_score, romanize
from sources import Track

log = logging.getLogger("music-bot.search")

SEARCH_DEADLINE = 8.0  # seconds to wait for the providers before returning what has answered
MAX_QUERY_CHARS = 200  # longest query parsed: long unclosed brackets make the noise regexes slow, and Telegram's inline switch limit is 256 characters (NoAudioMatch.query)
FALLBACK_DEADLINE = 5.0  # seconds to wait for the SoundCloud fallback
YT_MAX_RESULTS = 15  # YouTube and SoundCloud results asked for, at most


class SearchFailed(RuntimeError):
    """Every provider raised or timed out. An empty result is not a failure."""


@dataclass(frozen=True)
class Query:
    raw: str  # as typed, stripped, cut to MAX_QUERY_CHARS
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
# An unclosed noise bracket at the end of the query: "Song (Official Video" (metadata.NOISE_BRACKETS needs a closing bracket).
_OPEN_NOISE_BRACKET = re.compile(rf"\s*[(\[【「][^)\]】」]*\b(?:{NOISE_WORDS})\b[^)\]】」]*$", re.I)


def _bracket_replacement(match: re.Match) -> str:
    """A noise bracket becomes a space, or the version words inside it ("(Official Remix Video)" -> " remix")."""
    versions = [w.lower() for w in VERSION_WORDS.findall(match.group())]
    return " " + " ".join(versions) if versions else " "


def parse_query(raw: str) -> Query:
    raw = raw.strip()[:MAX_QUERY_CHARS].strip()
    text = NOISE_BRACKETS.sub(_bracket_replacement, raw)
    text = _OPEN_NOISE_BRACKET.sub(_bracket_replacement, text)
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


# The query that produced each catalog key search_tracks returned, so a later pick can fall back to it.
# Bounded like `_links`.
_origins: OrderedDict[str, Query] = OrderedDict()


_lock = threading.Lock()  # guards `_links` and `_origins`


def _remember_origins(keys: list[str], q: Query) -> None:
    with _lock:
        for key in keys:
            _origins[key] = q
            _origins.move_to_end(key)
        while len(_origins) > 5000:
            _origins.popitem(last=False)


def origin_query(key: str) -> Query | None:
    """The query whose search_tracks result contained catalog key ``key``; None if unknown."""
    with _lock:
        return _origins.get(key)


def _remember_links(key: str, uploads: list[Track]) -> None:
    copy = list(uploads)
    with _lock:
        _links[key] = copy
        _links.move_to_end(key)
        while len(_links) > 5000:
            _links.popitem(last=False)


def linked_uploads(key: str) -> list[Track]:
    """Uploads rank() linked to catalog key ``key``; [] if unknown."""
    with _lock:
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


# Never used as a context manager: that would wait for late futures.
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="search")


def search_tracks(query: str, count: int) -> list[Track]:
    """Find, merge and rank tracks for ``query`` from the catalogs, YouTube and (as a fallback) SoundCloud.

    Providers run concurrently under a SEARCH_DEADLINE; a provider that raises or is late is skipped.
    Raises SearchFailed only when every provider that was called failed.
    """
    q = parse_query(query)
    providers = dict(catalog.PROVIDERS)
    yt_count = min(count, YT_MAX_RESULTS)

    futures = {name: _pool.submit(fn, q.text, count) for name, fn in providers.items()}
    yt = sources.SOURCES["yt"]
    futures["yt"] = _pool.submit(yt.search, q.text, yt_count)

    _, not_done = concurrent.futures.wait(futures.values(), timeout=SEARCH_DEADLINE)
    late = [name for name, f in futures.items() if f in not_done]
    if late:
        log.info("search for %r: late providers: %s", q.text, ", ".join(late))
    for f in not_done:
        f.cancel()  # best effort: a running call cannot be cancelled

    answers: dict[str, list[Track]] = {}
    failed: set[str] = set(late)
    for name, future in futures.items():
        if future in not_done:
            continue
        try:
            answers[name] = future.result()
        except Exception as exc:
            failed.add(name)
            log.warning("%s search failed for %r: %r", name, q.text, exc)

    called = len(futures)
    if not answers.get("yt"):  # raised, late or empty
        called += 1
        sc_future = _pool.submit(sources.SOURCES["sc"].search, q.text, yt_count)
        try:
            answers["sc"] = sc_future.result(timeout=FALLBACK_DEADLINE)
        except concurrent.futures.TimeoutError:
            failed.add("sc")
            sc_future.cancel()  # best effort: a running call cannot be cancelled
            log.info("search for %r: late providers: sc", q.text)
        except Exception as exc:
            failed.add("sc")
            log.warning("%s search failed for %r: %r", "sc", q.text, exc)

    if len(failed) >= called:
        raise SearchFailed(f"all providers failed for {q.text!r}")

    merged = catalog.merge_catalog([answers[name] for name in providers if name in answers])
    uploads = answers.get("yt") or answers.get("sc") or []
    sources.remember(uploads)
    ranked = rank(q, merged, uploads)
    tracks = [c.track for c in ranked]
    _remember_origins([t.key for t in tracks if catalog.is_catalog_key(t.key)], q)
    return tracks


def fallback_uploads(query: Query, uploads: list[Track], exclude: set[str]) -> list[Track]:
    """Direct uploads best first: keys in ``exclude`` dropped, duplicate keys kept once, ties in input order."""
    seen: set[str] = set(exclude)
    kept: list[Track] = []
    for u in uploads:
        if u.key in seen:
            continue
        seen.add(u.key)
        kept.append(u)
    return sorted(kept, key=lambda u: -score_candidate(query, *describe_track(u), u.title))


def direct_uploads(query: Query, count: int, exclude: frozenset[str] | set[str] = frozenset()) -> list[Track]:
    """Search YouTube and SoundCloud concurrently with the user's query and return the uploads best first.

    Used when a picked catalog track has no matching upload (D2). A source that raises or is later than
    SEARCH_DEADLINE is logged and skipped; the other source's results are kept. Never raises for provider
    errors; returns [] when both fail or find nothing. Keys in ``exclude`` are left out.
    """
    futures = {name: _pool.submit(sources.SOURCES[name].search, query.text, count) for name in ("yt", "sc")}
    concurrent.futures.wait(futures.values(), timeout=SEARCH_DEADLINE)

    results: dict[str, list[Track]] = {"yt": [], "sc": []}
    for name, future in futures.items():
        if not future.done():
            log.info("direct search for %r: late providers: %s", query.text, name)
            future.cancel()  # best effort: a running call cannot be cancelled
            continue
        try:
            results[name] = future.result()
        except Exception as exc:
            log.warning("%s direct search failed for %r: %r", name, query.text, exc)

    found = results["yt"] + results["sc"]
    sources.remember(found)
    return fallback_uploads(query, found, set(exclude))


AMBIGUITY_MARGIN = 0.1


def song_score(query: Query, track: Track) -> float:
    """The score rank() sorted ``track`` by: its own, raised to its best linked upload's."""
    score = score_candidate(query, *describe_track(track), track.title)
    for upload in linked_uploads(track.key):
        score = max(score, score_candidate(query, *describe_track(upload), upload.title))
    return score


def same_song(a: Track, b: Track) -> bool:
    """True if ``a`` and ``b`` are the same key or match_score links them (same song, close in length)."""
    if a.key == b.key:
        return True
    a_artist, a_title = describe_track(a)
    b_artist, b_title = describe_track(b)
    return match_score(TrackMeta(title=b_title, artist=b_artist), a.duration, a_artist, a_title, b.duration) > 0


def pick_confident(query: Query, tracks: list[Track], limit: int = 5) -> Track | None:
    """The result the user clearly meant, or None if it's worth asking.

    ``query`` is a parsed Query. Sure means: every token of the query is in the result's artist + title,
    it's the version asked for (not a live/remix/… version unless the query says so), and no result by
    another artist fits too ("bohemian rhapsody" fits Queen and Panic! At The Disco, so that one asks).

    Closeness (AC4): it also asks when a different song among the first ``limit`` results scores within
    AMBIGUITY_MARGIN of the best one ("Let It Be" vs "Let It Be Me"). Other uploads of the same song
    don't count, and a wrong version of the same song scores about half, so it doesn't block the pick.
    """
    fitting = [t for t in tracks[:limit] if fits(query, *describe_track(t), t.title)]
    if not fitting:
        return None
    best = fitting[0]
    best_artist = describe_track(best)[0]
    if any(not artists_overlap(best_artist, describe_track(t)[0]) for t in fitting[1:]):
        return None
    threshold = song_score(query, best) - AMBIGUITY_MARGIN - 1e-9
    if any(not same_song(best, t) and song_score(query, t) >= threshold for t in tracks[:limit]):
        return None
    return best
