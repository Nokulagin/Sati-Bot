"""library.py helpers and the admin /folder, /add, /save flow in bot.py."""

import asyncio
import importlib
import logging
import shutil
import sqlite3
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mutagen.id3 import ID3, TALB, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK

import library
import users
from library import SongTags
from users import UserStore

OWNER = users.ADMINS[0]
SILENT_MP3 = bytes.fromhex("fffb9064") + bytes(413)  # one silent MPEG-1 Layer III frame


def write_mp3(path: Path, **frames: str) -> Path:
    """A tiny valid MP3 with the given ID3 frames (title, artist, albumartist, album, date, track, disc)."""
    path.write_bytes(SILENT_MP3 * 10)
    tags = ID3()
    kinds = {"title": TIT2, "artist": TPE1, "albumartist": TPE2, "album": TALB, "date": TDRC, "track": TRCK, "disc": TPOS}
    for key, value in frames.items():
        tags.add(kinds[key](encoding=3, text=value))
    tags.save(path)
    return path


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["Rock", "J-Pop 2024", "  Jazz  "])
def test_valid_folder_names(name: str) -> None:
    assert library.valid_folder_name(name) == name.strip()


@pytest.mark.parametrize("name", ["", "   ", ".", "..", ".hidden", "a/b", "a\\b", "x" * 101])
def test_invalid_folder_names(name: str) -> None:
    assert library.valid_folder_name(name) is None


def test_safe_part() -> None:
    assert library.safe_part('AC/DC: "Live"?', "x") == "AC_DC_ _Live__"
    assert library.safe_part(" .. ", "Unknown") == "Unknown"


def test_list_folders(tmp_path: Path) -> None:
    for name in ["rock", "Jazz", ".hidden"]:
        (tmp_path / name).mkdir()
    (tmp_path / "file.mp3").touch()
    assert library.list_folders(tmp_path) == ["Jazz", "rock"]
    with pytest.raises(FileNotFoundError):
        library.list_folders(tmp_path / "missing")


def test_target_path_full_tags(tmp_path: Path) -> None:
    tags = SongTags(artist="Artist", album="Album", year="2019", track=3, title="Title")
    assert library.target_path(tmp_path, "Rock", tags, "x.FLAC") == tmp_path / "Rock/Artist/(2019) Album/03. Title.flac"


def test_target_path_fallbacks(tmp_path: Path) -> None:
    path = library.target_path(tmp_path, "Rock", SongTags(), "my song.mp3")
    assert path == tmp_path / "Rock/Unknown Artist/Unknown Album/my song.mp3"
    disc2 = SongTags(artist="A", album="B", track=3, disc=2, title="T")
    assert library.target_path(tmp_path, "Rock", disc2, "x.mp3").name == "2-03. T.mp3"


def test_target_path_stays_in_folder(tmp_path: Path) -> None:
    tags = SongTags(artist="..", album="..", title="../../etc/passwd")
    path = library.target_path(tmp_path, "Rock", tags, "x.mp3")
    assert path.resolve().is_relative_to((tmp_path / "Rock").resolve())


def test_read_tags_prefers_album_artist(tmp_path: Path) -> None:
    mp3 = write_mp3(
        tmp_path / "a.mp3", title="Song", artist="Singer feat. X", albumartist="Singer", album="LP", date="2019-05-03", track="3/12", disc="1/2"
    )
    assert library.read_tags(mp3) == SongTags(artist="Singer", album="LP", year="2019", track=3, disc=1, title="Song")


def test_read_tags_rejects_non_audio(tmp_path: Path) -> None:
    junk = tmp_path / "notes.mp3"
    junk.write_text("hello")
    with pytest.raises(library.NotAudio):
        library.read_tags(junk)


