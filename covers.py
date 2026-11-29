"""Album cover candidates from the music services, for the admin tag editor.

Sources: iTunes, Deezer, MusicBrainz (Cover Art Archive) and, with ``LASTFM_API_KEY``, Last.fm.
Everything here is blocking; the bot calls ``find_covers`` from a worker thread.
"""

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx

import metadata
from metadata import LASTFM_PLACEHOLDER, LastFm, MusicBrainz

log = logging.getLogger("music-bot.covers")

_IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF8")


@dataclass
class Cover:
    source: str
    data: bytes


def _itunes(artist: str, album: str) -> list[str]:
    resp = metadata.http.get(
        "https://itunes.apple.com/search", params={"term": f"{artist} {album}", "entity": "album", "limit": 4}
    )
    resp.raise_for_status()
    return [
        r["artworkUrl100"].replace("100x100bb", "1000x1000bb")
        for r in resp.json().get("results", [])
        if r.get("artworkUrl100")
    ]


def _deezer(artist: str, album: str) -> list[str]:
    resp = metadata.http.get("https://api.deezer.com/search/album", params={"q": f"{artist} {album}", "limit": 4})
    resp.raise_for_status()
    return [r["cover_xl"] for r in resp.json().get("data", []) if r.get("cover_xl")]


def _musicbrainz(artist: str, album: str) -> list[str]:
    def phrase(text: str) -> str:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'

    resp = MusicBrainz()._get(
        "https://musicbrainz.org/ws/2/release",
        query=f"release:{phrase(album)} AND artist:{phrase(artist)}",
        fmt="json",
        limit=3,
    )
    resp.raise_for_status()
    return [f"https://coverartarchive.org/release/{r['id']}/front-500" for r in resp.json().get("releases", []) if r.get("id")]


def _lastfm(artist: str, album: str) -> list[str]:
    if not LastFm().enabled():
        return []
    data = LastFm._call("album.getInfo", artist=artist, album=album, autocorrect=1)
    images = [i.get("#text") for i in (data.get("album") or {}).get("image") or []]
    good = [url for url in images if url and LASTFM_PLACEHOLDER not in url]
    return good[-1:]  # the largest size


SOURCES = (("iTunes", _itunes), ("Deezer", _deezer), ("MusicBrainz", _musicbrainz), ("Last.fm", _lastfm))


def _urls(name: str, fetch, artist: str, album: str) -> list[tuple[str, str]]:
    try:
        return [(name, url) for url in fetch(artist, album)]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.info("%s cover search failed for %r - %r: %s", name, artist, album, exc)
        return []


def _download(url: str) -> bytes | None:
    try:
        resp = metadata.http.get(url, timeout=10)
        resp.raise_for_status()
    except httpx.HTTPError:
        return None
    data = resp.content
    is_image = data.startswith(_IMAGE_MAGIC) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    return data if is_image else None


def find_covers(artist: str, album: str, limit: int = 8) -> list[Cover]:
    """Distinct cover images for the album, in source order (iTunes, Deezer, MusicBrainz, Last.fm)."""
    if not (artist or album):
        return []
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="covers") as pool:
        per_source = pool.map(lambda s: _urls(s[0], s[1], artist, album), SOURCES)
        candidates = list(dict.fromkeys(pair for found in per_source for pair in found))  # drop repeated URLs
        images = pool.map(lambda c: _download(c[1]), candidates)
        covers: list[Cover] = []
        seen: set[str] = set()
        for (source, _), data in zip(candidates, images):
            if data is None or (digest := hashlib.sha1(data).hexdigest()) in seen:
                continue
            seen.add(digest)
            covers.append(Cover(source, data))
    return covers[:limit]
