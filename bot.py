"""Telegram bot that finds songs and albums and sends them as MP3 using yt-dlp.

Platforms live in sources.py: YouTube is the main source, SoundCloud the
fallback when YouTube has nothing or a download fails.

Ways to use it:
  * Private chat: send a song name (or a track link), pick a result, get the MP3.
    Switch the results to albums, use /album, or paste a playlist/album/set link
    to get a whole album, sent in groups of 10 sorted by track number.
  * Inline mode: type "@YourBot song name" in any chat, pick a result, and the
    placeholder message is replaced with the audio once it has been downloaded.
"""

import asyncio
import hashlib
import html
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

import mutagen
import yt_dlp
from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InputMediaAudio,
    InputMediaPhoto,
    InputTextMessageContent,
    LinkPreviewOptions,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from albums import Album, album_cache_prefix, album_tracks, find_uploads, search_albums
from catalog import catalog_meta, is_catalog_key
from metadata import TrackMeta, _ffmpeg_square, enrich, guess_artist_title
from search import SearchFailed, parse_query, pick_confident
from sources import (
    SOURCES,
    Track,
    find_collection,
    find_link,
    known_track,
    playlist_tracks,
    remember,
    resolve,
)

import covers
import library
import names
import search as search_pipeline
from users import ROLES, UserStore

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
CACHE_CHAT_ID = int(os.environ["CACHE_CHAT_ID"]) if os.getenv("CACHE_CHAT_ID") else None
MAX_DURATION = int(os.getenv("MAX_DURATION", "1200"))
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
MAX_ALBUM_TRACKS = int(os.getenv("MAX_ALBUM_TRACKS", "40"))
CACHE_FILE = Path(os.getenv("CACHE_FILE", "file_ids.json"))
USERS_DB = Path(os.getenv("USERS_DB", "users.db"))

TELEGRAM_UPLOAD_LIMIT = 50 * 1024 * 1024
INLINE_DEBOUNCE_SECONDS = 0.7
PAGE_SIZE = 5
MAX_PAGES = 10
MEDIA_GROUP_SIZE = 10  # Telegram's limit per album message
# Telegram rejects an upload request much above 50 MB in total ("Request Entity Too Large"),
# so a group of 10 MP3s can't always be uploaded in one go.
GROUP_UPLOAD_LIMIT = 45 * 1024 * 1024
MAX_ALTERNATIVES = 3  # other uploads tried when a track can't be downloaded
INLINE_ALBUMS = 3  # albums shown above the tracks in inline results

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("music-bot")


class TrackError(Exception):
    """A user-facing reason why a track can't be delivered."""


class NoAudioMatch(TrackError):
    """A catalog track has no upload that matches it for sure; ``uploads`` (never empty) are offered instead."""

    def __init__(self, uploads: list[Track], query: str):
        super().__init__("I couldn't match this track to an upload for sure.")
        self.uploads = uploads
        self.query = query


class Unavailable(Exception):
    """This particular upload can't be downloaded (blocked, DRM, preview only…); another upload might work."""


@dataclass
class Download:
    path: Path
    title: str
    performer: str
    duration: int | None
    thumbnail: Path | None
    provider: str
    album: str | None
    track_number: int | None
    disc_number: int | None


def fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "?:??"
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------- #
# file_id cache: once a track is uploaded, Telegram lets us resend it instantly
# --------------------------------------------------------------------------- #


class FileIdCache:
    def __init__(self, path: Path):
        self.path = path
        try:
            data: dict[str, str] = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            data = {}
        # Entries saved before sources existed are bare YouTube ids.
        self.data = {(k if ":" in k else f"yt:{k}"): v for k, v in data.items()}

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def set(self, key: str, file_id: str) -> None:
        self.data[key] = file_id
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data))
        tmp.replace(self.path)


class DownloadQueue:
    """First-in-first-out download slots shared by every user.

    ``ticket()`` is synchronous, so a request that needs several downloads (an album) can take
    all its places in the queue at once, before anything else gets in between.
    """

    def __init__(self, workers: int):
        self.free = workers
        self.waiting: deque[asyncio.Future] = deque()

    def ticket(self) -> asyncio.Future:
        """A future that completes when it's this ticket's turn; call ``release()`` when done."""
        fut = asyncio.get_running_loop().create_future()
        if self.free and not self.waiting:
            self.free -= 1
            fut.set_result(None)
        else:
            self.waiting.append(fut)
        return fut

    def release(self) -> None:
        while self.waiting:
            fut = self.waiting.popleft()
            if not fut.done():  # skip waiters that were cancelled
                fut.set_result(None)
                return
        self.free += 1

    @asynccontextmanager
    async def slot(self, ticket: asyncio.Future | None = None):
        """Wait for ``ticket`` (or a new one) and hold the slot for the block."""
        ticket = ticket or self.ticket()
        try:
            await ticket
        except asyncio.CancelledError:
            if ticket.done() and not ticket.cancelled():
                self.release()  # granted just as we were cancelled: pass it on
            raise
        try:
            yield
        finally:
            self.release()


cache = FileIdCache(CACHE_FILE)
users = UserStore(USERS_DB)
downloads = DownloadQueue(MAX_CONCURRENT_DOWNLOADS)
track_locks: dict[str, asyncio.Lock] = {}


# --------------------------------------------------------------------------- #
# yt-dlp (blocking — always called through asyncio.to_thread)
# --------------------------------------------------------------------------- #


def search_tracks(query: str, count: int) -> list[Track]:
    """Search the catalogs and YouTube together (see search.py); tracks too long to send are dropped."""
    return [t for t in search_pipeline.search_tracks(query, count) if not (t.duration and t.duration > MAX_DURATION)]


def _reject_unsuitable(info: dict, *, incomplete: bool) -> str | None:
    if info.get("is_live"):
        return "live stream"
    duration = info.get("duration")
    if duration and duration > MAX_DURATION:
        return "too long"
    return None


