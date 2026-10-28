"""Look up proper tags (artist, album, cover…) for a downloaded track and write them to the MP3.

Providers are tried in order (Genius, only with its token → iTunes → Deezer → Last.fm, only with its key →
MusicBrainz); the first confident match wins. Fields a Genius match lacks are filled from the next provider that matches. Without a match the file gets cleaned-up YouTube info instead.
To add a provider, subclass ``Provider`` and add it to ``PROVIDERS``.

Everything here is blocking; the bot calls ``enrich`` from a worker thread.
"""

import logging
import os
import re
import subprocess
import threading
import time
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

import httpx
import pykakasi
from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK

from sources import clean_artist

log = logging.getLogger("music-bot.metadata")

http = httpx.Client(timeout=5, follow_redirects=True, headers={"User-Agent": "sati-bot/1.0"})


@dataclass
class TrackMeta:
    title: str
    artist: str
    album: str | None = None
    album_artist: str | None = None
    year: str | None = None
    genre: str | None = None
    track_number: int | None = None
    cover_url: str | None = None
    provider: str = "YouTube"
    disc_number: int | None = None
    duration: int | None = None  # seconds; set for album tracks from the catalog
    filled_from: str | None = None  # provider that filled Genius's gaps (find_metadata only)


@dataclass
class Tagged:
    title: str
    performer: str
    thumbnail: Path | None  # small JPEG for Telegram's audio preview
    provider: str
    album: str | None
    track_number: int | None
    disc_number: int | None


# --------------------------------------------------------------------------- #
# Guessing artist/title from the YouTube video
# --------------------------------------------------------------------------- #

NOISE_WORDS = (
    r"official|video|audio|lyrics?|lyric video|visuali[sz]er|hd|hq|4k|8k|mv|m/v|"
    r"remaster(?:ed)?|music video|clip|explicit|клип|премьера|текст|аудио|official video|"
    r"релиз|хита?|новинка|трек"
)
NOISE_BRACKETS = re.compile(rf"\s*[(\[【「][^)\]】」]*\b(?:{NOISE_WORDS})\b[^)\]】」]*[)\]】」]", re.I)
DASH = re.compile(r"\s+[-–—]\s+")
SLASH = re.compile(r"\s+[/／]\s+")
JP_TITLE = re.compile(r"^\s*(?P<artist>[^「『\s][^「『]*?)\s*[「『](?P<title>[^」』]+)[」』]")


def clean_title(title: str) -> str:
    title = NOISE_BRACKETS.sub("", title)
    title = re.sub(r"\s*[|｜].*$", "", title)  # "Song | Channel promo"
    title = re.sub(r"\s*#\S+", "", title)  # hashtags
    return title.strip(" \"'«»“”")


def guess_artist_title(info: dict) -> tuple[str, str]:
    """Best guess of (artist, title) from yt-dlp's info (or a search result shaped like it)."""
    if info.get("track") and info.get("artist"):
        # YouTube Music / "Artist - Topic" uploads come with proper fields.
        return info["artist"], info["track"]

    raw = info.get("title") or ""
    # Japanese style: 'YOASOBI「群青」Official Music Video' — the title is inside the brackets.
    if match := JP_TITLE.match(raw):
        return match["artist"].strip(), match["title"].strip()

    title = clean_title(raw)
    parts = DASH.split(title, maxsplit=1)
    if len(parts) != 2:
        parts = SLASH.split(title, maxsplit=1)  # "Artist / Title"
    if len(parts) == 2 and all(parts):
        return parts[0].strip(), parts[1].strip(" \"'«»“”")
    return clean_artist(info.get("channel") or info.get("uploader")), title


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #

VERSION_WORDS = re.compile(
    r"\b(remix|live|acoustic|instrumental|cover|slowed|sped up|nightcore|karaoke|"
    r"english ver|tv size|off vocal)",
    re.I,
)

# --- Matching across scripts: "群青" / "Gunjou" / "Gunjo" should all be the same title.

_kakasi = pykakasi.kakasi()
JAPANESE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uff66-\uff9f]")
ALT_SPLIT = re.compile(r"\s*(?:・|\s/\s|／|\|)\s*")
BRACKETED = re.compile(r"[(\[（【「『]([^)\]）】」』]+)[)\]）】」』]")


