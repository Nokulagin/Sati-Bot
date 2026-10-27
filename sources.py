"""Music platforms the bot can search.

To add a platform, subclass ``Source`` and add an instance to ``SOURCES``.
Downloading goes through yt-dlp using ``Track.url``, so any site yt-dlp
supports needs only search and link parsing here.

``SOURCES`` is in priority order: search uses the first source that finds
anything, and later sources are fallbacks.
"""

import logging
import re
from collections import OrderedDict
from dataclasses import dataclass

import yt_dlp

log = logging.getLogger("music-bot.sources")


@dataclass
class Track:
    source: str  # Source.key
    id: str  # id within that source
    title: str
    artist: str
    duration: int | None
    url: str
    thumbnail: str | None = None

    @property
    def key(self) -> str:
        """Globally unique id, used in button data, inline result ids and the file_id cache."""
        return f"{self.source}:{self.id}"

    @property
    def source_name(self) -> str:
        source = SOURCES.get(self.source)
        return source.name if source else SOURCE_NAMES.get(self.source, self.source)


class Source:
    key: str  # short and stable: stored in button data and the cache, e.g. "yt"
    name: str  # shown to users, e.g. "YouTube"
    ie_key: str  # yt-dlp extractor name, used to map playlist entries back to the source

    def search(self, query: str, count: int) -> list[Track]:
        """Return up to ``count`` results, best first. Blocking — the bot runs it in a thread.

        Track ids must stay short (Telegram button data is limited to 64 bytes).
        """
        raise NotImplementedError

    def track_url(self, track_id: str) -> str:
        raise NotImplementedError

    def parse_link(self, text: str) -> str | None:
        """Return the track id if ``text`` contains a link to a track on this platform."""
        return None

    def parse_collection(self, text: str) -> str | None:
        """Return a playlist/album URL if ``text`` links to one on this platform."""
        return None


def clean_artist(name: str | None) -> str:
    # Auto-generated YouTube Music channels are called "Artist - Topic".
    return re.sub(r"\s+-\s+Topic$", "", name or "").strip()


class YouTube(Source):
    key = "yt"
    name = "YouTube"
    ie_key = "Youtube"
    PLAYLIST_RE = re.compile(r"youtube\.com/playlist\?(?:.*&)?list=([\w-]+)")
    LINK_RE = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/)|youtu\.be/)([\w-]{11})")

    def search(self, query: str, count: int) -> list[Track]:
        opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True, "socket_timeout": 10}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{count}:{query}", download=False)

        tracks = []
        for entry in info.get("entries") or []:
            if not entry or not entry.get("id") or entry.get("live_status") == "is_live":
                continue
            tracks.append(
                Track(
                    source=self.key,
                    id=entry["id"],
                    title=entry.get("title") or "Unknown title",
                    artist=clean_artist(entry.get("channel") or entry.get("uploader")),
                    duration=int(entry["duration"]) if entry.get("duration") else None,
                    url=self.track_url(entry["id"]),
                    thumbnail=f"https://i.ytimg.com/vi/{entry['id']}/mqdefault.jpg",
                )
            )
        return tracks

    def track_url(self, track_id: str) -> str:
        return f"https://www.youtube.com/watch?v={track_id}"

    def parse_link(self, text: str) -> str | None:
        match = self.LINK_RE.search(text)
        return match.group(1) if match else None

    def parse_collection(self, text: str) -> str | None:
        # Also matches music.youtube.com album links. A watch?v=…&list=… link stays a single track.
        match = self.PLAYLIST_RE.search(text)
        return f"https://www.youtube.com/playlist?list={match.group(1)}" if match else None