def download_audio(url: str, workdir: str, meta: TrackMeta | None = None) -> Download:
    opts = {
        # SoundCloud offers 30-second "preview" formats for some tracks; never take those.
        "format": "bestaudio[format_id!*=preview]/best[format_id!*=preview]",
        "outtmpl": str(Path(workdir) / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "writethumbnail": True,
        "match_filter": _reject_unsuitable,
        "postprocessors": [
            # Tags and cover are written afterwards by metadata.enrich().
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"},
        ],
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as exc:
        raise Unavailable(str(exc)) from exc

    downloads = info.get("requested_downloads")
    if not downloads:
        if info.get("is_live"):
            raise TrackError("Live streams can't be downloaded.")
        raise TrackError(f"This track is longer than {fmt_duration(MAX_DURATION)}.")

    path = Path(downloads[0]["filepath"])
    if path.stat().st_size > TELEGRAM_UPLOAD_LIMIT:
        raise TrackError("The file is larger than Telegram's 50 MB limit for bots.")

    thumbnail = next(
        (Path(t["filepath"]) for t in info.get("thumbnails") or [] if t.get("filepath")),
        None,
    )
    tagged = enrich(path, info, thumbnail, Path(workdir), meta)
    return Download(
        path=path,
        title=tagged.title,
        performer=tagged.performer,
        duration=int(info["duration"]) if info.get("duration") else None,
        thumbnail=tagged.thumbnail,
        provider=tagged.provider,
        album=tagged.album,
        track_number=tagged.track_number,
        disc_number=tagged.disc_number,
    )


# --------------------------------------------------------------------------- #
# Fetching a track, with fallback to other uploads of the same song
# --------------------------------------------------------------------------- #


async def try_download(key: str, workdir: Path, meta: TrackMeta | None = None) -> Download:
    """Download one upload. Raises Unavailable if this upload can't be had."""
    resolved = resolve(key)
    if resolved is None:
        raise Unavailable(f"unknown source in {key}")
    source, track_id = resolved

    for attempt in (1, 2):
        # A fresh folder per attempt: enrich() uses fixed file names for covers.
        attempt_dir = tempfile.mkdtemp(dir=workdir)
        try:
            return await asyncio.to_thread(download_audio, source.track_url(track_id), attempt_dir, meta)
        except Unavailable as exc:
            # YouTube sometimes answers 403 for a moment; a second try usually works.
            if attempt == 1 and "403" in str(exc):
                log.info("Got 403 for %s, retrying once", key)
                continue
            log.info("%s unavailable: %s", key, str(exc)[:200])
            raise


async def candidate_uploads(
    artist: str,
    title: str,
    duration: int | None,
    exclude: set[str],
    first_avoid: str | None = None,
    loose: bool = False,
    only: str | None = None,
):
    """Yield matching uploads of a song, source by source (searching lazily).

    Sources go in priority order; ``first_avoid`` (the source that just failed) is moved to the end.
    With ``only`` (a source key such as "yt"), just that source is searched.
    """
    if only is not None:
        order = [SOURCES[only]]
    else:
        order = [s for s in SOURCES.values() if s.key != first_avoid] + [s for s in SOURCES.values() if s.key == first_avoid]
    for source in order:
        for track in await asyncio.to_thread(find_uploads, artist, title, duration, exclude, [source], 6, loose):
            yield track


def _basic_info(url: str) -> dict | None:
    """Title/uploader/duration without choosing a format (works for preview-only uploads). Blocking."""
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
            return ydl.extract_info(url, download=False, process=False)
    except yt_dlp.utils.DownloadError:
        return None  # e.g. DRM-protected: nothing to learn from it


async def describe(key: str) -> tuple[str, str, int | None] | None:
    """(artist, title, duration) of a track, for finding other uploads of the same song."""
    if track := known_track(key):
        info = {"title": track.title, "channel": track.artist, "duration": track.duration}
    elif (resolved := resolve(key)) and (raw := await asyncio.to_thread(_basic_info, resolved[0].track_url(resolved[1]))):
        info = {"title": raw.get("title"), "channel": raw.get("artist") or raw.get("uploader"), "duration": raw.get("duration")}
    else:
        return None
    artist, title = guess_artist_title(info)
    duration = info.get("duration")
    # A preview-only upload reports the 30-second clip's length, not the song's.
    duration = int(duration) if duration and duration > 31 else None
    return (artist, title, duration) if artist and title else None


async def download_matching(
    meta: TrackMeta, workdir: Path, taken: set[str] | None = None, name: tuple[str, str] | None = None
) -> Download | None:
    """Find an upload of a catalog track (YouTube, then SoundCloud) and download it, tagged with ``meta``.

    ``taken`` holds uploads already used (for other tracks of the same album) and is updated.
    With ``name`` (artist, title in the song's own language, D5), only YouTube is searched, under that name;
    the tags still come from ``meta`` (D4).
    """
    tried = 0
    artist, title = name or (meta.artist, meta.title)
    # Loose: same artist + same length also counts, for tracks listed under a translated title.
    async for upload in candidate_uploads(
        artist, title, meta.duration, exclude=set(), loose=True, only="yt" if name else None
    ):
        if taken is not None and upload.key in taken:
            continue
        if tried == MAX_ALTERNATIVES * 2:
            break
        tried += 1
        if taken is not None:
            taken.add(upload.key)
        try:
            download = await try_download(upload.key, workdir, meta)
        except Unavailable:
            continue
        log.info("Matched %s - %s to %s (%s: %s)", artist, title, upload.key, upload.source_name, upload.title)
        return download
    return None


async def fetch(key: str, workdir: Path, meta: TrackMeta | None = None) -> Download:
    """Download a track; if that upload is unavailable, download another upload of the same song.

    Catalog tracks (iTunes/Deezer results) have no upload of their own. They are tried in this order (D5):
    a YouTube search under the track's original name (if it has one), an upload the search already linked
    to the track, a strict catalog search (English name) on YouTube/SoundCloud, then (D2) ``NoAudioMatch``
    carrying a list of direct uploads, with nothing downloaded automatically. Tags are always the catalog's.
    """
    if is_catalog_key(key):
        tags = await asyncio.to_thread(catalog_meta, key)
        if tags is None:
            raise TrackError("I couldn't look this track up any more — search for it again.")
        tried: set[str] = set()
        original = await asyncio.to_thread(names.original_name, key, tags)
        if original:
            name = (original.artist, original.title)
            try:
                download = await download_matching(tags, workdir, taken=tried, name=name)
            except TrackError as exc:
                log.info("Original-name upload for %s can't be sent: %s", key, exc)
            else:
                if download:
                    log.info("Downloaded %s by its original name %s - %s", key, original.artist, original.title)
                    return download
        for up in search_pipeline.linked_uploads(key)[:MAX_ALTERNATIVES]:
            if up.key in tried:
                continue
            tried.add(up.key)
            try:
                download = await try_download(up.key, workdir, tags)
            except Unavailable:
                continue
            except TrackError as exc:
                log.info("Linked upload %s for %s can't be sent: %s", up.key, key, exc)
                continue
            log.info("Downloaded linked upload %s for %s", up.key, key)
            return download
        if download := await download_matching(tags, workdir, taken=tried):
            return download
        q = search_pipeline.origin_query(key) or parse_query(f"{tags.artist} {tags.title}")
        uploads = [
            u
            for u in await asyncio.to_thread(search_pipeline.direct_uploads, q, PAGE_SIZE, tried)
            if not (u.duration and u.duration > MAX_DURATION)
        ][:PAGE_SIZE]
        if uploads:
            raise NoAudioMatch(uploads, q.raw)
        raise TrackError("I couldn't find this track on YouTube or SoundCloud — try another result.")

    try:
        return await try_download(key, workdir, meta)
    except Unavailable:
        pass

    song = await describe(key)
    if song:
        artist, title, duration = song
        tried = 0
        async for alt in candidate_uploads(artist, title, duration, exclude={key}, first_avoid=key.partition(":")[0]):
            if tried == MAX_ALTERNATIVES:
                break
            tried += 1
            try:
                download = await try_download(alt.key, workdir, meta)
            except Unavailable:
                continue
            log.info("Used %s (%s: %s) instead of %s", alt.key, alt.source_name, alt.title, key)
            return download
    raise TrackError("I couldn't download this track or find another upload of it — try another result.")


# --------------------------------------------------------------------------- #
# Single track: download + upload, deduplicated per track
# --------------------------------------------------------------------------- #


async def get_file_id(bot, key: str, upload_chat_id: int) -> tuple[str, int | None]:
    """Return a Telegram file_id for the track (a Track.key), downloading and uploading it if needed.

    The second element is the id of the message created by the upload (in
    ``upload_chat_id``), or None when the file_id came from the cache.
    """
    if file_id := cache.get(key):
        return file_id, None

    lock = track_locks.setdefault(key, asyncio.Lock())
    try:
        async with lock:
            # Someone else may have finished the same track while we waited.
            if file_id := cache.get(key):
                return file_id, None
            return await _download_and_upload(bot, key, upload_chat_id)
    finally:
        # Waiters keep their reference to the lock and will find the track in the cache.
        track_locks.pop(key, None)


def audio_filename(track: Download) -> str:
    name = re.sub(r'[\\/:*?"<>|]', "_", f"{track.performer} - {track.title}".strip(" -"))
    return f"{name[:120]}.mp3"


async def _download_and_upload(bot, key: str, upload_chat_id: int) -> tuple[str, int]:
    async with downloads.slot():
        with tempfile.TemporaryDirectory(prefix="music-bot-") as workdir:
            track = await fetch(key, Path(workdir))
            with track.path.open("rb") as audio:
                message = await bot.send_audio(
                    chat_id=upload_chat_id,
                    audio=audio,
                    title=track.title,
                    performer=track.performer or None,
                    duration=track.duration,
                    thumbnail=track.thumbnail.read_bytes() if track.thumbnail else None,
                    filename=audio_filename(track),
                    write_timeout=300,
                    read_timeout=60,
                )

    # Cached under the picked key even if another upload was used, so a repeat is instant.
    cache.set(key, message.audio.file_id)
    log.info("Uploaded %s (%s - %s, tags from %s)", key, track.performer, track.title, track.provider)
    return message.audio.file_id, message.message_id


# --------------------------------------------------------------------------- #
# Albums and playlists: download everything, send in groups of 10 by track number
# --------------------------------------------------------------------------- #


@dataclass
class AlbumItem:
    label: str  # shown in the "not found" list
    position: int  # order in the album/playlist
    key: str | None = None  # playlist entry: a specific upload
    meta: TrackMeta | None = None  # catalog track: known tags, upload still to be found
    cache_key: str | None = None


@dataclass
class AlbumResult:
    item: AlbumItem
    download: Download | None = None
    file_id: str | None = None  # already on Telegram (from the cache)
    error: str | None = None


def cached_album_item(item: AlbumItem) -> AlbumResult | None:
    if item.cache_key and (file_id := cache.get(item.cache_key)):
        return AlbumResult(item, file_id=file_id)
    return None


async def fetch_album_item(item: AlbumItem, root: Path, taken: set[str], ticket: asyncio.Future) -> AlbumResult:
    """Download one album track once ``ticket`` (from ``downloads``) comes up."""
    async with downloads.slot(ticket):
        if cached := cached_album_item(item):  # another job sent it while we waited
            return cached
        workdir = Path(tempfile.mkdtemp(dir=root))
        try:
            if item.key:
                return AlbumResult(item, download=await fetch(item.key, workdir))
            # Catalog track: find a matching upload (YouTube first, then SoundCloud).
            download = await download_matching(item.meta, workdir, taken)
            return AlbumResult(item, download=download) if download else AlbumResult(item, error="not found")
        except TrackError as exc:
            return AlbumResult(item, error=str(exc))
        except Exception:
            log.exception("Album track %r failed", item.label)
            return AlbumResult(item, error="failed")


def album_order(results: list[AlbumResult], use_catalog: bool) -> list[AlbumResult]:
    """Sort by (disc, track) from the tags; for playlists only if all tracks share one album."""
    if use_catalog:
        return sorted(results, key=lambda r: ((r.item.meta.disc_number or 1), r.item.meta.track_number or 0))

    downloads = [r.download for r in results]
    same_album = (
        all(d is not None and d.album and d.track_number for d in downloads)
        and len({d.album for d in downloads}) == 1
    )
    if same_album:
        return sorted(results, key=lambda r: (r.download.disc_number or 1, r.download.track_number))
    return sorted(results, key=lambda r: r.item.position)


async def upload_single(bot, chat_id: int, d: Download) -> tuple[str, int]:
    """Upload one track on its own; returns (file_id, message_id)."""
    with d.path.open("rb") as audio:
        message = await bot.send_audio(
            chat_id=chat_id,
            audio=audio,
            title=d.title,
            performer=d.performer or None,
            duration=d.duration,
            thumbnail=d.thumbnail.read_bytes() if d.thumbnail else None,
            filename=audio_filename(d),
            disable_notification=True,
            write_timeout=300,
            read_timeout=60,
        )
    return message.audio.file_id, message.message_id


async def fit_group_upload(bot, chat_id: int, chunk: list["AlbumResult"]) -> list[int]:
    """Make a media group small enough to upload in one request.

    While the files still to upload add up to more than GROUP_UPLOAD_LIMIT, the largest is uploaded
    on its own first (to the cache chat, or else to this chat) and joins the group by file_id.
    Returns ids of messages in this chat to delete once the group has been sent.
    """
    pending = sorted((r for r in chunk if not r.file_id), key=lambda r: r.download.path.stat().st_size, reverse=True)
    total = sum(r.download.path.stat().st_size for r in pending)
    scratch = []
    for r in pending:
        if total <= GROUP_UPLOAD_LIMIT:
            break
        target = CACHE_CHAT_ID or chat_id
        r.file_id, message_id = await upload_single(bot, target, r.download)
        total -= r.download.path.stat().st_size
        if r.item.cache_key:
            cache.set(r.item.cache_key, r.file_id)
        if target == chat_id:
            scratch.append(message_id)
    return scratch


async def deliver_album(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, heading: str, items: list[AlbumItem], status
) -> tuple[int, int]:
    """Download and send the album; returns (tracks sent, tracks requested)."""
    total = len(items)
    done = 0
    last_edit = 0.0

    async def progress(force: bool = False) -> None:
        nonlocal last_edit
        if not force and time.monotonic() - last_edit < 2:
            return  # Telegram limits how often a message can be edited
        last_edit = time.monotonic()
        try:
            await status.edit_text(f"{heading}\n⏳ Downloading {done}/{total}…", parse_mode=ParseMode.HTML)
        except BadRequest:
            pass  # "message is not modified"

    async def run(item: AlbumItem, ticket: asyncio.Future | None) -> AlbumResult:
        nonlocal done
        result = cached_album_item(item) if ticket is None else None
        if result is None:
            result = await fetch_album_item(item, root, taken, ticket)
        done += 1
        await progress()
        return result

    taken: set[str] = set()  # uploads already used for a track of this album
    await progress(force=True)
    # Take the album's places in the download queue all at once (no await in between), in album
    # order, so the whole album is served before any request that came after it.
    tickets = [None if cached_album_item(item) else downloads.ticket() for item in items]
    with tempfile.TemporaryDirectory(prefix="music-bot-album-") as root_dir:
        root = Path(root_dir)
        results = await asyncio.gather(*(run(item, t) for item, t in zip(items, tickets)))

        ready = [r for r in results if r.download or r.file_id]
        failed = [r for r in results if not (r.download or r.file_id)]
        ordered = album_order(ready, use_catalog=any(r.item.meta for r in ready))

        await status.edit_text(f"{heading}\n📤 Sending {len(ordered)} tracks…", parse_mode=ParseMode.HTML)
        for start in range(0, len(ordered), MEDIA_GROUP_SIZE):
            chunk = ordered[start : start + MEDIA_GROUP_SIZE]
            scratch = await fit_group_upload(context.bot, chat_id, chunk)
            media = []
            for r in chunk:
                if r.file_id:
                    media.append(InputMediaAudio(media=r.file_id))
                    continue
                d = r.download
                media.append(
                    InputMediaAudio(
                        media=d.path.read_bytes(),
                        filename=audio_filename(d),
                        title=d.title,
                        performer=d.performer or None,
                        duration=d.duration,
                        thumbnail=d.thumbnail.read_bytes() if d.thumbnail else None,
                    )
                )
            messages = await context.bot.send_media_group(
                chat_id, media, write_timeout=600, read_timeout=120, connect_timeout=30
            )
            for r, message in zip(chunk, messages):
                if r.download and r.item.cache_key and message.audio:
                    cache.set(r.item.cache_key, message.audio.file_id)
            # Lone uploads that went to the user's chat only served to get file_ids.
            for message_id in scratch:
                try:
                    await context.bot.delete_message(chat_id, message_id)
                except TelegramError:
                    pass

    summary = f"{heading}\n✅ Sent {len(ordered)}/{total} tracks."
    if failed:
        summary += "\nNot found: " + ", ".join(html.escape(shorten(r.item.label, 40)) for r in failed)
    await status.edit_text(summary, parse_mode=ParseMode.HTML)
    return len(ordered), total


async def run_album_job(context: ContextTypes.DEFAULT_TYPE, chat_id: int, loader) -> tuple[int, int] | None:
    """Run one album/playlist download into ``chat_id``; ``loader`` returns (heading, items).

    Returns (tracks sent, tracks requested), or None if nothing was sent.
    Raises Forbidden if the user never started the bot (possible from inline mode).
    """
    if context.user_data.get("album_busy"):
        await context.bot.send_message(chat_id, "⏳ Wait for the current album to finish first.")
        return None

    context.user_data["album_busy"] = True
    try:
        status = await context.bot.send_message(chat_id, "💿 Loading the track list…")
        try:
            heading, items = await loader()
            if not items:
                await status.edit_text("😕 I couldn't find any tracks there.")
                return None
            sent, total = await deliver_album(context, chat_id, heading, items[:MAX_ALBUM_TRACKS], status)
        except Exception:
            log.exception("Album job failed")
            await status.edit_text("❌ Something went wrong while downloading this album.")
            return None
        if sent:
            users.add_downloads(chat_id, tracks=sent, albums=1)  # chat_id is the user's private chat
        return sent, total
    finally:
        context.user_data["album_busy"] = False


def album_heading(album: Album) -> str:
    heading = f"💿 <b>{html.escape(album.title)}</b> — {html.escape(album.artist)}"
    return heading + (f" ({album.year})" if album.year else "")


def catalog_album_items(album: Album, metas: list[TrackMeta]) -> list[AlbumItem]:
    return [
        AlbumItem(
            label=m.title,
            position=i,
            meta=m,
            # Keyed by album position, so the whole album re-sends from cache next time.
            cache_key=f"{album_cache_prefix(album.id)}:{m.disc_number or 1}-{m.track_number or i}",
        )
        for i, m in enumerate(metas)
    ]


def catalog_album_loader(album_id: str):
    async def load():
        album, metas = await asyncio.to_thread(album_tracks, album_id)
        return album_heading(album), catalog_album_items(album, metas)

    return load


def playlist_loader(url: str):
    async def load():
        title, tracks = await asyncio.to_thread(playlist_tracks, url, MAX_ALBUM_TRACKS)
        items = [
            AlbumItem(label=t.title or t.id, position=i, key=t.key, cache_key=t.key)
            for i, t in enumerate(tracks)
            if not (t.duration and t.duration > MAX_DURATION)
        ]
        return f"📃 <b>{html.escape(title)}</b>", items

    return load


# --------------------------------------------------------------------------- #
# Private-chat mode: search results (tracks or albums), paging, picks
# --------------------------------------------------------------------------- #


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    username = context.bot.username
    text = (
        "🎵 <b>Send me a song name</b> and I'll find it on YouTube (or SoundCloud) and send you the MP3.\n"
        "You can also paste a link to a track.\n\n"
        "💿 <b>Whole albums:</b> tap <i>Albums</i> under the results, use <code>/album name</code>, "
        "or paste a YouTube playlist / SoundCloud set link.\n\n"
        f"💬 <b>Works in any chat</b> — just type <code>@{username} song name</code> "
        "in the message field and pick a track."
    )
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔎 Try inline here", switch_inline_query_current_chat="")],
            [InlineKeyboardButton("📤 Use in another chat", switch_inline_query="")],
        ]
    )
    await update.effective_message.reply_html(text, reply_markup=keyboard)


