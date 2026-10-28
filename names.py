"""A track's name in its own language and script (群青, not Gunjou), for finding its audio on YouTube. Everything here is blocking; the bot calls it from worker threads."""

import concurrent.futures
import logging
import threading
import time
import unicodedata
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx

from metadata import (
    ALT_SPLIT,
    BRACKETED,
    NOT_A_TITLE,
    VERSION_WORDS,
    TrackMeta,
    _normalize,
    _title_score,
    artists_overlap,
    genius_search,
    http,
    match_score,
    same_version,
)

log = logging.getLogger("music-bot.names")

JP_STOREFRONT = {"country": "jp", "lang": "ja_jp"}

NAME_DEADLINE = 4.0  # seconds both lookups together may take; read at call time
NAME_REQUEST_TIMEOUT = 2.0  # seconds per HTTP request of a name lookup; read at call time
NAME_BACKOFF = 60.0  # seconds a source is skipped after it failed or was late; read at call time
_NAMES_MAX = 5000


@dataclass(frozen=True)
class OriginalName:
    artist: str
    title: str
    source: str  # "iTunes JP" or "Genius"


def is_native(text: str) -> bool:
    """True if the text has any letter outside the Latin script (Japanese, Cyrillic, Hangul...).

    The text is NFKC-normalized first: fullwidth Latin ("Ｌｅｍｏｎ") is Latin, half-width katakana is native.
    """
    text = unicodedata.normalize("NFKC", text)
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
        resp = http.get("https://itunes.apple.com/lookup", params={"id": key[3:], **JP_STOREFRONT}, timeout=NAME_REQUEST_TIMEOUT)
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
        timeout=NAME_REQUEST_TIMEOUT,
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
    for song in genius_search(f"{meta.artist} {meta.title}", timeout=NAME_REQUEST_TIMEOUT):
        primary = song["primary_artist"]["name"]
        variants = {primary, BRACKETED.sub(" ", primary).strip(), *BRACKETED.findall(primary)}
        if not any(artists_overlap(meta.artist, v) for v in variants if v):
            continue
        if not (_title_score(meta.title, song["title"]) >= 0.9 and same_version(meta.title, song["title"])):
            continue
        t, a = native_part(song["title"]), native_part(primary)
        return OriginalName(a or meta.artist, t or meta.title, "Genius") if (t or a) else None
    return None


# Never used as a context manager: that would wait for late futures.
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="names")

_names: OrderedDict[str, OriginalName | None] = OrderedDict()  # key -> answer; None means "no original name"
_skip_until: dict[str, float] = {}  # source -> time.monotonic() until which it is skipped
_lock = threading.Lock()  # guards _names and _skip_until; never held across a lookup


def _failure_detail(exc: Exception) -> str:
    """The exception's type (and HTTP status), never its text: the message or URL may carry a token."""
    detail = type(exc).__name__
    if isinstance(exc, httpx.HTTPStatusError):
        detail += f" {exc.response.status_code}"
    return detail


def original_name(key: str, meta: TrackMeta) -> OriginalName | None:
    """The track's name in its own script, if it differs from the catalog's; None otherwise. Never raises.

    iTunes and Genius are asked at once under NAME_DEADLINE. iTunes's answer wins (same track by id), then Genius's;
    an answer equal to the catalog name (compared with _normalize, not _fold: "Хочешь" and "Hochesh" are different
    YouTube searches) is skipped. If iTunes's answer equals the catalog name but Genius's differs, Genius's is used.
    The result, None included, is cached unless a lookup failed or was late. Skipped when the title is already native.
    A source that failed or was late is not asked for NAME_BACKOFF seconds; a skipped source counts as failed.
    """
    if is_native(meta.title):
        return None
    with _lock:
        if key in _names:
            _names.move_to_end(key)
            return _names[key]

    failed = False
    futures: dict[str, concurrent.futures.Future] = {}
    with _lock:
        now = time.monotonic()
        skipped = {n for n in ("iTunes", "Genius") if _skip_until.get(n, 0) > now}
    if "iTunes" in skipped:
        failed = True
    else:
        futures["iTunes"] = _pool.submit(itunes_original, key, meta)
    if "Genius" in skipped:
        failed = True
    else:
        futures["Genius"] = _pool.submit(genius_original, meta)
    if not futures:
        return None

    _, not_done = concurrent.futures.wait(futures.values(), timeout=NAME_DEADLINE)

    answers: list[OriginalName | None] = []
    for name, future in futures.items():
        if future in not_done:
            log.info("original-name lookup late for %s: %s", key, name)
            future.cancel()  # best effort: a running call cannot be cancelled
            failed = True
            with _lock:
                _skip_until[name] = time.monotonic() + NAME_BACKOFF
            continue
        try:
            answers.append(future.result())
        except Exception as exc:
            failed = True
            with _lock:
                _skip_until[name] = time.monotonic() + NAME_BACKOFF
            log.warning("%s original-name lookup failed for %s: %s", name, key, _failure_detail(exc))

    catalog_name = _normalize(f"{meta.artist} {meta.title}")
    found = next((a for a in answers if a and _normalize(f"{a.artist} {a.title}") != catalog_name), None)

    if not failed:
        with _lock:
            _names[key] = found
            _names.move_to_end(key)
            while len(_names) > _NAMES_MAX:
                _names.popitem(last=False)
    if found:
        log.info("Original name for %s: %s - %s (from %s)", key, found.artist, found.title, found.source)
    return found
