"""Telegram bot that finds songs and sends them as MP3 using yt-dlp.

Platforms to search live in sources.py (YouTube for now).

Two ways to use it:
  * Private chat: send a song name (or a track link), pick a result, get the MP3.
  * Inline mode: type "@YourBot song name" in any chat, pick a result, and the
    placeholder message is replaced with the audio once it has been downloaded.
"""

import asyncio
import html
import json
import logging
import os
import re
import secrets
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import yt_dlp
from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InputMediaAudio,
    InputTextMessageContent,
    Update,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

from metadata import enrich
from sources import SOURCES, Track, find_link, resolve, search_all

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
CACHE_CHAT_ID = int(os.environ["CACHE_CHAT_ID"]) if os.getenv("CACHE_CHAT_ID") else None
MAX_DURATION = int(os.getenv("MAX_DURATION", "1200"))
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))
CACHE_FILE = Path(os.getenv("CACHE_FILE", "file_ids.json"))

TELEGRAM_UPLOAD_LIMIT = 50 * 1024 * 1024
INLINE_DEBOUNCE_SECONDS = 0.7
PAGE_SIZE = 5
MAX_PAGES = 10

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("music-bot")


class TrackError(Exception):
    """A user-facing reason why a track can't be delivered."""


@dataclass
class Download:
    path: Path
    title: str
    performer: str
    duration: int | None
    thumbnail: Path | None
    provider: str


def fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "?:??"
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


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


cache = FileIdCache(CACHE_FILE)
download_slots = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
track_locks: dict[str, asyncio.Lock] = {}


# --------------------------------------------------------------------------- #
# yt-dlp (blocking — always called through asyncio.to_thread)
# --------------------------------------------------------------------------- #


def search_tracks(query: str, count: int) -> list[Track]:
    """Search all sources, dropping tracks too long to send."""
    return [t for t in search_all(query, count) if not (t.duration and t.duration > MAX_DURATION)]


def _reject_unsuitable(info: dict, *, incomplete: bool) -> str | None:
    if info.get("is_live"):
        return "live stream"
    duration = info.get("duration")
    if duration and duration > MAX_DURATION:
        return "too long"
    return None


def download_audio(url: str, workdir: str) -> Download:
    opts = {
        "format": "bestaudio/best",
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
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)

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
    tagged = enrich(path, info, thumbnail, Path(workdir))
    return Download(
        path=path,
        title=tagged.title,
        performer=tagged.performer,
        duration=int(info["duration"]) if info.get("duration") else None,
        thumbnail=tagged.thumbnail,
        provider=tagged.provider,
    )


# --------------------------------------------------------------------------- #
# Download + upload, deduplicated per track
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


async def _download_and_upload(bot, key: str, upload_chat_id: int) -> tuple[str, int]:
    resolved = resolve(key)
    if resolved is None:
        raise TrackError("This track comes from a source the bot no longer supports.")
    source, track_id = resolved

    async with download_slots:
        with tempfile.TemporaryDirectory(prefix="music-bot-") as workdir:
            for attempt in (1, 2):
                try:
                    track = await asyncio.to_thread(download_audio, source.track_url(track_id), workdir)
                    break
                except yt_dlp.utils.DownloadError as exc:
                    # YouTube sometimes answers 403 for a moment; a second try usually works.
                    if attempt == 1 and "403" in str(exc):
                        log.info("Got 403 for %s, retrying once", key)
                        continue
                    log.warning("yt-dlp failed for %s: %s", key, exc)
                    raise TrackError(f"{source.name} refused to give this track. Try another result.") from exc

            filename = re.sub(r'[\\/:*?"<>|]', "_", f"{track.performer} - {track.title}".strip(" -"))
            with track.path.open("rb") as audio:
                message = await bot.send_audio(
                    chat_id=upload_chat_id,
                    audio=audio,
                    title=track.title,
                    performer=track.performer or None,
                    duration=track.duration,
                    thumbnail=track.thumbnail.read_bytes() if track.thumbnail else None,
                    filename=f"{filename[:120]}.mp3",
                    write_timeout=300,
                    read_timeout=60,
                )

    cache.set(key, message.audio.file_id)
    log.info("Uploaded %s (%s - %s, tags from %s)", key, track.performer, track.title, track.provider)
    return message.audio.file_id, message.message_id