def new_search(context: ContextTypes.DEFAULT_TYPE, query: str, mode: str) -> tuple[str, dict]:
    search = {
        "query": query,
        "mode": mode,
        "lists": {"tracks": {"items": [], "done": False}, "albums": {"items": [], "done": False}},
    }
    # Remember the search so the page and mode buttons can load more results later.
    searches = context.user_data.setdefault("searches", {})
    search_id = secrets.token_hex(4)
    searches[search_id] = search
    while len(searches) > 20:
        searches.pop(next(iter(searches)))
    return search_id, search


def search_failed_text(query: str) -> str:
    """Message for when every music service failed to answer (as opposed to finding nothing)."""
    return f"😕 Nothing found for <b>{html.escape(query)}</b> — the music services didn't answer. Try again in a minute."


async def open_search(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str, mode: str) -> None:
    status = await update.effective_message.reply_text("🔎 Searching…")
    search_id, search = new_search(context, query, mode)
    try:
        items, has_next = await load_page(search, 0)
    except SearchFailed:
        log.warning("Search for %r failed: services didn't answer", query, exc_info=True)
        await status.edit_text(search_failed_text(query), parse_mode=ParseMode.HTML)
        return
    except Exception:
        log.exception("Search failed for %r", query)
        await status.edit_text("⚠️ Search failed, please try again.")
        return
    await show_page(status, search_id, search, items, 0, has_next)


async def search_and_download(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str) -> None:
    """Download the best match right away; show the results list only when unsure or when that fails."""
    message = update.effective_message
    status = await message.reply_text("🔎 Searching…")
    search_id, search = new_search(context, query, "tracks")
    try:
        items, has_next = await load_page(search, 0)
    except SearchFailed:
        log.warning("Search for %r failed: services didn't answer", query, exc_info=True)
        await status.edit_text(search_failed_text(query), parse_mode=ParseMode.HTML)
        return
    except Exception:
        log.exception("Search failed for %r", query)
        await status.edit_text("⚠️ Search failed, please try again.")
        return

    if best := pick_confident(parse_query(query), items, PAGE_SIZE):
        label = f"{best.artist} - {best.title}" if best.artist else best.title
        log.info("Sure about %r: %s (%s)", query, best.key, label)
        await status.edit_text(f"🎯 <b>{html.escape(label)}</b>\n⏳ Downloading…", parse_mode=ParseMode.HTML)
        others = InlineKeyboardMarkup([[InlineKeyboardButton("🔎 Other results", callback_data=f"ls:{search_id}")]])
        user_id = update.effective_user.id
        if await deliver_to_chat(context, message.chat_id, user_id, best.key, label, message.message_id, status, others):
            return
        status = await message.reply_text("🔎 Here's everything I found:")
    await show_page(status, search_id, search, items, 0, has_next)


