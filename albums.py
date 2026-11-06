"""Album catalogs (iTunes and Deezer) and finding downloadable uploads of a known song.

Albums are searched in the iTunes catalog and in Deezer, which is also searched by artist and
album (its plain search buries new releases). The merged list is ranked by match to the query.
Track lists come from the album's own catalog: clean titles, disc/track numbers and covers.
The audio for each track is then found on the sources (YouTube first, SoundCloud as fallback)
with the same matching rules used for tags. Re-uploads are fine, as long as title, artist and
length match.

Everything here is blocking; the bot calls it from worker threads.
"""

import concurrent.futures
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx

import search
from metadata import TrackMeta, _fold, artists_overlap, guess_artist_title, http, match_score, same_version
from sources import SOURCES, Source, Track, remember

log = logging.getLogger("music-bot.albums")


@dataclass
class Album:
    id: str  # iTunes collectionId, bare ("1440857781"), or "dz:<Deezer album id>"
    title: str
    artist: str
    year: str | None
    track_count: int
    cover_url: str | None
    provider: str = "iTunes"  # "iTunes" | "Deezer"


ALBUM_DEADLINE = 8.0  # seconds; = search.SEARCH_DEADLINE
# Never used as a context manager: that would wait for late futures.
_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="albums")


def _cover(url: str | None) -> str | None:
    return url.replace("100x100bb", "1000x1000bb") if url else None


def _itunes_albums(text: str, count: int) -> list[Album]:
    resp = http.get("https://itunes.apple.com/search", params={"term": text, "entity": "album", "limit": count})
    resp.raise_for_status()
    albums = []
    for r in resp.json().get("results", []):
        # iTunes lists singles as tiny "albums" ("Song - Single"); they aren't useful here.
        name = r.get("collectionName", "")
        if not r.get("collectionId") or (r.get("trackCount") or 0) < 2 or name.endswith(" - Single"):
            continue
        albums.append(
            Album(
                id=str(r["collectionId"]),
                title=r.get("collectionName", ""),
                artist=r.get("artistName", ""),
                year=(r.get("releaseDate") or "")[:4] or None,
                track_count=r.get("trackCount") or 0,
                cover_url=_cover(r.get("artworkUrl100")),
            )
        )
    return albums


def _deezer_albums(q: str, count: int) -> list[Album]:
    resp = http.get("https://api.deezer.com/search/album", params={"q": q, "limit": count})
    resp.raise_for_status()
    body = resp.json()
    if "error" in body:  # Deezer answers quota errors with status 200
        raise LookupError(str(body["error"]))
    return [
        Album(
            id=f"dz:{r['id']}",
            title=r.get("title", ""),
            artist=(r.get("artist") or {}).get("name", ""),
            year=None,
            track_count=r.get("nb_tracks") or 0,
            cover_url=r.get("cover_xl"),
            provider="Deezer",
        )
        for r in body.get("data", [])
        if r.get("id") and r.get("record_type") != "single" and (r.get("nb_tracks") or 0) >= 2
    ]


_SPLIT_SEPARATORS = (" - ", " – ", " — ", " | ")


def album_splits(text: str) -> list[tuple[str, str]]:
    """(artist, album) guesses for Deezer's field search."""
    text = text.replace('"', "")
    for sep in _SPLIT_SEPARATORS:
        if sep in text:
            left, right = (part.strip() for part in text.split(sep, 1))
            return [pair for pair in [(left, right), (right, left)] if pair[0] and pair[1]]
    words = text.split()
    return [(" ".join(words[:k]), " ".join(words[k:])) for k in range(1, min(3, len(words) - 1) + 1)]


def deezer_field_query(artist: str, album: str) -> str:
    return f'artist:"{artist}" album:"{album}"'


def plain_title(title: str) -> str:
    """The title without a trailing " - EP" / " - Single" (iTunes suffixes)."""
    title = title.strip()
    for suffix in (" - EP", " - Single"):
        if title.endswith(suffix):
            return title[: -len(suffix)].strip()
    return title