class SoundCloud(Source):
    key = "sc"
    name = "SoundCloud"
    ie_key = "Soundcloud"
    SET_RE = re.compile(r"soundcloud\.com/([\w-]+)/sets/([\w-]+)")
    LINK_RE = re.compile(r"soundcloud\.com/([\w-]+)/([\w-]+)")
    NOT_TRACKS = {"sets", "tracks", "albums", "popular-tracks", "reposts", "likes", "followers", "following"}

    def search(self, query: str, count: int) -> list[Track]:
        opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True, "socket_timeout": 10}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"scsearch{count}:{query}", download=False)

        tracks = []
        for entry in info.get("entries") or []:
            if not entry or not entry.get("id"):
                continue
            thumbs = [t for t in entry.get("thumbnails") or [] if t.get("url")]
            best_thumb = max(thumbs, key=lambda t: t.get("width") or 0)["url"] if thumbs else None
            tracks.append(
                Track(
                    source=self.key,
                    id=str(entry["id"]),
                    title=entry.get("title") or "Unknown title",
                    artist=entry.get("artist") or entry.get("uploader") or "",
                    duration=int(entry["duration"]) if entry.get("duration") else None,
                    url=self.track_url(str(entry["id"])),
                    thumbnail=best_thumb,
                )
            )
        return tracks

    def track_url(self, track_id: str) -> str:
        # Search gives numeric ids; pasted links give "user/slug" paths.
        if track_id.isdigit():
            return f"https://api.soundcloud.com/tracks/{track_id}"
        return f"https://soundcloud.com/{track_id}"

    def parse_link(self, text: str) -> str | None:
        match = self.LINK_RE.search(text)
        if not match or match.group(2) in self.NOT_TRACKS:
            return None
        return f"{match.group(1)}/{match.group(2)}"

    def parse_collection(self, text: str) -> str | None:
        match = self.SET_RE.search(text)
        return f"https://soundcloud.com/{match.group(1)}/sets/{match.group(2)}" if match else None


SOURCES: dict[str, Source] = {s.key: s for s in [YouTube(), SoundCloud()]}

# Display names of non-download "sources" such as the music catalogs (filled in by catalog.py).
SOURCE_NAMES: dict[str, str] = {}

# Recently seen search results, so a failed download knows which song to look for elsewhere.
_known: OrderedDict[str, Track] = OrderedDict()


def remember(tracks: list[Track]) -> None:
    for track in tracks:
        _known[track.key] = track
        _known.move_to_end(track.key)
    while len(_known) > 5000:
        _known.popitem(last=False)


def known_track(key: str) -> Track | None:
    return _known.get(key)


def resolve(key: str) -> tuple[Source, str] | None:
    """Split a Track.key back into its source and id; None if the source is unknown."""
    source_key, sep, track_id = key.partition(":")
    if not sep:
        # Keys saved before sources existed were bare YouTube ids.
        return SOURCES["yt"], key
    source = SOURCES.get(source_key)
    return (source, track_id) if source else None


def find_link(text: str) -> Track | None:
    """If ``text`` contains a track link from any source, return a minimal Track for it."""
    for source in SOURCES.values():
        if track_id := source.parse_link(text):
            url = source.track_url(track_id)
            return Track(source.key, track_id, "your link", "", None, url)
    return None


def find_collection(text: str) -> str | None:
    """If ``text`` links to a playlist, album or set on any source, return its URL."""
    for source in SOURCES.values():
        if url := source.parse_collection(text):
            return url
    return None


def playlist_tracks(url: str, limit: int) -> tuple[str, list[Track]]:
    """Title and tracks (in playlist order) of a playlist/set URL. Blocking."""
    by_ie = {s.ie_key: s for s in SOURCES.values()}
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True, "playlistend": limit}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    tracks = []
    for entry in info.get("entries") or []:
        source = by_ie.get(entry.get("ie_key") or "")
        if not entry or not source or not entry.get("id"):
            continue
        track_id = str(entry["id"])
        tracks.append(
            Track(
                source=source.key,
                id=track_id,
                title=entry.get("title") or "",
                artist=clean_artist(entry.get("channel") or entry.get("uploader")),
                duration=int(entry["duration"]) if entry.get("duration") else None,
                url=source.track_url(track_id),
            )
        )
    remember(tracks)
    return info.get("title") or "Playlist", tracks


def search_all(query: str, count: int, sources: list[Source] | None = None) -> list[Track]:
    """Results from the first source (in priority order) that finds anything."""
    failures = 0
    candidates = sources or list(SOURCES.values())
    for source in candidates:
        try:
            tracks = source.search(query, count)
        except Exception:
            log.exception("%s search failed for %r", source.name, query)
            failures += 1
            continue
        if tracks:
            remember(tracks)
            return tracks
    if failures == len(candidates):
        raise RuntimeError("every source failed")
    return []