def romanize(text: str) -> str:
    """Japanese kana/kanji to Latin letters (Hepburn); other text is left as it is."""
    if not JAPANESE.search(text):
        return text
    return " ".join(part["hepburn"] or part["orig"] for part in _kakasi.convert(text))


_CYRILLIC = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z",
    "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh",
    "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "і": "i", "ї": "yi", "є": "ye", "ґ": "g", "ў": "u",
}


def translit(text: str) -> str:
    """Cyrillic letters to Latin (Russian/Ukrainian/Belarusian); capitals stay capitals, other text is left as it is."""
    out = []
    for ch in text:
        latin = _CYRILLIC.get(ch.lower())
        out.append(ch if latin is None else latin.capitalize() if ch.isupper() else latin)
    return "".join(out)


def _fold(text: str) -> str:
    """Compact form for comparing: Japanese and Cyrillic transliterated to Latin, lowercase, no
    spaces/punctuation, long vowels shortened, and spelling variants of Latin transliterations collapsed."""
    text = re.sub(r"[^\w]", "", translit(_normalize(romanize(text))).replace(" ", ""))
    for long, short in (("ou", "o"), ("oo", "o"), ("uu", "u"), ("aa", "a"), ("ii", "i")):
        text = text.replace(long, short)
    for variant, short in (
        ("shch", "sh"), ("sch", "sh"), ("kh", "h"), ("ts", "c"), ("tz", "c"), ("j", "y"), ("iy", "y"), ("ia", "ya"),
    ):
        text = text.replace(variant, short)
    return text


def title_variants(title: str) -> set[str]:
    """Every name a title might go by: the whole, bracketed alternatives, and parts around ・ or /."""
    pieces = {title, BRACKETED.sub(" ", title)}
    pieces.update(BRACKETED.findall(title))
    for piece in list(pieces):
        pieces.update(ALT_SPLIT.split(piece))
    variants = {_fold(p) for p in pieces}
    return {v for v in variants if len(v) >= 2}


LATIN = re.compile(r"[A-Za-z]")
NOT_A_TITLE = re.compile(rf"^\s*(?:{NOISE_WORDS}|romaji|eng(?:lish)?|jpn?|japanese|lyrics?|ver\.?|version)\b", re.I)


HIRAGANA_ONLY = re.compile(r"^[\u3040-\u309f]+$")
PARTICLES = {"は": "wa", "を": "wo", "へ": "e", "に": "ni", "が": "ga", "の": "no", "で": "de", "と": "to", "も": "mo"}


def _romanize_mixed(title: str) -> str:
    """Romanize the Japanese parts of a title, keeping Latin text and punctuation exactly as written."""
    out = ""
    prev_japanese = False
    for part in _kakasi.convert(title):
        orig = part["orig"]
        if not JAPANESE.search(orig):
            # Latin text, spaces and punctuation stay as they are; a word right after Japanese needs a space.
            if prev_japanese and orig[:1].isalnum():
                out += " "
            out += orig
            prev_japanese = False
            continue
        if orig in PARTICLES:
            text, glue = PARTICLES[orig], False
        else:
            text = part["hepburn"]
            # Okurigana (駆け|る) belongs to the previous word.
            glue = prev_japanese and HIRAGANA_ONLY.match(orig) and len(orig) <= 2
        if glue:
            out += text
        else:
            out += ("" if not out or out.endswith((" ", "(", "[", "「")) else " ") + text
        prev_japanese = True
    out = re.sub(r"\s+([!?.,)\]」])", r"\1", re.sub(r"\s+", " ", out)).strip()
    return out[:1].upper() + out[1:]


def english_title(title: str) -> str:
    """Rule for track names: leave a title that's all one language alone; make a mixed one English.

    Version labels like "(TV size)" don't count when deciding. A mixed title uses its English/Latin
    alternative when it has one ("ハルジオン・Halzion" → "Halzion", "夜に駆ける (Racing into the Night)"
    → "Racing into the Night"), keeping version labels; otherwise its Japanese part is romanized
    ("恋はDOMINO!" → "Koi wa DOMINO!").
    """
    versions = [f"({b})" for b in BRACKETED.findall(title) if VERSION_WORDS.search(b) or NOT_A_TITLE.match(b)]
    core = BRACKETED.sub(lambda m: " " if VERSION_WORDS.search(m[1]) or NOT_A_TITLE.match(m[1]) else m[0], title)
    if not (JAPANESE.search(core) and LATIN.search(core)):
        return title  # entirely in one language

    pieces = set(BRACKETED.findall(core)) | set(ALT_SPLIT.split(BRACKETED.sub(" ", core)))
    alternatives = [
        p.strip(" \"'«»“”")
        for p in pieces
        if p.strip() and LATIN.search(p) and not JAPANESE.search(p) and not NOT_A_TITLE.match(p)
    ]
    # An alternative must be a real name, not a fragment of a mixed title like "恋はDOMINO!".
    alternatives = [p for p in alternatives if len(p) >= 3 and (BRACKETED.search(core) or ALT_SPLIT.search(core))]
    if alternatives:
        return " ".join([max(alternatives, key=len), *versions])
    return " ".join([_romanize_mixed(core.strip()), *versions])