async def handle_other_results(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """'Other results' under an automatically picked track: post the full results list."""
    query = update.callback_query
    search_id = query.data.removeprefix("ls:")
    search = context.user_data.get("searches", {}).get(search_id)
    if search is None:
        await query.answer("This search has expired — send the name again.", show_alert=True)
        return
    search["mode"] = "tracks"
    try:
        items, has_next = await load_page(search, 0)
    except SearchFailed:
        log.warning("Other results failed for %r: services didn't answer", search["query"], exc_info=True)
        await query.answer("😕 The music services didn't answer, try again.")
        return
    except Exception:
        log.exception("Loading other results failed for %r", search["query"])
        await query.answer("⚠️ Couldn't load results, try again.")
        return
    await query.answer()
    status = await query.message.reply_text("🔎 Searching…")
    await show_page(status, search_id, search, items, 0, has_next)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    query = message.text.strip()

    awaiting = context.user_data.get("awaiting")
    if awaiting and users.is_admin(update.effective_user.id):
        if awaiting == "folder":
            await choose_folder(update, context, query)
            return
        if awaiting == "edit_value":
            await receive_edit_value(update, context, message.text)
            return
    if url := find_collection(query):
        await run_album_job(context, message.chat_id, playlist_loader(url))
        return
    if link := find_link(query):
        await deliver_to_chat(context, message.chat_id, update.effective_user.id, link.key, link.title, message.message_id)
        return
    await search_and_download(update, context, query)


async def handle_album_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip()
    if not query:
        await update.effective_message.reply_html("Usage: <code>/album artist album name</code>")
        return
    await open_search(update, context, query, "albums")


async def load_page(search: dict, page: int) -> tuple[list, bool]:
    """Return the items (tracks or albums, by the search's mode) on ``page`` and whether a next page exists."""
    mode = search["mode"]
    state = search["lists"][mode]
    fetcher, item_key = (search_tracks, lambda t: t.key) if mode == "tracks" else (search_albums, lambda a: a.id)

    # Fetch one page ahead so we know whether to show a "Next" button.
    wanted = min(page + 2, MAX_PAGES) * PAGE_SIZE
    if len(state["items"]) < wanted and not state["done"]:
        found = await asyncio.to_thread(fetcher, search["query"], wanted + 3)
        # Append instead of replacing so pages the user already saw don't shift.
        known = {item_key(i) for i in state["items"]}
        new = [i for i in found if item_key(i) not in known]
        state["items"].extend(new)
        state["done"] = not new

    items = state["items"]
    start = page * PAGE_SIZE
    has_next = len(items) > start + PAGE_SIZE and page + 1 < MAX_PAGES
    return items[start : start + PAGE_SIZE], has_next


def track_label(track: Track) -> str:
    # Catalog results: the artist tells same-named songs apart. Uploads: the platform they're on.
    middle = shorten(track.artist, 20) if is_catalog_key(track.key) and track.artist else track.source_name
    suffix = f" · {middle} · {fmt_duration(track.duration)}"
    return shorten(track.title, max(22, 52 - len(suffix))) + suffix


def album_label(album: Album) -> str:
    suffix = " · ".join(filter(None, [shorten(album.artist, 18), album.year, f"{album.track_count} tracks"]))
    return shorten(album.title, max(18, 52 - len(suffix) - 3)) + " · " + suffix


async def show_page(message, search_id: str, search: dict, items: list, page: int, has_next: bool) -> None:
    mode = search["mode"]
    if mode == "tracks":
        rows = [[InlineKeyboardButton(track_label(t), callback_data=f"dl:{t.key}")] for t in items]
    else:
        rows = [[InlineKeyboardButton(album_label(a), callback_data=f"al:{a.id}")] for a in items]

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"pg:{search_id}:{page - 1}"))
    if page > 0 or has_next:
        nav.append(InlineKeyboardButton(f"{page + 1}", callback_data="noop"))
    if has_next:
        nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"pg:{search_id}:{page + 1}"))
    if nav:
        rows.append(nav)
    other = "albums" if mode == "tracks" else "tracks"
    rows.append(
        [InlineKeyboardButton("💿 Albums" if other == "albums" else "🎵 Tracks", callback_data=f"md:{search_id}:{other}")]
    )

    query = html.escape(search["query"])
    if not items:
        text = f"😕 No {mode} found for <b>{query}</b>."
    elif mode == "tracks":
        text = f"🎧 Tracks for <b>{query}</b> (page {page + 1})\nTap a track to download it:"
    else:
        text = f"💿 Albums for <b>{query}</b> (page {page + 1})\nTap an album to download all of it:"
    await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))


async def handle_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    action, search_id, value = query.data.split(":")

    search = context.user_data.get("searches", {}).get(search_id)
    if search is None:
        await query.answer("This search has expired — send the name again.", show_alert=True)
        return

    page = 0
    if action == "md":
        search["mode"] = value
    else:
        page = int(value)

    # The button shows a spinner until answered, which covers the search time.
    try:
        items, has_next = await load_page(search, page)
    except SearchFailed:
        log.warning("Loading page %s failed for %r: services didn't answer", page, search["query"], exc_info=True)
        await query.answer("😕 The music services didn't answer, try again.")
        return
    except Exception:
        log.exception("Loading page %s failed for %r", page, search["query"])
        await query.answer("⚠️ Couldn't load results, try again.")
        return
    await query.answer()
    if not items and action == "pg":
        return
    await show_page(query.message, search_id, search, items, page, has_next)


async def handle_noop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()


async def handle_album_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer("💿 Downloading the album…")
    await run_album_job(context, query.message.chat_id, catalog_album_loader(query.data.removeprefix("al:")))


async def handle_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    key = query.data.removeprefix("dl:")

    label = next(
        (
            button.text.split(" · ", 1)[0]
            for row in query.message.reply_markup.inline_keyboard
            for button in row
            if button.callback_data == query.data
        ),
        "track",
    )
    await query.answer("⏳ Downloading…")
    await deliver_to_chat(context, query.message.chat_id, query.from_user.id, key, label, query.message.message_id)


async def deliver_to_chat(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_id: int,
    key: str,
    label: str,
    reply_to: int,
    status=None,
    audio_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """Send the track to the chat; returns whether the user got an answer to act on.

    A delivered track counts towards ``user_id``'s downloads.

    That is true when the audio was sent, or when the list of uploads replaced the status message.
    ``status`` reuses an existing progress message; ``audio_markup`` goes under the delivered audio
    (or, when no upload matches, its rows are kept under the list of uploads).
    """
    if status is None:
        status = await context.bot.send_message(
            chat_id,
            f"⏳ Downloading <b>{html.escape(label)}</b>…",
            parse_mode=ParseMode.HTML,
            reply_to_message_id=reply_to,
        )
    await context.bot.send_chat_action(chat_id, ChatAction.UPLOAD_VOICE)

    upload_chat = CACHE_CHAT_ID or chat_id
    try:
        file_id, uploaded_msg = await get_file_id(context.bot, key, upload_chat)
        if uploaded_msg and upload_chat == chat_id:
            # Uploaded straight into this chat, so it's already delivered.
            if audio_markup:
                await context.bot.edit_message_reply_markup(chat_id, uploaded_msg, reply_markup=audio_markup)
        else:
            await context.bot.send_audio(chat_id, file_id, reply_markup=audio_markup)
    except NoAudioMatch as exc:
        rows = [[InlineKeyboardButton(track_label(u), callback_data=f"dl:{u.key}")] for u in exc.uploads]
        if audio_markup:
            rows.extend(audio_markup.inline_keyboard)
        await status.edit_text(
            f"🤔 I couldn't match <b>{html.escape(label)}</b> to an upload for sure. Is it one of these? Tap one to download it:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return True
    except TrackError as exc:
        await status.edit_text(f"❌ {exc}")
        return False
    except Exception:
        log.exception("Failed to deliver %s", key)
        await status.edit_text("❌ Something went wrong while downloading this track.")
        return False

    users.add_downloads(user_id, tracks=1)
    await status.delete()
    return True


# --------------------------------------------------------------------------- #
# Inline mode: "@YourBot song name" in any chat
# --------------------------------------------------------------------------- #


def album_card(album: Album, metas: list[TrackMeta] | None, status: str) -> str:
    """Text of the message an inline album pick posts in the chat."""
    details = " · ".join(filter(None, [html.escape(album.artist), album.year, f"{album.track_count} tracks"]))
    text = f"💿 <b>{html.escape(album.title)}</b>\n{details}\n"
    if metas:
        lines = [f"{m.track_number or i + 1}. {html.escape(shorten(m.title, 45))}" for i, m in enumerate(metas)]
        text += "\n" + "\n".join(lines[:MAX_ALBUM_TRACKS]) + "\n"
    return f"{text}\n{status}"[:4000]


def album_card_extras(album: Album, bot_username: str) -> dict:
    return {
        "parse_mode": ParseMode.HTML,
        # Shows the cover as a big preview above the text.
        "link_preview_options": LinkPreviewOptions(
            url=album.cover_url, prefer_large_media=True, show_above_text=True, is_disabled=not album.cover_url
        ),
        # A keyboard is also what makes Telegram report inline_message_id for later edits.
        "reply_markup": InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"Open @{bot_username}", url=f"https://t.me/{bot_username}")]]
        ),
    }


def album_result(album: Album, bot_username: str) -> InlineQueryResultArticle:
    extras = album_card_extras(album, bot_username)
    return InlineQueryResultArticle(
        id=f"al:{album.id}",
        title=f"💿 {album.title}",
        description=" · ".join(filter(None, [album.artist, album.year, f"{album.track_count} tracks"])),
        thumbnail_url=album.cover_url.replace("1000x1000bb", "300x300bb") if album.cover_url else None,
        input_message_content=InputTextMessageContent(
            album_card(album, None, f"⏳ Sending the album to your chat with @{bot_username}…"),
            parse_mode=extras["parse_mode"],
            link_preview_options=extras["link_preview_options"],
        ),
        reply_markup=extras["reply_markup"],
    )


async def handle_chosen_album(context: ContextTypes.DEFAULT_TYPE, chosen) -> None:
    """An album was picked inline: fill in the card and send the tracks to the user's private chat."""
    inline_id = chosen.inline_message_id
    username = context.bot.username
    album_id = chosen.result_id.removeprefix("al:")

    try:
        album, metas = await asyncio.to_thread(album_tracks, album_id)
    except Exception:
        log.exception("Loading inline album %s failed", album_id)
        await context.bot.edit_message_text("❌ Couldn't load this album.", inline_message_id=inline_id)
        return

    async def update_card(status: str) -> None:
        try:
            await context.bot.edit_message_text(
                album_card(album, metas, status), inline_message_id=inline_id, **album_card_extras(album, username)
            )
        except BadRequest as exc:
            log.info("Album card not updated: %s", exc)

    if context.user_data.get("album_busy"):
        await update_card("⏳ Another album is still downloading — pick this one again when it's done.")
        return

    await update_card(f"⏳ Downloading… the tracks will arrive in your chat with @{username}.")

    async def load():
        return album_heading(album), catalog_album_items(album, metas)

    try:
        result = await run_album_job(context, chosen.from_user.id, load)
    except Forbidden:
        await update_card(f"⚠️ Open @{username}, press Start once, then pick the album again.")
        return
    if result is None:
        await update_card("❌ Couldn't download this album.")
        return
    sent, total = result
    await update_card(f"✅ Sent {sent}/{total} tracks to your chat with @{username}.")


# Playlist links picked inline, by a short token (inline result ids are limited to 64 bytes).
inline_playlists: dict[str, str] = {}


def open_bot_markup(bot_username: str) -> InlineKeyboardMarkup:
    # A keyboard is also what makes Telegram report inline_message_id for later edits.
    return InlineKeyboardMarkup([[InlineKeyboardButton(f"Open @{bot_username}", url=f"https://t.me/{bot_username}")]])