def test_place(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "out/dir/dst"
    src.write_text("new")
    assert library.place(src, dst, overwrite=False) and dst.read_text() == "new"
    src.write_text("newer")
    assert library.place(src, dst, overwrite=False) is False and src.exists()
    assert library.place(src, dst, overwrite=True) and dst.read_text() == "newer" and not src.exists()


def test_folder_column_migration(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, role TEXT NOT NULL DEFAULT 'user', "
               "download_track_count INTEGER NOT NULL DEFAULT 0, download_album_count INTEGER NOT NULL DEFAULT 0)")
    db.commit()
    db.close()
    store = UserStore(path)
    store.set_folder(5, "Rock")
    assert store.folder(5) == "Rock"


# --------------------------------------------------------------------------- #
# Bot flow
# --------------------------------------------------------------------------- #


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    monkeypatch.chdir(tmp_path)
    module = importlib.import_module("bot")
    monkeypatch.setattr(module, "users", UserStore(tmp_path / "test_users.db"))
    music = tmp_path / "music"
    music.mkdir()
    monkeypatch.setattr(library, "MUSIC_BASE_DIR", music)
    return module


def _update(user_id: int = OWNER, text: str = "", **message_fields) -> SimpleNamespace:
    message = AsyncMock()
    message.text = text
    message.audio = None
    message.document = None
    for key, value in message_fields.items():
        setattr(message, key, value)
    return SimpleNamespace(effective_user=SimpleNamespace(id=user_id, username="u"), effective_message=message, callback_query=None)


def _context(files: dict[str, Path] | None = None) -> SimpleNamespace:
    """A context whose bot.get_file(file_id) "downloads" by copying files[file_id]."""
    files = files or {}

    async def get_file(file_id):
        async def download_to_drive(dest):
            shutil.copy(files[file_id], dest)

        return SimpleNamespace(download_to_drive=download_to_drive)

    fake_bot = AsyncMock()
    fake_bot.get_file = get_file
    return SimpleNamespace(bot=fake_bot, user_data={}, args=[])


def _audio(file_id: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(file_id=file_id, file_name=name, file_size=1000, mime_type="audio/mpeg", file_unique_id=file_id)


def test_folder_commands_ignore_non_admins(bot: ModuleType, caplog: pytest.LogCaptureFixture) -> None:
    context = _context()
    with caplog.at_level(logging.WARNING, logger="music-bot"):
        for handler, text in [(bot.handle_folder, "/folder"), (bot.handle_add, "/add"), (bot.handle_save, "/save")]:
            update = _update(42, text)
            asyncio.run(handler(update, context))
            update.effective_message.reply_text.assert_not_awaited()
            update.effective_message.reply_html.assert_not_awaited()
    assert caplog.text.count("Non-admin 42") == 3
    assert context.user_data == {}


def test_choose_and_create_folder(bot: ModuleType) -> None:
    (library.MUSIC_BASE_DIR / "Rock").mkdir()
    context = _context()
    update = _update(text="/folder")
    asyncio.run(bot.handle_folder(update, context))
    assert "Rock" in update.effective_message.reply_html.await_args.args[0]
    assert context.user_data["awaiting"] == "folder"

    reply = _update(text="New Stuff")
    asyncio.run(bot.choose_folder(reply, context, "New Stuff"))
    assert (library.MUSIC_BASE_DIR / "New Stuff").is_dir()
    assert bot.users.folder(OWNER) == "New Stuff"
    assert "awaiting" not in context.user_data

    bad = _update(text="../x")
    context.user_data["awaiting"] = "folder"
    asyncio.run(bot.choose_folder(bad, context, "../x"))
    assert context.user_data["awaiting"] == "folder"
    assert bot.users.folder(OWNER) == "New Stuff"


def test_add_then_save_files_by_tags(bot: ModuleType, tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    files = {
        "f1": write_mp3(src / "1.mp3", title="One", albumartist="Band", album="LP", date="2020", track="1"),
        "f2": write_mp3(src / "2.mp3", title="Two", artist="Band", album="LP", date="2020", track="2/9"),
    }
    bot.users.set_folder(OWNER, "Rock")
    context = _context(files)
    asyncio.run(bot.handle_add(_update(text="/add"), context))
    asyncio.run(bot.handle_batch_file(_update(audio=_audio("f1", "1.mp3")), context))
    asyncio.run(bot.handle_batch_file(_update(audio=_audio("f2", "2.mp3")), context))
    assert len(context.user_data["batch"]["files"]) == 2

    asyncio.run(bot.handle_save(_update(text="/save"), context))
    album = library.MUSIC_BASE_DIR / "Rock/Band/(2020) LP"
    assert sorted(p.name for p in album.iterdir()) == ["01. One.mp3", "02. Two.mp3"]
    assert "batch" not in context.user_data


def test_batch_file_ignored_without_add(bot: ModuleType) -> None:
    context = _context()
    update = _update(audio=_audio("f1", "1.mp3"))
    asyncio.run(bot.handle_batch_file(update, context))
    update.effective_message.reply_text.assert_not_awaited()


def test_big_file_rejected(bot: ModuleType) -> None:
    context = _context()
    asyncio.run(bot.handle_add(_update(text="/add"), context))
    big = _audio("f1", "big.flac")
    big.file_size = 25 * 1024 * 1024
    update = _update(audio=big)
    asyncio.run(bot.handle_batch_file(update, context))
    assert "20 MB" in update.effective_message.reply_text.await_args.args[0]
    assert context.user_data["batch"]["files"] == []


def test_existing_file_asks_and_overwrites(bot: ModuleType, tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    files = {"f1": write_mp3(src / "1.mp3", title="One", artist="Band", album="LP", track="1")}
    target = library.MUSIC_BASE_DIR / "Rock/Band/LP/01. One.mp3"
    target.parent.mkdir(parents=True)
    target.write_text("old")
    bot.users.set_folder(OWNER, "Rock")
    context = _context(files)
    asyncio.run(bot.handle_add(_update(text="/add"), context))
    asyncio.run(bot.handle_batch_file(_update(audio=_audio("f1", "1.mp3")), context))
    save = _update(text="/save")
    asyncio.run(bot.handle_save(save, context))

    assert target.read_text() == "old"  # nothing overwritten without asking
    markup = save.effective_message.reply_html.await_args.kwargs["reply_markup"]
    overwrite_data = markup.inline_keyboard[0][0].callback_data
    assert overwrite_data.startswith("lib:ow:")

    query = AsyncMock()
    query.data = overwrite_data
    press = SimpleNamespace(effective_user=SimpleNamespace(id=OWNER, username="u"), effective_message=query.message, callback_query=query)
    asyncio.run(bot.handle_conflict(press, context))
    assert target.read_bytes() == files["f1"].read_bytes()
    assert context.user_data["conflicts"] == {}