def same_album(a: Album, b: Album) -> bool:
    return a.id == b.id or (
        _fold(plain_title(a.title)) == _fold(plain_title(b.title)) and artists_overlap(a.artist, b.artist)
    )


def album_score(q: search.Query, album: Album) -> float:
    return search.score_candidate(q, album.artist, plain_title(album.title), album.title)


def merge_albums(q: search.Query, per_call: list[list[Album]], count: int) -> list[Album]:
    """Concatenate in call order, drop repeats of an earlier album, rank by match to the query. Drops nothing else."""
    merged: list[Album] = []
    for album in (a for albums in per_call for a in albums):
        if not any(same_album(album, kept) for kept in merged):
            merged.append(album)
    merged.sort(key=lambda a: -album_score(q, a))  # stable: ties keep call order
    return merged[:count]


def search_albums(query: str, count: int) -> list[Album]:
    """Albums from iTunes and Deezer (plain and by artist/album), merged and ranked by match to ``query``.

    All calls run concurrently under ALBUM_DEADLINE; a call that raises or is late is skipped.
    Raises search.SearchFailed only when every call failed.
    """
    q = search.parse_query(query)
    futures = {
        "iTunes": _pool.submit(_itunes_albums, q.text, count),
        "Deezer": _pool.submit(_deezer_albums, q.text, count),
    }
    split_names = []
    for artist, album in album_splits(q.text):
        name = f"Deezer {artist} / {album}"
        split_names.append(name)
        futures[name] = _pool.submit(_deezer_albums, deezer_field_query(artist, album), count)

    _, not_done = concurrent.futures.wait(futures.values(), timeout=ALBUM_DEADLINE)
    late = [name for name, f in futures.items() if f in not_done]
    if late:
        log.info("album search for %r: late providers: %s", q.text, ", ".join(late))
    for f in not_done:
        f.cancel()  # best effort: a running call cannot be cancelled

    answers: dict[str, list[Album]] = {}
    for name, future in futures.items():
        if future in not_done:
            continue
        try:
            answers[name] = future.result()
        except Exception as exc:
            log.warning("%s album search failed for %r: %r", name, q.text, exc)

    if not answers:
        raise search.SearchFailed(f"all album providers failed for {q.text!r}")

    # Merge order: iTunes, the split searches, then the plain Deezer search.
    order = ["iTunes", *split_names, "Deezer"]
    return merge_albums(q, [answers[name] for name in order if name in answers], count)


def album_tracks(album_id: str) -> tuple[Album, list[TrackMeta]]:
    """The album and its tracks, sorted by disc and track number."""
    if album_id.startswith("dz:"):
        return _deezer_album_tracks(album_id.removeprefix("dz:"))
    resp = http.get("https://itunes.apple.com/lookup", params={"id": album_id, "entity": "song"})
    resp.raise_for_status()
    results = resp.json().get("results", [])
    info = next((r for r in results if r.get("wrapperType") == "collection"), None)
    if info is None:
        raise LookupError(f"album {album_id} not found")

    album = Album(
        id=album_id,
        title=info.get("collectionName", ""),
        artist=info.get("artistName", ""),
        year=(info.get("releaseDate") or "")[:4] or None,
        track_count=info.get("trackCount") or 0,
        cover_url=_cover(info.get("artworkUrl100")),
    )
    tracks = [
        TrackMeta(
            title=r.get("trackName", ""),
            artist=r.get("artistName", ""),
            album=album.title,
            album_artist=album.artist,
            year=album.year,
            genre=r.get("primaryGenreName") or info.get("primaryGenreName"),
            track_number=r.get("trackNumber"),
            disc_number=r.get("discNumber"),
            cover_url=album.cover_url,
            provider="iTunes",
            duration=r["trackTimeMillis"] // 1000 if r.get("trackTimeMillis") else None,
        )
        for r in results
        if r.get("wrapperType") == "track" and r.get("kind") == "song"
    ]
    tracks.sort(key=lambda t: (t.disc_number or 1, t.track_number or 0))
    return album, tracks