async def answer_link(inline_query, context: ContextTypes.DEFAULT_TYPE, link: Track) -> None:
    """A pasted track link: one result for that exact track."""
    source = SOURCES[link.source]
    info = await asyncio.to_thread(_basic_info, link.url)
    if not info or not info.get("id"):
        await inline_query.answer([], cache_time=10)
        return

    # SoundCloud links give "user/slug"; the numeric id keeps the result id short.
    key = f"{source.key}:{info['id']}" if source.key == "sc" else link.key
    if file_id := cache.get(key):
        await inline_query.answer([InlineQueryResultCachedAudio(id=key, audio_file_id=file_id)], cache_time=60)
        return

    duration = int(info["duration"]) if info.get("duration") else None
    track = Track(
        source=source.key,
        id=key.partition(":")[2],
        title=info.get("title") or "Unknown title",
        artist=info.get("artist") or info.get("channel") or info.get("uploader") or "",
        duration=duration,
        url=info.get("webpage_url") or link.url,
        thumbnail=(
            f"https://i.ytimg.com/vi/{info['id']}/mqdefault.jpg"
            if source.key == "yt"
            else next((t["url"] for t in reversed(info.get("thumbnails") or []) if t.get("url")), None)
        ),
    )
    remember([track])  # lets a failed download look for another upload of the same song
    if duration and duration > MAX_DURATION:
        await inline_query.answer([], cache_time=10)
        return
    await inline_query.answer([track_result(track)], cache_time=60)


async def answer_collection(inline_query, context: ContextTypes.DEFAULT_TYPE, url: str) -> None:
    """A pasted playlist/album/set link: one result that sends it all to the user's private chat."""
    username = context.bot.username
    try:
        title, tracks = await asyncio.to_thread(playlist_tracks, url, MAX_ALBUM_TRACKS)
    except Exception:
        log.exception("Inline playlist lookup failed for %s", url)
        await inline_query.answer([], cache_time=10)
        return
    if not tracks:
        await inline_query.answer([], cache_time=10)
        return

    token = hashlib.sha1(url.encode()).hexdigest()[:16]
    inline_playlists[token] = url
    card = f"📃 <b>{html.escape(title)}</b>\n{len(tracks)} tracks\n\n⏳ Sending it to your chat with @{username}…"
    result = InlineQueryResultArticle(
        id=f"pl:{token}",
        title=f"📃 {title}",
        description=f"{len(tracks)} tracks · sent to your chat with @{username}",
        input_message_content=InputTextMessageContent(card, parse_mode=ParseMode.HTML),
        reply_markup=open_bot_markup(username),
    )
    await inline_query.answer([result], cache_time=60)


async def handle_chosen_playlist(context: ContextTypes.DEFAULT_TYPE, chosen) -> None:
    inline_id = chosen.inline_message_id
    username = context.bot.username
    url = inline_playlists.get(chosen.result_id.removeprefix("pl:"))

    async def update_card(status: str) -> None:
        try:
            await context.bot.edit_message_text(
                f"📃 Playlist\n\n{status}", inline_message_id=inline_id, reply_markup=open_bot_markup(username)
            )
        except BadRequest as exc:
            log.info("Playlist card not updated: %s", exc)

    if url is None:
        await update_card("⌛ This link expired (the bot restarted) — paste it again.")
        return
    if context.user_data.get("album_busy"):
        await update_card("⏳ Another album is still downloading — pick this one again when it's done.")
        return
    try:
        result = await run_album_job(context, chosen.from_user.id, playlist_loader(url))
    except Forbidden:
        await update_card(f"⚠️ Open @{username}, press Start once, then pick the playlist again.")
        return
    if result is None:
        await update_card("❌ Couldn't download this playlist.")
        return
    sent, total = result
    await update_card(f"✅ Sent {sent}/{total} tracks to your chat with @{username}.")


def track_result(t: Track):
    """Inline result for one track: the audio itself if already uploaded, else a placeholder article."""
    if file_id := cache.get(t.key):
        # Already on Telegram's servers — send the audio right away.
        return InlineQueryResultCachedAudio(id=t.key, audio_file_id=file_id)
    return InlineQueryResultArticle(
        id=t.key,
        title=t.title,
        description=" · ".join(filter(None, [t.source_name, t.artist, fmt_duration(t.duration)])),
        thumbnail_url=t.thumbnail,
        input_message_content=InputTextMessageContent(
            f"⏳ Downloading <b>{html.escape(t.title)}</b>…", parse_mode=ParseMode.HTML
        ),
        # A keyboard is required for Telegram to report inline_message_id,
        # which we need to swap this placeholder for the audio later.
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"▶️ Open on {t.source_name}", url=t.url)]]),
    )


async def handle_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    inline_query = update.inline_query
    text = inline_query.query.strip()
    log.info("Inline query %r (offset %r) from %s", text, inline_query.offset, inline_query.from_user.id)
    if len(text) < 2:
        try:
            await inline_query.answer([], cache_time=5)
        except BadRequest:
            pass  # a stale query from before the bot started
        return

    try:
        if url := find_collection(text):
            await answer_collection(inline_query, context, url)
            return
        if link := find_link(text):
            await answer_link(inline_query, context, link)
            return
    except TelegramError as exc:
        log.error("Could not answer link query %r: %r", text, exc)
        return

    # Telegram asks for the next page (with an offset) as the user scrolls down.
    offset = int(inline_query.offset) if inline_query.offset.isdigit() else 0

    if offset == 0:
        # Telegram sends a query on every keystroke — only search once the user pauses.
        context.user_data["inline_query_id"] = inline_query.id
        await asyncio.sleep(INLINE_DEBOUNCE_SECONDS)
        if context.user_data.get("inline_query_id") != inline_query.id:
            log.info("Inline query %r skipped: user kept typing", text)
            return

    started = time.monotonic()
    # Albums go above the tracks on the first page only; both searches run in parallel.
    album_search = asyncio.to_thread(search_albums, text, INLINE_ALBUMS + 2) if offset == 0 else asyncio.sleep(0, [])
    found, albums_found = await asyncio.gather(
        asyncio.to_thread(search_tracks, text, offset + PAGE_SIZE + 3), album_search, return_exceptions=True
    )
    if isinstance(found, Exception):
        log.error("Inline track search failed for %r: %r", text, found)
        found = []
    if isinstance(albums_found, Exception):
        log.error("Inline album search failed for %r: %r", text, albums_found)
        albums_found = []
    search_seconds = time.monotonic() - started

    tracks = found[offset : offset + PAGE_SIZE]
    more = len(found) > offset + PAGE_SIZE and offset + PAGE_SIZE < MAX_PAGES * PAGE_SIZE
    next_offset = str(offset + PAGE_SIZE) if more else ""

    results = [album_result(a, context.bot.username) for a in albums_found[:INLINE_ALBUMS]]
    results.extend(track_result(t) for t in tracks)

    try:
        await inline_query.answer(results, cache_time=300, next_offset=next_offset)
    except TelegramError as exc:
        log.error(
            "Telegram rejected the answer to inline query %r (%d results, search took %.1fs): %r",
            text, len(results), search_seconds, exc,
        )
        return
    log.info("Answered inline query %r: %d results in %.1fs", text, len(results), search_seconds)


async def handle_chosen_inline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs after a user picks an inline result (needs /setinlinefeedback in BotFather)."""
    chosen = update.chosen_inline_result
    inline_message_id = chosen.inline_message_id
    log.info("Inline result %s chosen (inline_message_id=%s)", chosen.result_id, inline_message_id)
    if not inline_message_id:
        # A cached audio was sent — nothing left to do but count it.
        if not chosen.result_id.startswith(("al:", "pl:")):
            users.add_downloads(chosen.from_user.id, tracks=1)
        return
    if chosen.result_id.startswith("al:"):
        await handle_chosen_album(context, chosen)
        return
    if chosen.result_id.startswith("pl:"):
        await handle_chosen_playlist(context, chosen)
        return

    key = chosen.result_id
    upload_chat = CACHE_CHAT_ID or chosen.from_user.id
    try:
        file_id, uploaded_msg = await get_file_id(context.bot, key, upload_chat)
        await context.bot.edit_message_media(
            inline_message_id=inline_message_id, media=InputMediaAudio(media=file_id)
        )
        users.add_downloads(chosen.from_user.id, tracks=1)
    except Forbidden:
        await context.bot.edit_message_text(
            f"⚠️ Open @{context.bot.username} and press Start once, then try again.",
            inline_message_id=inline_message_id,
        )
        return
    except NoAudioMatch as exc:
        try:
            await context.bot.edit_message_text(
                "❌ I couldn't match this track to an upload for sure. Tap below to see the uploads I found.",
                inline_message_id=inline_message_id,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🔎 Show uploads", switch_inline_query_current_chat=exc.query[:256])]]
                ),
            )
        except TelegramError:
            log.warning("Couldn't show the uploads button for %s", key, exc_info=True)
        return
    except TrackError as exc:
        await context.bot.edit_message_text(f"❌ {exc}", inline_message_id=inline_message_id)
        return
    except Exception:
        log.exception("Inline delivery failed for %s", key)
        await context.bot.edit_message_text(
            "❌ Something went wrong while downloading this track.", inline_message_id=inline_message_id
        )
        return

    # Without a cache chat the file was uploaded to the user's DM just to get a
    # file_id — tidy it up now that it's in the target chat.
    if uploaded_msg and not CACHE_CHAT_ID:
        try:
            await context.bot.delete_message(upload_chat, uploaded_msg)
        except TelegramError:
            pass


# --------------------------------------------------------------------------- #
# Users and admin commands
# --------------------------------------------------------------------------- #


async def track_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every other handler: keeps each user's row and username current."""
    if user := update.effective_user:
        users.touch(user.id, user.username)


def admin_only(handler):
    """Admin commands: non-admins get no response at all; the attempt is logged."""

    @wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        if user is None or not users.is_admin(user.id):
            if callback := getattr(update, "callback_query", None):
                text = f"button {callback.data}"
            else:
                text = update.effective_message.text if update.effective_message else None
            log.warning(
                "Non-admin %s (@%s) tried admin command: %r",
                user.id if user else None, user.username if user else None, text,
            )
            return
        await handler(update, context)

    return wrapper