def _title_score(want: str, got: str) -> float:
    best = 0.0
    for a in title_variants(want):
        for b in title_variants(got):
            score = _similar(a, b)
            # Uploads often append extras after the title ("… - Album Name - Lyrics HQ").
            shorter, longer = sorted((a, b), key=len)
            if len(shorter) >= 6 and longer.startswith(shorter):
                score = max(score, 0.9)
            best = max(best, score)
    return best


def _normalize(text: str, drop_brackets: bool = False) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = text.replace("ё", "е")
    if drop_brackets:
        text = re.sub(r"[(\[].*?[)\]]", " ", text)
    text = re.sub(r"\b(feat|ft|featuring)\b\.?.*$", " ", text)
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(text.split())


ARTIST_SEPARATORS = re.compile(r"\s*(?:,|&|\+|/|;|\bx\b|\bvs\.?|\band\b|\bи\b|\bfeat\.?|\bft\.?|\bfeaturing\b)\s*", re.I)


def _artist_names(text: str) -> set[str]:
    names = (_normalize(part) for part in ARTIST_SEPARATORS.split(text or ""))
    return {name for name in names if name}


def _similar(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def artists_overlap(a: str, b: str) -> bool:
    """True if the two credits share an artist name (any order, any script)."""
    names_a, names_b = _artist_names(a), _artist_names(b)
    return bool(names_a & names_b or {_fold(n) for n in names_a} & {_fold(n) for n in names_b})


def same_version(want_title: str, got_title: str) -> bool:
    """Neither title is a live/remix/cover/English Ver./… version the other isn't."""
    return set(VERSION_WORDS.findall(want_title.lower())) == set(VERSION_WORDS.findall(got_title.lower()))


def match_score(meta: TrackMeta, duration: int | None, artist: str, title: str, cand_duration: int | None) -> float:
    """0 if ``meta`` isn't the same recording as the guess, otherwise a score (higher is better)."""
    title_score = _title_score(title, meta.title)
    if title_score < 0.8:
        return 0

    # A remix/live/etc. must match the same kind of version.
    if not same_version(title, meta.title):
        return 0

    # Collaborations are credited in any order ("A & B" vs "B, A"), so compare individual names.
    want_names, got_names = _artist_names(artist), _artist_names(meta.artist)
    if want_names & got_names or {_fold(n) for n in want_names} & {_fold(n) for n in got_names}:
        artist_score = 1.0
    else:
        artist_score = _similar(_fold(artist), _fold(meta.artist))
        if artist_score < 0.7:
            # Japanese names romanize unreliably (米津玄師 vs Kenshi Yonezu): accept a different-script
            # artist only when the title is a near-exact match and both lengths are known and close.
            different_script = bool(JAPANESE.search(artist)) != bool(JAPANESE.search(meta.artist))
            if not (different_script and title_score >= 0.9 and duration and cand_duration):
                return 0
            artist_score = 0.5

    # Music videos often add an intro/outro, so allow 10 s or 8 %, whichever is larger.
    if duration and cand_duration and abs(duration - cand_duration) > max(10, 0.08 * duration):
        return 0
    return title_score + artist_score


def _genius_get(path: str, params: dict | None = None, timeout: float | None = None) -> dict:
    """GET api.genius.com/<path>; returns the JSON "response". The token goes only in the Authorization header.

    Callers return []/{} without a token before calling this. Errors propagate; their text holds the URL, not the token.
    """
    token = os.getenv("GENIUS_ACCESS_TOKEN", "").strip()
    kwargs = {} if timeout is None else {"timeout": timeout}
    resp = http.get(
        f"https://api.genius.com/{path}",
        params=params,
        headers={"Authorization": f"Bearer {token}"},
        **kwargs,
    )
    resp.raise_for_status()
    return resp.json()["response"]


def genius_search(query: str, limit: int = 10, timeout: float | None = None) -> list[dict]:
    """Song results of a Genius search; [] without GENIUS_ACCESS_TOKEN (no request). The token goes only in the header."""
    if not os.getenv("GENIUS_ACCESS_TOKEN", "").strip():
        return []
    response = _genius_get("search", {"q": query}, timeout)
    return [h["result"] for h in response["hits"] if h.get("type") == "song"][:limit]


def genius_song(song_id: int, timeout: float | None = None) -> dict:
    """The Genius song record (album, release date…); {} without GENIUS_ACCESS_TOKEN (no request)."""
    if not os.getenv("GENIUS_ACCESS_TOKEN", "").strip():
        return {}
    return _genius_get(f"songs/{song_id}", timeout=timeout)["song"]


# --------------------------------------------------------------------------- #
# Providers
# --------------------------------------------------------------------------- #


class Provider:
    name: str

    def enabled(self) -> bool:
        return True

    def lookup(self, artist: str, title: str, duration: int | None) -> TrackMeta | None:
        raise NotImplementedError

    @staticmethod
    def best(candidates, artist: str, title: str, duration: int | None) -> tuple[TrackMeta, object] | None:
        """Pick the best-matching (TrackMeta, raw) pair from (TrackMeta, raw, candidate_duration) items."""
        scored = [(match_score(m, duration, artist, title, d), m, raw) for m, raw, d in candidates]
        scored = [s for s in scored if s[0] > 0]
        if not scored:
            return None
        _, meta, raw = max(scored, key=lambda s: s[0])
        return meta, raw


GENIUS_DEFAULT_COVER = "default_cover_image"  # Genius's placeholder art URL contains this


class Genius(Provider):
    name = "Genius"

    def enabled(self) -> bool:
        return bool(os.getenv("GENIUS_ACCESS_TOKEN", "").strip())

    def lookup(self, artist, title, duration):
        candidates = []
        for song in genius_search(f"{artist} {title}"):
            primary = song["primary_artist"]["name"]  # e.g. "米津玄師 (Kenshi Yonezu)"
            variants = dict.fromkeys([primary, BRACKETED.sub(" ", primary).strip(), *BRACKETED.findall(primary)])
            for variant in variants:
                if variant:
                    candidates.append((TrackMeta(title=song["title"], artist=variant, provider=self.name), song, None))
        found = self.best(candidates, artist, title, duration)
        if not found:
            return None

        _, song = found
        primary = song["primary_artist"]["name"]
        cover = song.get("song_art_image_url") or ""
        year = (song.get("release_date_components") or {}).get("year")
        meta = TrackMeta(
            title=song["title"],
            artist=BRACKETED.sub(" ", primary).strip() or primary,
            year=str(year) if year else None,
            cover_url=None if not cover or GENIUS_DEFAULT_COVER in cover else cover,
            provider=self.name,
        )
        # The search hit lacks the album; fetch it for the winner only.
        try:
            details = genius_song(song["id"])
            album = details.get("album") or {}
            meta.album = album.get("name")
            meta.album_artist = (album.get("artist") or {}).get("name")
            if meta.year is None:
                meta.year = (details.get("release_date") or "")[:4] or None
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            log.info("Genius details unavailable for %s: %s", song.get("id"), type(exc).__name__)
        return meta


class ITunes(Provider):
    name = "iTunes"

    def lookup(self, artist, title, duration):
        resp = http.get(
            "https://itunes.apple.com/search",
            params={"term": f"{artist} {title}", "entity": "song", "limit": 10},
        )
        resp.raise_for_status()
        candidates = []
        for r in resp.json().get("results", []):
            meta = TrackMeta(
                title=r.get("trackName", ""),
                artist=r.get("artistName", ""),
                album=r.get("collectionName"),
                album_artist=r.get("collectionArtistName") or r.get("artistName"),
                year=(r.get("releaseDate") or "")[:4] or None,
                genre=r.get("primaryGenreName"),
                track_number=r.get("trackNumber"),
                cover_url=(r.get("artworkUrl100") or "").replace("100x100bb", "1000x1000bb") or None,
                provider=self.name,
            )
            millis = r.get("trackTimeMillis")
            candidates.append((meta, r, millis // 1000 if millis else None))
        found = self.best(candidates, artist, title, duration)
        return found[0] if found else None


class Deezer(Provider):
    name = "Deezer"

    def lookup(self, artist, title, duration):
        resp = http.get("https://api.deezer.com/search", params={"q": f"{artist} {title}", "limit": 10})
        resp.raise_for_status()
        candidates = []
        for r in resp.json().get("data", []):
            meta = TrackMeta(
                title=r.get("title", ""),
                artist=(r.get("artist") or {}).get("name", ""),
                album=(r.get("album") or {}).get("title"),
                cover_url=(r.get("album") or {}).get("cover_xl"),
                provider=self.name,
            )
            candidates.append((meta, r, r.get("duration")))
        found = self.best(candidates, artist, title, duration)
        if not found:
            return None

        meta, raw = found
        # Search results lack genre, year and track number; fetch them for the winner only.
        try:
            album = http.get(f"https://api.deezer.com/album/{raw['album']['id']}").json()
            meta.album_artist = (album.get("artist") or {}).get("name") or meta.artist
            meta.year = (album.get("release_date") or "")[:4] or None
            genres = (album.get("genres") or {}).get("data") or []
            meta.genre = genres[0]["name"] if genres else None
            meta.track_number = http.get(f"https://api.deezer.com/track/{raw['id']}").json().get("track_position")
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            log.info("Deezer details unavailable for %s: %s", raw.get("id"), exc)
        return meta


LASTFM_URL = "https://ws.audioscrobbler.com/2.0/"
LASTFM_PLACEHOLDER = "2a96cbd8b46e442fc41c2b86b821562f"  # Last.fm's grey star image


class LastFm(Provider):
    name = "Last.fm"

    def enabled(self) -> bool:
        return bool(os.getenv("LASTFM_API_KEY", "").strip())

    @staticmethod
    def _call(method: str, **params) -> dict:
        """GET a Last.fm API method; returns the JSON body.

        The api_key travels in the URL, which httpx puts in its error texts, so every httpx error is
        re-raised without its text or cause: the key never reaches an exception message or a log record.
        """
        key = os.getenv("LASTFM_API_KEY", "").strip()
        try:
            resp = http.get(LASTFM_URL, params={"method": method, "api_key": key, "format": "json", **params})
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            reason = f"Last.fm request failed: {type(exc).__name__}"
            if isinstance(exc, httpx.HTTPStatusError):
                reason += f" {exc.response.status_code}"
            raise httpx.HTTPError(reason) from None

    def lookup(self, artist, title, duration):
        data = self._call("track.search", track=title, artist=artist, limit=10)
        if "error" in data:
            return None
        tracks = data["results"]["trackmatches"]["track"]
        if isinstance(tracks, dict):
            tracks = [tracks]
        candidates = [(TrackMeta(title=t["name"], artist=t["artist"], provider=self.name), t, None) for t in tracks]
        found = self.best(candidates, artist, title, duration)
        if not found:
            return None

        meta, _ = found
        # The search hit lacks album, genre and length; fetch them for the winner only.
        try:
            info = self._call("track.getInfo", track=meta.title, artist=meta.artist, autocorrect=1)
            if "error" in info:
                return meta
            track = info["track"]
            length = int(track.get("duration") or 0) // 1000 or None
            if length and match_score(meta, duration, artist, title, length) == 0:
                return None  # a different recording
            album = track.get("album") or {}
            covers = [
                i["#text"] for i in album.get("image") or [] if i.get("#text") and LASTFM_PLACEHOLDER not in i["#text"]
            ]
            position = str((album.get("@attr") or {}).get("position", ""))
            tags = (track.get("toptags") or {}).get("tag") or []
            # Compute everything first, assign together: a late error must not leave meta half-set.
            album_title = album.get("title")
            album_artist = album.get("artist")
            cover_url = covers[-1] if covers else None
            track_number = int(position) if position.isdigit() else None
            genre = tags[0]["name"] if tags else None
            meta.duration = length
            meta.album = album_title
            meta.album_artist = album_artist
            meta.cover_url = cover_url
            meta.track_number = track_number
            meta.genre = genre
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            log.info("Last.fm details unavailable for %r: %s", meta.title, type(exc).__name__)
        return meta


class MusicBrainz(Provider):
    name = "MusicBrainz"
    _lock = threading.Lock()
    _last_request = 0.0

    def _get(self, url: str, **params) -> httpx.Response:
        # MusicBrainz allows one request per second per client.
        with self._lock:
            wait = 1.0 - (time.monotonic() - MusicBrainz._last_request)
            if wait > 0:
                time.sleep(wait)
            MusicBrainz._last_request = time.monotonic()
            # MusicBrainz asks clients to include a way to contact them.
            contact = os.getenv("MUSICBRAINZ_CONTACT", "").strip()
            agent = f"sati-bot/1.0 ( {contact} )" if contact else "sati-bot/1.0"
            return http.get(url, params=params, headers={"User-Agent": agent})

    def lookup(self, artist, title, duration):
        def phrase(text: str) -> str:
            return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'

        # Artist words are ORed so "OTURRO, 5opka" still finds "OTURRO & 5opka".
        artist_words = " ".join(re.sub(r'[+\-&|!(){}\[\]^"~*?:\\/,]', " ", artist).split())
        resp = self._get(
            "https://musicbrainz.org/ws/2/recording",
            query=f"recording:{phrase(title)} AND artist:({artist_words})",
            fmt="json",
            limit=15,
        )
        resp.raise_for_status()
        wants_live = "live" in title.lower()
        candidates = []
        for r in resp.json().get("recordings", []):
            # Concert recordings share the song's title; MusicBrainz marks them in the disambiguation.
            if not wants_live and "live" in (r.get("disambiguation") or "").lower():
                continue
            release = self._pick_release(r.get("releases") or [])
            if release is None:
                continue
            credit = "".join(c.get("name", "") + c.get("joinphrase", "") for c in r.get("artist-credit", []))
            track_number = next(
                (
                    int(t["number"])
                    for medium in release.get("media") or []
                    for t in medium.get("track") or []
                    if str(t.get("number", "")).isdigit()
                ),
                None,
            )
            meta = TrackMeta(
                title=r.get("title", ""),
                artist=credit,
                album=release.get("title"),
                album_artist="".join(
                    c.get("name", "") + c.get("joinphrase", "") for c in release.get("artist-credit") or []
                ) or credit,
                year=(r.get("first-release-date") or release.get("date") or "")[:4] or None,
                track_number=track_number,
                cover_url=f"https://coverartarchive.org/release/{release['id']}/front-500",
                provider=self.name,
            )
            length = r.get("length")
            candidates.append((meta, r, length // 1000 if length else None))
        found = self.best(candidates, artist, title, duration)
        return found[0] if found else None

    @staticmethod
    def _pick_release(releases: list[dict]) -> dict | None:
        """The earliest official studio album (or single/EP); None if there are only bootlegs/live releases."""
        type_rank = {"Album": 0, "Single": 1, "EP": 2}

        def usable(rel: dict) -> bool:
            group = rel.get("release-group") or {}
            return (
                rel.get("status") == "Official"
                and group.get("primary-type") in type_rank
                and not {"Live", "Compilation", "Soundtrack", "Remix", "DJ-mix"} & set(group.get("secondary-types") or [])
            )

        good = [rel for rel in releases if usable(rel) and rel.get("id")]
        if not good:
            return None
        return min(
            good,
            key=lambda rel: (
                type_rank[rel["release-group"]["primary-type"]],
                rel.get("date") or "9999",
            ),
        )


PROVIDERS: list[Provider] = [Genius(), ITunes(), Deezer(), LastFm(), MusicBrainz()]


FILL_FIELDS = ("album", "album_artist", "year", "genre", "track_number", "disc_number", "cover_url", "duration")


def _try_lookup(provider: Provider, artist: str, title: str, duration: int | None) -> TrackMeta | None:
    """Call one provider; a network or parsing failure is logged and counts as no match."""
    try:
        return provider.lookup(artist, title, duration)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("%s lookup failed for %r - %r: %s", provider.name, artist, title, exc)
        return None


def find_metadata(artist: str, title: str, duration: int | None) -> TrackMeta | None:
    base = None
    rest: list[Provider] = []
    for index, provider in enumerate(PROVIDERS):
        if not provider.enabled():
            continue
        if base := _try_lookup(provider, artist, title, duration):
            rest = PROVIDERS[index + 1 :]
            break
    if base is None or base.provider != "Genius":
        return base
    if all(getattr(base, field) is not None for field in FILL_FIELDS):
        return base

    # Genius's fields win; the next enabled provider that matches (with Genius's names) fills the gaps.
    for provider in rest:
        if not provider.enabled():
            continue
        if filler := _try_lookup(provider, base.artist, base.title, duration):
            for field in FILL_FIELDS:
                if getattr(base, field) is None:
                    setattr(base, field, getattr(filler, field))
            base.filled_from = filler.provider
            break
    return base


# --------------------------------------------------------------------------- #
# Cover art and tag writing
# --------------------------------------------------------------------------- #


def _ffmpeg_square(src: Path, dst: Path, size: int, quality: int) -> bool:
    """Center-crop ``src`` to a square JPEG at most ``size`` px wide."""
    result = subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
            "-vf", f"crop='min(iw,ih)':'min(iw,ih)',scale='min({size},iw)':-2",
            "-frames:v", "1", "-q:v", str(quality), str(dst),
        ],
        capture_output=True,
    )
    return result.returncode == 0 and dst.exists()


def _download(url: str, dst: Path) -> bool:
    try:
        resp = http.get(url)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        log.info("Cover download failed (%s): %s", url, exc)
        return False
    dst.write_bytes(resp.content)
    return True


def _write_tags(mp3: Path, meta: TrackMeta, cover: Path | None) -> None:
    tags = ID3()
    tags.add(TIT2(encoding=3, text=meta.title))
    tags.add(TPE1(encoding=3, text=meta.artist))
    if meta.album:
        tags.add(TALB(encoding=3, text=meta.album))
    if meta.album_artist:
        tags.add(TPE2(encoding=3, text=meta.album_artist))
    if meta.year:
        tags.add(TDRC(encoding=3, text=meta.year))
    if meta.genre:
        tags.add(TCON(encoding=3, text=meta.genre))
    if meta.track_number:
        tags.add(TRCK(encoding=3, text=str(meta.track_number)))
    if meta.disc_number:
        tags.add(TPOS(encoding=3, text=str(meta.disc_number)))
    if cover:
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover.read_bytes()))
    # ID3v2.3 is what most players (Windows, car stereos) read reliably.
    tags.save(mp3, v2_version=3)


def enrich(
    mp3: Path, info: dict, youtube_thumbnail: Path | None, workdir: Path, meta: TrackMeta | None = None
) -> Tagged:
    """Tag ``mp3`` and return what Telegram should show.

    With ``meta`` (album downloads) those tags are used as-is; otherwise they're looked up.
    """
    if meta is None:
        artist, title = guess_artist_title(info)
        duration = int(info["duration"]) if info.get("duration") else None
        meta = find_metadata(artist, title, duration) if artist and title else None
        if meta is None and artist and DASH.search(title):
            # "Song - Album Name - Lyrics HQ": retry with just the part before the next dash.
            meta = find_metadata(artist, DASH.split(title, maxsplit=1)[0], duration)
        if meta is None:
            meta = TrackMeta(title=title or info.get("title") or "Unknown title", artist=artist)

    meta.title = english_title(meta.title)
    gaps = f" (gaps from {meta.filled_from})" if meta.filled_from else ""
    log.info("Tags for %s from %s%s: %s - %s (%s)", info.get("id"), meta.provider, gaps, meta.artist, meta.title, meta.album)

    source_image = None
    if meta.cover_url and _download(meta.cover_url, workdir / "cover_src"):
        source_image = workdir / "cover_src"
    elif youtube_thumbnail and youtube_thumbnail.exists():
        source_image = youtube_thumbnail

    cover = thumb = None
    if source_image:
        if _ffmpeg_square(source_image, workdir / "cover.jpg", 1000, 2):
            cover = workdir / "cover.jpg"
        # Telegram wants a JPEG thumbnail of at most 320x320 and 200 KB.
        if _ffmpeg_square(source_image, workdir / "thumb.jpg", 320, 5) and (workdir / "thumb.jpg").stat().st_size < 200_000:
            thumb = workdir / "thumb.jpg"

    _write_tags(mp3, meta, cover)
    return Tagged(
        title=meta.title,
        performer=meta.artist,
        thumbnail=thumb,
        provider=meta.provider,
        album=meta.album,
        track_number=meta.track_number,
        disc_number=meta.disc_number,
    )