def _deezer_get(url: str, deezer_id: str, params: dict | None = None) -> dict:
    try:
        resp = http.get(url, params=params)
        resp.raise_for_status()
        body = resp.json()
    except httpx.HTTPError as exc:
        raise LookupError(f"album dz:{deezer_id} not found") from exc
    if "error" in body:  # Deezer answers errors with status 200
        raise LookupError(f"album dz:{deezer_id} not found")
    return body


def _deezer_album_tracks(deezer_id: str) -> tuple[Album, list[TrackMeta]]:
    """Deezer album and its tracks. /album embeds at most 25 tracks without positions, so use /tracks."""
    info = _deezer_get(f"https://api.deezer.com/album/{deezer_id}", deezer_id)
    body = _deezer_get(f"https://api.deezer.com/album/{deezer_id}/tracks", deezer_id, {"limit": 100})
    data = body.get("data", [])
    album = Album(
        id=f"dz:{deezer_id}",
        title=info["title"],
        artist=info["artist"]["name"],
        year=info.get("release_date", "")[:4] or None,
        track_count=info.get("nb_tracks") or len(data),
        cover_url=info.get("cover_xl"),
        provider="Deezer",
    )
    genre = next((g["name"] for g in (info.get("genres") or {}).get("data", []) if g.get("name")), None)
    tracks = [
        TrackMeta(
            title=t.get("title", ""),
            artist=(t.get("artist") or {}).get("name") or album.artist,
            album=album.title,
            album_artist=album.artist,
            year=album.year,
            genre=genre,
            track_number=t.get("track_position"),
            disc_number=t.get("disk_number"),
            cover_url=album.cover_url,
            provider="Deezer",
            duration=t.get("duration"),
        )
        for t in data
    ]
    tracks.sort(key=lambda t: (t.disc_number or 1, t.track_number or 0))
    return album, tracks


def album_cache_prefix(album_id: str) -> str:
    """File-id cache key prefix of an album; iTunes keeps its original ``itunes:`` form."""
    if album_id.startswith("dz:"):
        return f"deezer:{album_id.removeprefix('dz:')}"
    return f"itunes:{album_id}"


def find_uploads(
    artist: str,
    title: str,
    duration: int | None,
    exclude: set[str] = frozenset(),
    sources: list[Source] | None = None,
    per_source: int = 6,
    loose: bool = False,
) -> list[Track]:
    """Uploads of this song across sources (priority order, best match first within each).

    With ``loose`` (album tracks, whose exact length is known), uploads whose title doesn't match
    are still accepted after the title matches when they're by the same artist and within 3 s of
    the length: the album may list an English title while the upload uses the Japanese one.
    """
    found: list[Track] = []
    for source in sources or list(SOURCES.values()):
        try:
            results = source.search(f"{artist} {title}", per_source)
        except Exception:
            log.exception("%s search failed for %r - %r", source.name, artist, title)
            continue
        remember(results)
        scored = []
        for track in results:
            if track.key in exclude:
                continue
            cand_artist, cand_title = guess_artist_title({"title": track.title, "channel": track.artist})
            score = match_score(TrackMeta(title=cand_title, artist=cand_artist), duration, artist, title, track.duration)
            if score > 0:
                scored.append((score, track))
            elif (
                loose
                and duration
                and track.duration
                and abs(duration - track.duration) <= 3
                and same_version(title, track.title)
                and (artists_overlap(artist, cand_artist) or artists_overlap(artist, track.artist))
            ):
                scored.append((0.1, track))  # below every title match
        found.extend(track for _, track in sorted(scored, key=lambda s: -s[0]))
    return found