@admin_only
async def handle_grand(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/grand <id> <role>: set a user's role."""
    args = context.args or []
    if len(args) != 2 or not args[0].lstrip("-").isdigit() or args[1].lower() not in ROLES:
        await update.effective_message.reply_html(
            f"Usage: <code>/grand &lt;user id&gt; &lt;{'|'.join(ROLES)}&gt;</code>"
        )
        return
    user_id, role = int(args[0]), args[1].lower()
    users.set_role(user_id, role)
    log.info("Admin %s set %s's role to %s", update.effective_user.id, user_id, role)
    await update.effective_message.reply_text(f"✅ {user_id} is now {role}.")


# --------------------------------------------------------------------------- #
# Library upload (admins): /folder, /add, files, /save into MUSIC_BASE_DIR
# --------------------------------------------------------------------------- #

TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024  # getFile refuses bigger files on the cloud Bot API


@dataclass
class BatchFile:
    file_id: str
    name: str
    size: int


@dataclass
class Conflict:
    batch: str  # staging folder name, shared by the files of one /save
    staged: Path
    target: Path
    message: object = None  # the "already exists" message, edited once decided


@admin_only
async def handle_folder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/folder: list the library folders; the next text message chooses (or creates) one."""
    message = update.effective_message
    base = library.MUSIC_BASE_DIR
    try:
        folders = await asyncio.to_thread(library.list_folders, base)
    except OSError as exc:
        await message.reply_text(f"❌ Can't read the library folder {base}: {exc}")
        return
    context.user_data["awaiting"] = "folder"
    current = users.folder(update.effective_user.id)
    lines = [f"📁 Current folder: <b>{html.escape(current)}</b>" if current else "📁 No folder chosen yet."]
    if folders:
        lines.append("Folders: " + ", ".join(html.escape(f) for f in folders))
    lines.append("Send a folder name (a new name creates the folder):")
    markup = (
        ReplyKeyboardMarkup([folders[i : i + 2] for i in range(0, len(folders), 2)], one_time_keyboard=True, resize_keyboard=True)
        if folders
        else None
    )
    await message.reply_html("\n".join(lines), reply_markup=markup)


async def choose_folder(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """The reply to /folder: remember the folder, creating it if needed."""
    message = update.effective_message
    name = library.valid_folder_name(text)
    if name is None:
        await message.reply_text("❌ Invalid folder name. Use a plain name without / \\ or a leading dot. Try again:")
        return
    path = library.MUSIC_BASE_DIR / name
    existed = path.is_dir()
    try:
        await asyncio.to_thread(path.mkdir, exist_ok=True)
    except OSError as exc:
        await message.reply_text(f"❌ Couldn't create {path}: {exc}")
        return
    context.user_data.pop("awaiting", None)
    users.set_folder(update.effective_user.id, name)
    log.info("User %s chose library folder %r", update.effective_user.id, name)
    await message.reply_html(
        f"📁 Folder: <b>{html.escape(name)}</b> ({'existing' if existed else 'created'})",
        reply_markup=ReplyKeyboardRemove(),
    )


@admin_only
async def handle_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/add: start a new batch of music files to save with /save."""
    context.user_data.pop("awaiting", None)
    old = context.user_data.get("batch")
    context.user_data["batch"] = {"files": [], "status": None, "lock": asyncio.Lock()}
    folder = users.folder(update.effective_user.id)
    lines = ["📥 Send me music files, then /save."]
    if old and old["files"]:
        lines.append(f"(The previous {len(old['files'])} unsaved files were dropped.)")
    if folder:
        lines.append(f"They'll go to <b>{html.escape(folder)}</b>.")
    else:
        lines.append("⚠️ No folder chosen yet — use /folder before /save.")
    await update.effective_message.reply_html("\n".join(lines))


async def handle_batch_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A file or photo in private chat: a cover for the tag editor, or a music file after /add.

    Ignored unless the user is an admin waiting for a cover or with an open batch.
    """
    user = update.effective_user
    if user is None or not users.is_admin(user.id):
        return
    if context.user_data.get("awaiting") == "edit_cover":
        await receive_edit_cover(update, context)
        return
    batch = context.user_data.get("batch")
    message = update.effective_message
    file = message.audio or message.document
    if batch is None or file is None:
        return
    mime = file.mime_type or ""
    name = file.file_name or f"{file.file_unique_id}{mimetypes.guess_extension(mime) or ''}"
    if message.document and not (mime.startswith("audio/") or Path(name).suffix.lower() in library.AUDIO_EXTENSIONS):
        await message.reply_text(f"❌ {name} doesn't look like a music file, skipped.")
        return
    if (file.file_size or 0) > TELEGRAM_DOWNLOAD_LIMIT:
        await message.reply_text(f"❌ {name} is over 20 MB — Telegram doesn't let bots download files that big.")
        return
    batch["files"].append(BatchFile(file.file_id, name, file.file_size or 0))

    async with batch["lock"]:  # files sent together arrive at once; keep a single status message
        text = f"📥 Got {len(batch['files'])} file(s). Send more or /save."
        try:
            if batch["status"] is None:
                batch["status"] = await message.reply_text(text)
            else:
                await batch["status"].edit_text(text)
        except TelegramError:
            pass  # "not modified" or flood control; /save reports the real count


def _file_one(staged: Path, original_name: str, base: Path, folder: str) -> tuple[str, Path | str]:
    """Blocking: tag-read and move one staged file. Returns (saved|exists, target) or (failed, reason)."""
    try:
        target = library.target_path(base, folder, library.read_tags(staged), original_name)
    except library.NotAudio:
        return "failed", "not a music file"
    except ValueError as exc:
        return "failed", str(exc)
    try:
        return ("saved" if library.place(staged, target, overwrite=False) else "exists"), target
    except OSError as exc:
        return "failed", str(exc)


def _cleanup_staging(context: ContextTypes.DEFAULT_TYPE, batch_id: str, staging_root: Path) -> None:
    if not any(c.batch == batch_id for c in context.user_data.get("conflicts", {}).values()):
        shutil.rmtree(staging_root / batch_id, ignore_errors=True)


def _relative(path: Path) -> str:
    try:
        return str(path.relative_to(library.MUSIC_BASE_DIR))
    except ValueError:
        return str(path)


@admin_only
async def handle_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/save: file every music file of the batch into <base>/<folder>/<artist>/(<year>) <album>/."""
    message = update.effective_message
    context.user_data.pop("awaiting", None)
    folder = users.folder(update.effective_user.id)
    batch = context.user_data.get("batch")
    if not folder:
        await message.reply_text("⚠️ Choose a folder first with /folder.")
        return
    if not batch or not batch["files"]:
        await message.reply_text("Nothing to save — use /add and send music files first.")
        return
    context.user_data.pop("batch")
    files: list[BatchFile] = batch["files"]
    status = await message.reply_text(f"💾 Saving {len(files)} file(s)…")

    base = library.MUSIC_BASE_DIR
    staging = Path(tempfile.mkdtemp(prefix="music-bot-save-"))
    batch_id = staging.name
    saved: list[Path] = []
    failed: list[str] = []
    conflicts: list[Conflict] = []
    for i, f in enumerate(files):
        staged = staging / f"{i}{Path(f.name).suffix.lower()}"
        try:
            await (await context.bot.get_file(f.file_id)).download_to_drive(staged)
        except TelegramError as exc:
            failed.append(f"{f.name}: download failed ({exc})")
            continue
        outcome, detail = await asyncio.to_thread(_file_one, staged, f.name, base, folder)
        if outcome == "saved":
            saved.append(detail)
        elif outcome == "exists":
            conflicts.append(Conflict(batch_id, staged, detail))
        else:
            failed.append(f"{f.name}: {detail}")
    log.info("User %s saved %d/%d files to %r", update.effective_user.id, len(saved), len(files), folder)

    lines = [f"✅ Saved {len(saved)}/{len(files)} to <b>{html.escape(folder)}</b>"]
    lines += [f"• {html.escape(_relative(p))}" for p in saved]
    if failed:
        lines.append("❌ Not saved:")
        lines += [f"• {html.escape(x)}" for x in failed]
    if conflicts:
        lines.append(f"⚠️ {len(conflicts)} already exist — choose below.")
    text = ""
    for line in lines:  # whole lines only, so no HTML tag or entity is cut
        if len(text) + len(line) > 3900:
            text += "\n…"
            break
        text += ("\n" if text else "") + line
    await status.edit_text(text, parse_mode=ParseMode.HTML)

    pending = context.user_data.setdefault("conflicts", {})
    staging_root = staging.parent
    for c in conflicts:
        token = secrets.token_hex(4)
        pending[token] = c
        c.message = await message.reply_html(
            f"⚠️ Already exists: <code>{html.escape(_relative(c.target))}</code>",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Overwrite", callback_data=f"lib:ow:{token}"),
                  InlineKeyboardButton("Skip", callback_data=f"lib:sk:{token}")]]
            ),
        )
    if len(conflicts) > 1:
        await message.reply_text(
            f"{len(conflicts)} files already exist:",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Overwrite all", callback_data=f"lib:owall:{batch_id}"),
                  InlineKeyboardButton("Skip all", callback_data=f"lib:skall:{batch_id}")]]
            ),
        )
    _cleanup_staging(context, batch_id, staging_root)