# --------------------------------------------------------------------------- #
# Private-chat mode
# --------------------------------------------------------------------------- #


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    username = context.bot.username
    platforms = ", ".join(s.name for s in SOURCES.values())
    text = (
        f"🎵 <b>Send me a song name</b> and I'll find it on {platforms} and send you the MP3.\n"
        "You can also paste a link to a track.\n\n"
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


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    query = message.text.strip()

    if link := find_link(query):
        await deliver_to_chat(context, message.chat_id, link.key, link.title, message.message_id)
        return

    status = await message.reply_text("🔎 Searching…")
    search = {"query": query, "tracks": [], "done": False}
    try:
        tracks, has_next = await load_page(search, 0)
    except Exception:
        log.exception("Search failed for %r", query)
        await status.edit_text("⚠️ Search failed, please try again.")
        return

    if not tracks:
        await status.edit_text("😕 Nothing found. Try a different name.")
        return

    # Remember the search so the page buttons can load more results later.
    searches = context.user_data.setdefault("searches", {})
    search_id = secrets.token_hex(4)
    searches[search_id] = search
    while len(searches) > 20:
        searches.pop(next(iter(searches)))

    await show_page(status, search_id, search, tracks, 0, has_next)


async def load_page(search: dict, page: int) -> tuple[list[Track], bool]:
    """Return the tracks on ``page`` and whether there is a page after it."""
    # Fetch one page ahead so we know whether to show a "Next" button.
    wanted = min(page + 2, MAX_PAGES) * PAGE_SIZE
    if len(search["tracks"]) < wanted and not search["done"]:
        found = await asyncio.to_thread(search_tracks, search["query"], wanted + 3)
        # Append instead of replacing so pages the user already saw don't shift.
        known = {t.key for t in search["tracks"]}
        new = [t for t in found if t.key not in known]
        search["tracks"].extend(new)
        search["done"] = not new

    tracks = search["tracks"]
    start = page * PAGE_SIZE
    has_next = len(tracks) > start + PAGE_SIZE and page + 1 < MAX_PAGES
    return tracks[start : start + PAGE_SIZE], has_next


def track_label(track: Track) -> str:
    suffix = f" · {track.source_name} · {fmt_duration(track.duration)}"
    room = max(22, 52 - len(suffix))
    title = track.title if len(track.title) <= room else track.title[: room - 1] + "…"
    return title + suffix


async def show_page(message, search_id: str, search: dict, tracks: list[Track], page: int, has_next: bool) -> None:
    rows = [[InlineKeyboardButton(track_label(t), callback_data=f"dl:{t.key}")] for t in tracks]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"pg:{search_id}:{page - 1}"))
    if page > 0 or has_next:
        nav.append(InlineKeyboardButton(f"{page + 1}", callback_data="noop"))
    if has_next:
        nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"pg:{search_id}:{page + 1}"))
    if nav:
        rows.append(nav)

    await message.edit_text(
        f"🎧 Results for <b>{html.escape(search['query'])}</b> (page {page + 1})\n"
        "Tap a track to download it:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def handle_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    _, search_id, page = query.data.split(":")
    page = int(page)

    search = context.user_data.get("searches", {}).get(search_id)
    if search is None:
        await query.answer("This search has expired — send the song name again.", show_alert=True)
        return

    # The button shows a spinner until answered, which covers the search time.
    try:
        tracks, has_next = await load_page(search, page)
    except Exception:
        log.exception("Loading page %s failed for %r", page, search["query"])
        await query.answer("⚠️ Couldn't load more results, try again.")
        return
    await query.answer()
    if not tracks:
        return
    await show_page(query.message, search_id, search, tracks, page, has_next)


async def handle_noop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()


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
    await deliver_to_chat(context, query.message.chat_id, key, label, query.message.message_id)


async def deliver_to_chat(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, key: str, label: str, reply_to: int
) -> None:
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
        # If the file was uploaded straight into this chat it's already delivered.
        if not (uploaded_msg and upload_chat == chat_id):
            await context.bot.send_audio(chat_id, file_id)
    except TrackError as exc:
        await status.edit_text(f"❌ {exc}")
        return
    except Exception:
        log.exception("Failed to deliver %s", key)
        await status.edit_text("❌ Something went wrong while downloading this track.")
        return

    await status.delete()


# --------------------------------------------------------------------------- #
# Inline mode: "@YourBot song name" in any chat
# --------------------------------------------------------------------------- #


async def handle_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    inline_query = update.inline_query
    text = inline_query.query.strip()
    log.info("Inline query %r (offset %r) from %s", text, inline_query.offset, inline_query.from_user.id)
    if len(text) < 2:
        await inline_query.answer([], cache_time=5)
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
    try:
        found = await asyncio.to_thread(search_tracks, text, offset + PAGE_SIZE + 3)
    except Exception:
        log.exception("Inline search failed for %r", text)
        found = []
    search_seconds = time.monotonic() - started

    tracks = found[offset : offset + PAGE_SIZE]
    more = len(found) > offset + PAGE_SIZE and offset + PAGE_SIZE < MAX_PAGES * PAGE_SIZE
    next_offset = str(offset + PAGE_SIZE) if more else ""

    results = []
    for t in tracks:
        if file_id := cache.get(t.key):
            # Already on Telegram's servers — send the audio right away.
            results.append(InlineQueryResultCachedAudio(id=t.key, audio_file_id=file_id))
            continue
        results.append(
            InlineQueryResultArticle(
                id=t.key,
                title=t.title,
                description=" · ".join(filter(None, [t.source_name, t.artist, fmt_duration(t.duration)])),
                thumbnail_url=t.thumbnail,
                input_message_content=InputTextMessageContent(
                    f"⏳ Downloading <b>{html.escape(t.title)}</b>…", parse_mode=ParseMode.HTML
                ),
                # A keyboard is required for Telegram to report inline_message_id,
                # which we need to swap this placeholder for the audio later.
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton(f"▶️ Open on {t.source_name}", url=t.url)]]
                ),
            )
        )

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
        return  # A cached audio was sent — nothing left to do.

    key = chosen.result_id
    upload_chat = CACHE_CHAT_ID or chosen.from_user.id
    try:
        file_id, uploaded_msg = await get_file_id(context.bot, key, upload_chat)
        await context.bot.edit_message_media(
            inline_message_id=inline_message_id, media=InputMediaAudio(media=file_id)
        )
    except Forbidden:
        await context.bot.edit_message_text(
            f"⚠️ Open @{context.bot.username} and press Start once, then try again.",
            inline_message_id=inline_message_id,
        )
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


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([BotCommand("start", "How to use the bot")])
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
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, handle_text))
    app.add_handler(CallbackQueryHandler(handle_pick, pattern=r"^dl:"))
    app.add_handler(CallbackQueryHandler(handle_page, pattern=r"^pg:"))
    app.add_handler(CallbackQueryHandler(handle_noop, pattern=r"^noop$"))
    app.add_handler(InlineQueryHandler(handle_inline_query))
    app.add_handler(ChosenInlineResultHandler(handle_chosen_inline))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
