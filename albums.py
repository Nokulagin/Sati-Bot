"""Album catalog (iTunes) and finding downloadable uploads of a known song.

Albums are searched in the iTunes catalog, which has clean titles, track lists
with disc/track numbers, and covers. The audio for each track is then found on
the sources (YouTube first, SoundCloud as fallback) with the same matching rules
used for tags. Re-uploads are fine, as long as title, artist and length match.

Everything here is blocking; the bot calls it from worker threads.
"""

import logging
from dataclasses import dataclass

from metadata import TrackMeta, artists_overlap, guess_artist_title, http, match_score, same_version
from sources import SOURCES, Source, Track, remember

log = logging.getLogger("music-bot.albums")


@dataclass
class Album:
    id: str  # iTunes collectionId
    title: str
    artist: str
    year: str | None
    track_count: int
    cover_url: str | None


def _cover(url: str | None) -> str | None:
    return url.replace("100x100bb", "1000x1000bb") if url else None


def search_albums(query: str, count: int) -> list[Album]:
    resp = http.get("https://itunes.apple.com/search", params={"term": query, "entity": "album", "limit": count})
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


def album_tracks(album_id: str) -> tuple[Album, list[TrackMeta]]:
    """The album and its tracks, sorted by disc and track number."""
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
