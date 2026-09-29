"""Music platforms the bot can search.

To add a platform, subclass ``Source`` and add an instance to ``SOURCES``.
Downloading goes through yt-dlp using ``Track.url``, so any site yt-dlp
supports needs only search and link parsing here.
"""

import logging
import re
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
        return SOURCES[self.source].name


class Source:
    key: str  # short and stable: stored in button data and the cache, e.g. "yt"
    name: str  # shown to users, e.g. "YouTube"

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


def clean_artist(name: str | None) -> str:
    # Auto-generated YouTube Music channels are called "Artist - Topic".
    return re.sub(r"\s+-\s+Topic$", "", name or "").strip()


class YouTube(Source):
    key = "yt"
    name = "YouTube"
    LINK_RE = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/)|youtu\.be/)([\w-]{11})")

    def search(self, query: str, count: int) -> list[Track]:
        opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True}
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


SOURCES: dict[str, Source] = {s.key: s for s in [YouTube()]}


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


def search_all(query: str, count: int) -> list[Track]:
    """Search every source and interleave the results so each platform gets a fair share."""
    per_source: list[list[Track]] = []
    errors = 0
    for source in SOURCES.values():
        try:
            per_source.append(source.search(query, count))
        except Exception:
            log.exception("%s search failed for %r", source.name, query)
            errors += 1
    if errors == len(SOURCES):
        raise RuntimeError("every source failed")

    merged: list[Track] = []
    seen: set[str] = set()
    for i in range(max((len(r) for r in per_source), default=0)):
        for results in per_source:
            if i < len(results) and results[i].key not in seen:
                seen.add(results[i].key)
                merged.append(results[i])
    return merged