@admin_only
async def handle_conflict(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Overwrite/Skip buttons for files /save found already in the library."""
    query = update.callback_query
    _, action, ref = query.data.split(":", 2)
    pending: dict[str, Conflict] = context.user_data.get("conflicts", {})
    tokens = [t for t, c in pending.items() if c.batch == ref] if action.endswith("all") else [ref]
    tokens = [t for t in tokens if t in pending]
    if not tokens:
        await query.answer("Already handled or expired.")
        await query.edit_message_reply_markup(None)
        return
    await query.answer()
    overwrite = action.startswith("ow")
    done = 0
    for token in tokens:
        c = pending.pop(token)
        rel = html.escape(_relative(c.target))
        try:
            if overwrite:
                await asyncio.to_thread(library.place, c.staged, c.target, True)
                text = f"♻️ Overwritten: <code>{rel}</code>"
            else:
                c.staged.unlink(missing_ok=True)
                text = f"⏭ Skipped: <code>{rel}</code>"
            done += 1
        except OSError as exc:
            text = f"❌ Couldn't overwrite <code>{rel}</code>: {html.escape(str(exc))}"
        if not action.endswith("all"):
            await query.edit_message_text(text, parse_mode=ParseMode.HTML)
        elif c.message is not None:
            try:
                await c.message.edit_text(text, parse_mode=ParseMode.HTML)
            except TelegramError:
                pass
        _cleanup_staging(context, c.batch, c.staged.parent.parent)
    if action.endswith("all"):
        verb = "Overwritten" if overwrite else "Skipped"
        await query.edit_message_text(f"{verb} {done}/{len(tokens)} files.")


# --------------------------------------------------------------------------- #
# Tag editor (admins): /edit browses <folder>/<artist>/<album>/<song> and edits tags
# --------------------------------------------------------------------------- #

EDIT_FIELDS = {
    "title": "Title",
    "artist": "Artist",
    "albumartist": "Album artist",
    "album": "Album",
    "date": "Year",
    "tracknumber": "Track №",
    "genre": "Genre",
    "cover": "🖼 Cover",
}
SONG_ONLY_FIELDS = {"title", "tracknumber"}
EDIT_SCOPES = {"song": "This song", "album": "Whole album", "artist": "All by artist"}
EDIT_PAGE_SIZE = 10
COVER_HINT = (
    "Send your own cover: a square JPEG or PNG, at least 1000×1000 px. "
    "Send it as a file to avoid Telegram's compression (a photo works too)."
)


def _edit_root(user_id: int) -> Path | None:
    folder = users.folder(user_id)
    return library.MUSIC_BASE_DIR / folder if folder else None


def _close_button() -> InlineKeyboardButton:
    return InlineKeyboardButton("✖️ Close", callback_data="ed:x")


def _render_edit(state: dict) -> tuple[str, InlineKeyboardMarkup]:
    """Blocking: the editor message for the current level (re-reads the folders)."""
    root: Path = state["root"]
    # A folder may have moved away under us (edits, other admins): fall back to the nearest level that exists.
    if state["level"] == "song" and not (state["song"] and state["song"].is_file()):
        state["level"] = "songs"
    if state["level"] == "songs" and not (state["album"] and state["album"].is_dir()):
        state["level"] = "albums"
    if state["level"] == "albums" and not (state["artist"] and state["artist"].is_dir()):
        state["level"] = "artists"

    level = state["level"]
    if level == "song":
        song: Path = state["song"]
        tags = library.read_all(song)
        lines = [f"🎵 <b>{html.escape(song.name)}</b>", f"<code>{html.escape(str(song.relative_to(root)))}</code>", ""]
        for key, label in EDIT_FIELDS.items():
            if key == "cover":
                lines.append(f"{label}: {'yes' if tags['has_cover'] else '—'}")
            else:
                lines.append(f"{label}: {html.escape(tags[key]) if tags[key] else '—'}")
        lines += ["", "Pick a field to edit:"]
        buttons = [InlineKeyboardButton(label, callback_data=f"ed:f:{key}") for key, label in EDIT_FIELDS.items()]
        rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
        rows.append([InlineKeyboardButton("⬆️ Back", callback_data="ed:u"), _close_button()])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    if level == "artists":
        items, heading = library.list_dirs(root), f"📁 <b>{html.escape(root.name)}</b> — choose an artist:"
    elif level == "albums":
        items, heading = library.list_dirs(state["artist"]), f"🎤 <b>{html.escape(state['artist'].name)}</b> — choose an album:"
    else:
        items, heading = library.list_audio(state["album"]), f"💿 <b>{html.escape(state['album'].name)}</b> — choose a song:"
    state["items"] = items
    pages = max(1, -(-len(items) // EDIT_PAGE_SIZE))
    page = state["page"] = min(state["page"], pages - 1)
    start = page * EDIT_PAGE_SIZE
    rows = [
        [InlineKeyboardButton(shorten(p.name, 60), callback_data=f"ed:o:{start + i}")]
        for i, p in enumerate(items[start : start + EDIT_PAGE_SIZE])
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"ed:p:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"ed:p:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append(([InlineKeyboardButton("⬆️ Back", callback_data="ed:u")] if level != "artists" else []) + [_close_button()])
    text = heading if items else heading + "\n\n(empty)"
    return text, InlineKeyboardMarkup(rows)


async def _show_edit(state: dict, message=None) -> None:
    """Show the editor in ``message`` (edited) or, without one, as a new message that becomes the editor."""
    text, markup = await asyncio.to_thread(_render_edit, state)
    if message is None:
        state["msg"] = await state["chat"].reply_html(text, reply_markup=markup)
        return
    try:
        await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except BadRequest as exc:
        if "not modified" not in str(exc):
            raise


async def _new_editor_message(state: dict, message, text: str, markup: InlineKeyboardMarkup) -> None:
    """Move the editor to a new message below the user's reply, removing the old message's buttons."""
    old = state.get("msg")
    if old is not None:
        try:
            await old.edit_reply_markup(None)
        except TelegramError:
            pass
    state["msg"] = await message.reply_html(text, reply_markup=markup)


@admin_only
async def handle_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/edit: browse the chosen library folder and edit tags."""
    message = update.effective_message
    context.user_data.pop("awaiting", None)
    root = _edit_root(update.effective_user.id)
    if root is None:
        await message.reply_text("⚠️ Choose a folder first with /folder.")
        return
    if not root.is_dir():
        await message.reply_text(f"❌ The folder {root} doesn't exist — choose another with /folder.")
        return
    state = {
        "root": root, "folder": root.name, "chat": message, "level": "artists", "page": 0,
        "artist": None, "album": None, "song": None, "items": [], "field": None, "value": None, "covers": [],
    }
    context.user_data["edit"] = state
    await _show_edit(state)


def _scope_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=f"ed:s:{key}") for key, label in EDIT_SCOPES.items()],
         [InlineKeyboardButton("↩️ Back", callback_data="ed:b")]]
    )


def _describe_value(field: str, value) -> str:
    if field == "cover":
        return "the new cover"
    return f"<b>{html.escape(value)}</b>" if value is not None else "<i>(cleared)</i>"


def check_edit_value(field: str, text: str) -> tuple[bool, str | None]:
    """(ok, value) for a typed value; value None clears the tag."""
    text = text.strip()
    if text == "-":
        return field != "title", None
    if not text or len(text) > 200:
        return False, None
    if field == "date" and not re.fullmatch(r"\d{4}", text):
        return False, None
    if field == "tracknumber":
        match = re.fullmatch(r"(\d{1,3})(?:/(\d{1,3}))?", text)
        if not match or int(match.group(1)) == 0:
            return False, None
    return True, text


async def receive_edit_value(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """The admin typed a new value for the field picked in the editor."""
    state = context.user_data.get("edit")
    message = update.effective_message
    if not state or not state.get("field"):
        context.user_data.pop("awaiting", None)
        return
    field = state["field"]
    ok, value = check_edit_value(field, text)
    if not ok:
        hints = {"date": "a 4-digit year", "tracknumber": "a track number like 3 or 3/12", "title": "a non-empty title"}
        await message.reply_text(f"❌ Send {hints.get(field, 'a value up to 200 characters')}, or - to clear it. Try again:")
        return
    context.user_data.pop("awaiting", None)
    state["value"] = value
    if field in SONG_ONLY_FIELDS:
        await apply_edit(context, state, "song", message)
        return
    await _new_editor_message(
        state, message, f"Set {EDIT_FIELDS[field]} to {_describe_value(field, value)} for:", _scope_markup()
    )


async def receive_edit_cover(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The admin sent their own cover image."""
    state = context.user_data.get("edit")
    message = update.effective_message
    if not state:
        context.user_data.pop("awaiting", None)
        return
    if message.photo:
        file = message.photo[-1]  # the largest size
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        file = message.document
    else:
        await message.reply_text("❌ That isn't an image. " + COVER_HINT)
        return
    if (file.file_size or 0) > TELEGRAM_DOWNLOAD_LIMIT:
        await message.reply_text("❌ That image is over 20 MB. " + COVER_HINT)
        return
    with tempfile.TemporaryDirectory(prefix="music-bot-cover-") as tmp:
        src = Path(tmp) / "src"
        await (await context.bot.get_file(file.file_id)).download_to_drive(src)
        jpeg = await asyncio.to_thread(_square_cover, src.read_bytes())
    if jpeg is None:
        await message.reply_text("❌ I couldn't read that image. " + COVER_HINT)
        return
    context.user_data.pop("awaiting", None)
    state["value"] = jpeg
    await _new_editor_message(state, message, "Use this cover for:", _scope_markup())


def _square_cover(data: bytes) -> bytes | None:
    """Blocking: center-crop to a square JPEG of at most 1000 px, as downloaded covers are."""
    with tempfile.TemporaryDirectory(prefix="music-bot-cover-") as tmp:
        src, dst = Path(tmp) / "src", Path(tmp) / "cover.jpg"
        src.write_bytes(data)
        return dst.read_bytes() if _ffmpeg_square(src, dst, 1000, 2) else None


@dataclass
class EditResult:
    changed: int
    total: int
    moved: dict
    clashes: list
    removed: list
    kept: list
    failed: list


def _edit_files(state: dict, scope: str) -> list[Path]:
    song: Path = state["song"]
    if scope == "album":
        return library.list_audio(song.parent)
    if scope == "artist":
        return library.list_audio(state["artist"], recursive=True)
    return [song]


def _apply_edit_blocking(files: list[Path], field: str, value, root: Path, scope: str) -> EditResult:
    changed, failed = 0, []
    for f in files:
        try:
            if field == "cover":
                library.embed_cover(f, value)
            else:
                library.write_tags(f, {field: value})
            changed += 1
        except (library.NotAudio, ValueError, OSError, mutagen.MutagenError) as exc:
            failed.append(f"{f.name}: {exc}")
    if field == "cover" and scope != "song":
        for album_dir in {f.parent for f in files}:
            try:
                library.save_folder_cover(album_dir, value)
            except OSError as exc:
                failed.append(f"{album_dir.name}/cover.jpg: {exc}")

    moved: dict[Path, Path] = {}
    clashes: list[library.Clash] = []
    if field != "cover":
        for f in files:
            try:
                result = library.relocate(f, root.parent, root.name)
            except (library.NotAudio, ValueError, OSError) as exc:
                failed.append(f"{f.name}: not moved ({exc})")
                continue
            if isinstance(result, library.Clash):
                clashes.append(result)
            elif result is not None:
                moved[f] = result
    removed, kept = library.tidy([old.parent for old in moved], root, _homes(moved))
    return EditResult(changed, len(files), moved, clashes, removed, kept, failed)


def _homes(moved: dict[Path, Path]) -> dict[Path, Path]:
    """Old folder -> new folder, for folders whose moved tracks all went to the same place."""
    targets: dict[Path, set[Path]] = {}
    for old, new in moved.items():
        targets.setdefault(old.parent, set()).add(new.parent)
    return {old: next(iter(new)) for old, new in targets.items() if len(new) == 1}


def _follow(state: dict, moved: dict[Path, Path]) -> None:
    """Point the editor at the song's new place after it moved."""
    song = state["song"] = moved.get(state["song"], state["song"])
    root: Path = state["root"]
    rel = song.relative_to(root).parts if song.is_relative_to(root) else ()
    if len(rel) >= 3:
        state["artist"], state["album"] = root / rel[0], root / rel[0] / rel[1]


async def apply_edit(context: ContextTypes.DEFAULT_TYPE, state: dict, scope: str, message) -> None:
    field, value = state["field"], state["value"]
    files = await asyncio.to_thread(_edit_files, state, scope)
    result = await asyncio.to_thread(_apply_edit_blocking, files, field, value, state["root"], scope)
    log.info(
        "Tag edit by %s: %s=%r on %d files (%s), moved %d, clashes %d",
        message.chat_id, field, "<image>" if field == "cover" else value, len(files), scope,
        len(result.moved), len(result.clashes),
    )
    root: Path = state["root"]
    lines = [f"✅ {EDIT_FIELDS[field]} set to {_describe_value(field, value)} on {result.changed}/{result.total} songs."]
    if result.moved:
        lines.append(f"📦 Moved {len(result.moved)} files.")
    if result.removed:
        lines.append("🧹 Removed empty folders: " + ", ".join(html.escape(str(p.relative_to(root))) for p in result.removed))
    if result.kept:
        lines.append("📂 Kept (other files inside): " + ", ".join(html.escape(str(p.relative_to(root))) for p in result.kept))
    if result.failed:
        lines.append("❌ Problems:")
        lines += [f"• {html.escape(x)}" for x in result.failed[:20]]
    if result.clashes:
        lines.append(f"⚠️ {len(result.clashes)} files couldn't move — another file is already there. Choose below.")
    await message.reply_html("\n".join(lines))

    clashes = context.user_data.setdefault("edit_clashes", {})
    for clash in result.clashes:
        token = secrets.token_hex(4)
        clashes[token] = clash
        await message.reply_html(
            f"⚠️ <code>{html.escape(str(clash.source.relative_to(root)))}</code> should move to "
            f"<code>{html.escape(str(clash.target.relative_to(root)))}</code>, which already exists.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Overwrite", callback_data=f"ed:cl:ow:{token}"),
                  InlineKeyboardButton("Keep here", callback_data=f"ed:cl:kp:{token}")]]
            ),
        )

    _follow(state, result.moved)
    state["field"] = state["value"] = None
    state["covers"] = []
    state["level"] = "song"
    old = state.get("msg")
    if old is not None:
        try:
            await old.edit_reply_markup(None)
        except TelegramError:
            pass
    state["chat"] = message
    await _show_edit(state)


