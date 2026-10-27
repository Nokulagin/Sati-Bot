"""Track search in music catalogs (iTunes and Deezer): clean titles, album info and exact lengths.

The bot searches here first. The audio for a picked track is found afterwards on the
download sources (YouTube, then SoundCloud) and tagged with the catalog's data.

Everything here is blocking; the bot calls it from worker threads.
"""

import logging
from collections.abc import Callable
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from metadata import TrackMeta, _artist_names, _fold, http
from sources import SOURCE_NAMES, Track

log = logging.getLogger("music-bot.catalog")

CATALOGS = {"it": "iTunes", "dz": "Deezer"}
SOURCE_NAMES.update(CATALOGS)

# Tags of recently listed catalog tracks, so a pick doesn't need another lookup.
_metas: OrderedDict[str, TrackMeta] = OrderedDict()


def is_catalog_key(key: str) -> bool:
    return key.partition(":")[0] in CATALOGS


def _remember(key: str, meta: TrackMeta) -> None:
    _metas[key] = meta
    _metas.move_to_end(key)
    while len(_metas) > 5000:
        _metas.popitem(last=False)


def _itunes_meta(r: dict) -> TrackMeta:
    return TrackMeta(
        title=r.get("trackName", ""),
        artist=r.get("artistName", ""),
        album=r.get("collectionName"),
        album_artist=r.get("collectionArtistName") or r.get("artistName"),
        year=(r.get("releaseDate") or "")[:4] or None,
        genre=r.get("primaryGenreName"),
        track_number=r.get("trackNumber"),
        disc_number=r.get("discNumber"),
        cover_url=(r.get("artworkUrl100") or "").replace("100x100bb", "1000x1000bb") or None,
        provider="iTunes",
        duration=r["trackTimeMillis"] // 1000 if r.get("trackTimeMillis") else None,
    )


def _itunes(query: str, count: int) -> list[Track]:
    resp = http.get("https://itunes.apple.com/search", params={"term": query, "entity": "song", "limit": count})
    resp.raise_for_status()
    tracks = []
    for r in resp.json().get("results", []):
        if not r.get("trackId"):
            continue
        meta = _itunes_meta(r)
        key = f"it:{r['trackId']}"
        _remember(key, meta)
        tracks.append(
            Track(
                source="it",
                id=str(r["trackId"]),
                title=meta.title,
                artist=meta.artist,
                duration=meta.duration,
                url=r.get("trackViewUrl") or "https://music.apple.com",
                thumbnail=(r.get("artworkUrl100") or "").replace("100x100bb", "300x300bb") or None,
            )
        )
    return tracks


def _deezer(query: str, count: int) -> list[Track]:
    resp = http.get("https://api.deezer.com/search", params={"q": query, "limit": count})
    resp.raise_for_status()
    tracks = []
    for r in resp.json().get("data", []):
        if not r.get("id"):
            continue
        album = r.get("album") or {}
        meta = TrackMeta(
            title=r.get("title", ""),
            artist=(r.get("artist") or {}).get("name", ""),
            album=album.get("title"),
            cover_url=album.get("cover_xl"),
            provider="Deezer",
            duration=r.get("duration"),
        )
        # Genre, year and track number need two more requests; they're fetched only when picked.
        _remember(f"dz:{r['id']}", meta)
        tracks.append(
            Track(
                source="dz",
                id=str(r["id"]),
                title=meta.title,
                artist=meta.artist,
                duration=meta.duration,
                url=r.get("link") or "https://www.deezer.com",
                thumbnail=album.get("cover_medium"),
            )
        )
    return tracks


PROVIDERS: dict[str, Callable[[str, int], list[Track]]] = {"iTunes": _itunes, "Deezer": _deezer}


def _same_song(a: Track, b: Track) -> bool:
    main_a = next(iter(sorted(_artist_names(a.artist))), "")
    return (
        _fold(a.title) == _fold(b.title)
        and any(_fold(main_a) == _fold(n) for n in _artist_names(b.artist))
        and (not a.duration or not b.duration or abs(a.duration - b.duration) <= 3)
    )


def merge_catalog(per_catalog: list[list[Track]]) -> list[Track]:
    """Interleave catalog results by rank, dropping a track that repeats an earlier one."""
    merged: list[Track] = []
    for i in range(max((len(r) for r in per_catalog), default=0)):
        for results in per_catalog:
            if i < len(results) and not any(_same_song(results[i], m) for m in merged):
                merged.append(results[i])
    return merged


def search_catalog(query: str, count: int) -> list[Track]:
    """iTunes and Deezer results, interleaved by rank, without the same song twice."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {name: pool.submit(fn, query, count) for name, fn in PROVIDERS.items()}
    per_catalog = []
    for name, future in futures.items():
        try:
            per_catalog.append(future.result())
        except Exception as exc:
            log.warning("%s search failed for %r: %r", name, query, exc)

    return merge_catalog(per_catalog)


def _deezer_details(track_id: str, meta: TrackMeta) -> TrackMeta:
    track = http.get(f"https://api.deezer.com/track/{track_id}").json()
    if track.get("error"):
        raise LookupError(track["error"])
    album = track.get("album") or {}
    meta = replace(
        meta,
        title=meta.title or track.get("title", ""),
        artist=meta.artist or (track.get("artist") or {}).get("name", ""),
        album=meta.album or album.get("title"),
        cover_url=meta.cover_url or album.get("cover_xl"),
        duration=meta.duration or track.get("duration"),
        track_number=track.get("track_position"),
        disc_number=track.get("disk_number"),
        year=(track.get("release_date") or "")[:4] or None,
    )
    if album.get("id"):
        info = http.get(f"https://api.deezer.com/album/{album['id']}").json()
        genres = (info.get("genres") or {}).get("data") or []
        meta.genre = genres[0]["name"] if genres else None
        meta.album_artist = (info.get("artist") or {}).get("name") or meta.artist
    return meta


def catalog_meta(key: str) -> TrackMeta | None:
    """Full tags for a catalog track key (a copy, safe to modify)."""
    catalog, _, track_id = key.partition(":")
    meta = _metas.get(key)
    try:
        if catalog == "it" and meta is None:
            results = http.get("https://itunes.apple.com/lookup", params={"id": track_id}).json().get("results", [])
            meta = _itunes_meta(results[0]) if results else None
        elif catalog == "dz" and (meta is None or meta.track_number is None):
            meta = _deezer_details(track_id, meta or TrackMeta(title="", artist="", provider="Deezer"))
    except Exception as exc:
        log.warning("Catalog lookup for %s failed: %r", key, exc)
        if meta is None:
            return None
    if meta is None or not meta.title:
        return None
    _remember(key, meta)
    return replace(meta)