async def _pick_field(query, context: ContextTypes.DEFAULT_TYPE, state: dict, field: str) -> None:
    state["field"], state["value"] = field, None
    back = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Back", callback_data="ed:b")]])
    if field != "cover":
        current = (await asyncio.to_thread(library.read_all, state["song"]))[field]
        context.user_data["awaiting"] = "edit_value"
        await query.answer()
        await query.edit_message_text(
            f"Send the new <b>{EDIT_FIELDS[field]}</b> (now: {html.escape(current) if current else '—'}).\n"
            + ("" if field == "title" else "Send - to clear it."),
            parse_mode=ParseMode.HTML,
            reply_markup=back,
        )
        return

    await query.answer("🔎 Looking for covers…")
    await query.edit_message_text("🔎 Looking for covers…")
    tags = await asyncio.to_thread(library.read_all, state["song"])
    found = await asyncio.to_thread(covers.find_covers, tags["albumartist"] or tags["artist"], tags["album"])
    state["covers"] = found
    context.user_data["awaiting"] = "edit_cover"
    if found:
        media = [InputMediaPhoto(c.data, caption=f"{i + 1} · {c.source}") for i, c in enumerate(found)]
        try:
            await query.message.reply_media_group(media)
        except TelegramError:
            log.warning("Couldn't send cover candidates", exc_info=True)
        numbers = [InlineKeyboardButton(str(i + 1), callback_data=f"ed:c:{i}") for i in range(len(found))]
        rows = [numbers[i : i + 4] for i in range(0, len(numbers), 4)]
        rows.append([InlineKeyboardButton("↩️ Back", callback_data="ed:b")])
        text = "Pick a cover above.\n\n" + COVER_HINT
        await _new_editor_message(state, query.message, text, InlineKeyboardMarkup(rows))
    else:
        await query.edit_message_text("😕 No covers found.\n\n" + COVER_HINT, reply_markup=back)


@admin_only
async def handle_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    parts = query.data.split(":")
    action = parts[1]

    if action == "cl":
        await _resolve_edit_clash(query, context, parts[2], parts[3])
        return

    state = context.user_data.get("edit")
    if state is None:
        await query.answer("This editor has expired — send /edit again.", show_alert=True)
        await query.edit_message_reply_markup(None)
        return
    if action == "x":
        context.user_data.pop("edit", None)
        if context.user_data.get("awaiting", "").startswith("edit"):
            context.user_data.pop("awaiting")
        await query.answer()
        await query.edit_message_text("✏️ Editor closed.")
        return

    state["msg"] = query.message
    if action == "o":
        index = int(parts[2])
        if index >= len(state["items"]):
            await query.answer("This list changed — try again.")
            await _show_edit(state, query.message)
            return
        item = state["items"][index]
        nxt = {"artists": ("artist", "albums"), "albums": ("album", "songs"), "songs": ("song", "song")}[state["level"]]
        state[nxt[0]], state["level"], state["page"] = item, nxt[1], 0
    elif action == "p":
        state["page"] = int(parts[2])
    elif action == "u":
        state["level"] = {"song": "songs", "songs": "albums", "albums": "artists"}.get(state["level"], "artists")
        state["page"] = 0
    elif action == "b":  # back from a field prompt to the song card
        if context.user_data.get("awaiting", "").startswith("edit"):
            context.user_data.pop("awaiting")
        state["field"] = state["value"] = None
        state["level"] = "song"
    elif action == "f":
        await _pick_field(query, context, state, parts[2])
        return
    elif action == "c":
        index = int(parts[2])
        if index >= len(state["covers"]):
            await query.answer("These covers have expired.")
            return
        jpeg = await asyncio.to_thread(_square_cover, state["covers"][index].data)
        if jpeg is None:
            await query.answer("Couldn't use this image, pick another.", show_alert=True)
            return
        context.user_data.pop("awaiting", None)
        state["value"] = jpeg
        await query.answer()
        await query.edit_message_text(f"Use cover {index + 1} for:", reply_markup=_scope_markup())
        return
    elif action == "s":
        if not state.get("field") or (state["value"] is None and state["field"] == "cover"):
            await query.answer("Pick a field first.")
            return
        await query.answer("✏️ Saving…")
        await query.edit_message_reply_markup(None)
        await apply_edit(context, state, parts[2], query.message)
        return
    await query.answer()
    await _show_edit(state, query.message)


async def _resolve_edit_clash(query, context: ContextTypes.DEFAULT_TYPE, choice: str, token: str) -> None:
    clash = context.user_data.get("edit_clashes", {}).pop(token, None)
    if clash is None:
        await query.answer("Already handled or expired.")
        await query.edit_message_reply_markup(None)
        return
    await query.answer()
    base = library.MUSIC_BASE_DIR
    rel = html.escape(str(clash.target.relative_to(base)) if clash.target.is_relative_to(base) else str(clash.target))
    if choice == "kp":
        await query.edit_message_text(f"⏭ Kept where it is (tags are updated). Not moved to <code>{rel}</code>.", parse_mode=ParseMode.HTML)
        return

    def overwrite() -> list[Path]:
        library.move_with_sidecars(clash.source, clash.target, overwrite=True)
        root = base / clash.target.relative_to(base).parts[0]
        removed, _ = library.tidy([clash.source.parent], root, {clash.source.parent: clash.target.parent})
        return removed

    try:
        removed = await asyncio.to_thread(overwrite)
    except OSError as exc:
        await query.edit_message_text(f"❌ Couldn't overwrite <code>{rel}</code>: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
        return
    text = f"♻️ Overwritten: <code>{rel}</code>"
    if removed:
        text += f"\n🧹 Removed {len(removed)} empty folder(s)."
    await query.edit_message_text(text, parse_mode=ParseMode.HTML)

# --------------------------------------------------------------------------- #


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands(
        [BotCommand("start", "How to use the bot"), BotCommand("album", "Search for an album to download")]
    )
    me = await app.bot.get_me()
    log.info("Running as @%s (inline mode %s)", me.username, "on" if me.supports_inline_queries else "OFF")
    if not me.supports_inline_queries:
        log.warning("Enable inline mode for @%s with /setinline in @BotFather", me.username)


def main() -> None:
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)  # downloads must not block other users
        .post_init(post_init)
        .build()
    )
    app.add_handler(TypeHandler(Update, track_user), group=-1)
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("grand", handle_grand))
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("folder", handle_folder, filters=private))
    app.add_handler(CommandHandler("add", handle_add, filters=private))
    app.add_handler(CommandHandler("save", handle_save, filters=private))
    app.add_handler(MessageHandler(private & (filters.AUDIO | filters.Document.ALL | filters.PHOTO), handle_batch_file))
    app.add_handler(CommandHandler("edit", handle_edit, filters=private))
    app.add_handler(CallbackQueryHandler(handle_edit_callback, pattern=r"^ed:"))
    app.add_handler(CallbackQueryHandler(handle_conflict, pattern=r"^lib:"))
    app.add_handler(CommandHandler("album", handle_album_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, handle_text))
    app.add_handler(CallbackQueryHandler(handle_pick, pattern=r"^dl:"))
    app.add_handler(CallbackQueryHandler(handle_album_pick, pattern=r"^al:"))
    app.add_handler(CallbackQueryHandler(handle_other_results, pattern=r"^ls:"))
    app.add_handler(CallbackQueryHandler(handle_page, pattern=r"^(pg|md):"))
    app.add_handler(CallbackQueryHandler(handle_noop, pattern=r"^noop$"))
    app.add_handler(InlineQueryHandler(handle_inline_query))
    app.add_handler(ChosenInlineResultHandler(handle_chosen_inline))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
