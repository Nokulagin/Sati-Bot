"""Tag editor: library editing helpers, cover search and the admin /edit flow in bot.py."""

import asyncio
import importlib
import logging
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mutagen.id3 import ID3

import covers
import library
import metadata
import users
from users import UserStore

from test_library import write_mp3

OWNER = users.ADMINS[0]
JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg" * 10


def song(root: Path, artist: str, album: str, year: str, track: str, title: str) -> Path:
    """A tagged MP3 placed where /save would put it."""
    year_part = f"({year}) " if year else ""
    path = root / artist / f"{year_part}{album}" / f"{int(track):02d}. {title}.mp3"
    path.parent.mkdir(parents=True, exist_ok=True)
    return write_mp3(path, title=title, artist=artist, albumartist=artist, album=album, date=year, track=track)


# --------------------------------------------------------------------------- #
# library helpers
# --------------------------------------------------------------------------- #


def test_write_and_read_tags(tmp_path: Path) -> None:
    mp3 = write_mp3(tmp_path / "a.mp3", title="Old", artist="A", album="LP", date="2019", track="1")
    library.write_tags(mp3, {"title": "New", "genre": "Rock", "album": None})
    tags = library.read_all(mp3)
    assert (tags["title"], tags["genre"], tags["album"], tags["artist"]) == ("New", "Rock", "", "A")
    assert tags["has_cover"] == ""


def test_embed_cover_mp3(tmp_path: Path) -> None:
    mp3 = write_mp3(tmp_path / "a.mp3", title="T")
    library.embed_cover(mp3, JPEG)
    library.embed_cover(mp3, JPEG + b"2")  # replaces, doesn't add a second picture
    frames = ID3(mp3).getall("APIC")
    assert len(frames) == 1 and frames[0].data == JPEG + b"2"
    assert library.read_all(mp3)["has_cover"] == "yes"


def test_embed_cover_rejects_non_audio(tmp_path: Path) -> None:
    junk = tmp_path / "x.mp3"
    junk.write_text("nope")
    with pytest.raises(library.NotAudio):
        library.embed_cover(junk, JPEG)


def test_relocate_moves_with_lyrics(tmp_path: Path) -> None:
    mp3 = song(tmp_path, "A", "LP", "2019", "1", "Old")
    mp3.with_suffix(".lrc").write_text("lyrics")
    assert library.relocate(mp3, tmp_path.parent, tmp_path.name) is None  # already in place
    library.write_tags(mp3, {"title": "New"})
    new = library.relocate(mp3, tmp_path.parent, tmp_path.name)
    assert new == tmp_path / "A/(2019) LP/01. New.mp3"
    assert new.is_file() and new.with_suffix(".lrc").read_text() == "lyrics"
    assert not mp3.exists() and not mp3.with_suffix(".lrc").exists()


def test_relocate_reports_clash(tmp_path: Path) -> None:
    mp3 = song(tmp_path, "A", "LP", "2019", "1", "Old")
    other = song(tmp_path, "A", "LP", "2019", "1", "New")
    library.write_tags(mp3, {"title": "New"})
    clash = library.relocate(mp3, tmp_path.parent, tmp_path.name)
    assert clash == library.Clash(mp3, other)
    assert mp3.exists()


def test_tidy_moves_cover_and_removes_empty_folders(tmp_path: Path) -> None:
    old_album = tmp_path / "A/(2019) LP"
    old_album.mkdir(parents=True)
    (old_album / "cover.jpg").write_bytes(JPEG)
    new_album = tmp_path / "B/(2019) LP"
    new_album.mkdir(parents=True)
    removed, kept = library.tidy([old_album], tmp_path, {old_album: new_album})
    assert removed == [old_album, tmp_path / "A"]
    assert kept == []
    assert (new_album / "cover.jpg").read_bytes() == JPEG


def test_tidy_keeps_folder_with_other_files(tmp_path: Path) -> None:
    album = tmp_path / "A/LP"
    album.mkdir(parents=True)
    (album / "booklet.pdf").write_text("x")
    removed, kept = library.tidy([album], tmp_path)
    assert removed == [] and kept == [album]


def test_tidy_stops_at_folders_with_music(tmp_path: Path) -> None:
    mp3 = song(tmp_path, "A", "LP", "", "1", "T")
    removed, kept = library.tidy([mp3.parent], tmp_path)
    assert removed == [] and kept == [] and mp3.exists()


# --------------------------------------------------------------------------- #
# Cover search
# --------------------------------------------------------------------------- #


class FakeResponse:
    def __init__(self, url: str, json_body=None, content: bytes = b"", status: int = 200):
        self._json, self.content, self.status_code = json_body, content, status
        self.request = httpx.Request("GET", url)

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=self.request, response=httpx.Response(self.status_code))


def test_find_covers_collects_and_dedupes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LASTFM_API_KEY", raising=False)
    monkeypatch.setattr(metadata.MusicBrainz, "_last_request", 0.0)
    png = b"\x89PNG\r\n\x1a\n" + b"png"

    def fake_get(url, params=None, **kwargs):
        if "itunes" in url:
            return FakeResponse(url, {"results": [{"artworkUrl100": "https://img/it/100x100bb.jpg"}]})
        if "deezer" in url:
            return FakeResponse(url, {"data": [{"cover_xl": "https://img/dz.jpg"}, {"cover_xl": "https://img/dup.jpg"}]})
        if "musicbrainz" in url:
            return FakeResponse(url, {"releases": [{"id": "r1"}]})
        if url == "https://img/it/1000x1000bb.jpg":
            return FakeResponse(url, content=JPEG)
        if url == "https://img/dz.jpg":
            return FakeResponse(url, content=png)
        if url == "https://img/dup.jpg":
            return FakeResponse(url, content=JPEG)  # same image as iTunes
        if "coverartarchive" in url:
            return FakeResponse(url, status=404)
        raise AssertionError(url)

    monkeypatch.setattr(metadata.http, "get", fake_get)
    found = covers.find_covers("Artist", "Album")
    assert [(c.source, c.data) for c in found] == [("iTunes", JPEG), ("Deezer", png)]


def test_find_covers_survives_failing_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LASTFM_API_KEY", raising=False)
    monkeypatch.setattr(metadata.MusicBrainz, "_last_request", 0.0)

    def fake_get(url, params=None, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(metadata.http, "get", fake_get)
    assert covers.find_covers("Artist", "Album") == []


# --------------------------------------------------------------------------- #
# /edit flow
# --------------------------------------------------------------------------- #


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    monkeypatch.chdir(tmp_path)
    module = importlib.import_module("bot")
    monkeypatch.setattr(module, "users", UserStore(tmp_path / "test_users.db"))
    music = tmp_path / "music"
    (music / "Rock").mkdir(parents=True)
    monkeypatch.setattr(library, "MUSIC_BASE_DIR", music)
    module.users.set_folder(OWNER, "Rock")
    monkeypatch.setattr(module, "_square_cover", lambda data: data)  # ffmpeg isn't needed here
    return module


@pytest.fixture
def root(bot: ModuleType) -> Path:
    return library.MUSIC_BASE_DIR / "Rock"


def _message() -> AsyncMock:
    message = AsyncMock()
    message.chat_id = OWNER
    message.reply_html.return_value = AsyncMock()
    return message


def _command(user_id: int = OWNER) -> SimpleNamespace:
    message = _message()
    message.text = "/edit"
    return SimpleNamespace(effective_user=SimpleNamespace(id=user_id, username="u"), effective_message=message, callback_query=None)


def _press(bot: ModuleType, context, data: str) -> AsyncMock:
    query = AsyncMock()
    query.data = data
    query.message = _message()
    update = SimpleNamespace(effective_user=SimpleNamespace(id=OWNER, username="u"), effective_message=query.message, callback_query=query)
    asyncio.run(bot.handle_edit_callback(update, context))
    return query


def _type(bot: ModuleType, context, text: str) -> AsyncMock:
    message = _message()
    message.text = text
    update = SimpleNamespace(effective_user=SimpleNamespace(id=OWNER, username="u"), effective_message=message)
    asyncio.run(bot.receive_edit_value(update, context, text))
    return message


def _open_song(bot: ModuleType, context, artist: int = 0, album: int = 0, track: int = 0) -> None:
    asyncio.run(bot.handle_edit(_command(), context))
    _press(bot, context, f"ed:o:{artist}")
    _press(bot, context, f"ed:o:{album}")
    _press(bot, context, f"ed:o:{track}")
    assert context.user_data["edit"]["level"] == "song"


def test_edit_ignores_non_admin(bot: ModuleType, caplog: pytest.LogCaptureFixture) -> None:
    update = _command(42)
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(bot.handle_edit(update, context))
    update.effective_message.reply_html.assert_not_awaited()
    update.effective_message.reply_text.assert_not_awaited()
    assert "Non-admin 42" in caplog.text and context.user_data == {}


def test_edit_title_renames_file(bot: ModuleType, root: Path) -> None:
    old = song(root, "Band", "LP", "2020", "1", "Old")
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    _open_song(bot, context)
    _press(bot, context, "ed:f:title")
    assert context.user_data["awaiting"] == "edit_value"
    _type(bot, context, "New")
    assert not old.exists()
    new = root / "Band/(2020) LP/01. New.mp3"
    assert library.read_all(new)["title"] == "New"
    assert context.user_data["edit"]["song"] == new
    assert "awaiting" not in context.user_data


def test_edit_rejects_bad_year(bot: ModuleType, root: Path) -> None:
    song(root, "Band", "LP", "2020", "1", "One")
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    _open_song(bot, context)
    _press(bot, context, "ed:f:date")
    reply = _type(bot, context, "20")
    assert "4-digit year" in reply.reply_text.await_args.args[0]
    assert context.user_data["awaiting"] == "edit_value"


def test_album_rename_whole_album_moves_cover_and_tidies(bot: ModuleType, root: Path) -> None:
    one = song(root, "Band", "LP", "2020", "1", "One")
    song(root, "Band", "LP", "2020", "2", "Two")
    (one.parent / "cover.jpg").write_bytes(JPEG)
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    _open_song(bot, context)
    _press(bot, context, "ed:f:album")
    _type(bot, context, "Second LP")
    _press(bot, context, "ed:s:album")
    new_album = root / "Band/(2020) Second LP"
    assert sorted(p.name for p in new_album.iterdir()) == ["01. One.mp3", "02. Two.mp3", "cover.jpg"]
    assert not one.parent.exists()


def test_album_rename_this_song_only(bot: ModuleType, root: Path) -> None:
    one = song(root, "Band", "LP", "2020", "1", "One")
    two = song(root, "Band", "LP", "2020", "2", "Two")
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    _open_song(bot, context)
    _press(bot, context, "ed:f:album")
    _type(bot, context, "Single")
    _press(bot, context, "ed:s:song")
    assert (root / "Band/(2020) Single/01. One.mp3").is_file()
    assert two.is_file() and not one.exists()


def test_artist_rename_all_by_artist_removes_old_artist(bot: ModuleType, root: Path) -> None:
    song(root, "Band", "LP", "2020", "1", "One")
    song(root, "Band", "EP", "2021", "1", "Uno")
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    _open_song(bot, context)
    _press(bot, context, "ed:f:albumartist")
    _type(bot, context, "The Band")
    _press(bot, context, "ed:s:artist")
    assert (root / "The Band/(2020) LP/01. One.mp3").is_file()
    assert (root / "The Band/(2021) EP/01. Uno.mp3").is_file()
    assert not (root / "Band").exists()


def test_found_cover_for_whole_album(bot: ModuleType, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    one = song(root, "Band", "LP", "2020", "1", "One")
    two = song(root, "Band", "LP", "2020", "2", "Two")
    monkeypatch.setattr(covers, "find_covers", lambda artist, album: [covers.Cover("iTunes", JPEG)])
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    _open_song(bot, context)
    query = _press(bot, context, "ed:f:cover")
    query.message.reply_media_group.assert_awaited_once()
    assert context.user_data["awaiting"] == "edit_cover"
    _press(bot, context, "ed:c:0")
    _press(bot, context, "ed:s:album")
    assert ID3(one).getall("APIC")[0].data == JPEG and ID3(two).getall("APIC")[0].data == JPEG
    assert (one.parent / "cover.jpg").read_bytes() == JPEG


def test_clash_keep_and_overwrite(bot: ModuleType, root: Path) -> None:
    one = song(root, "Band", "LP", "2020", "1", "One")
    taken = song(root, "Band", "LP", "2020", "1", "Taken")
    taken_bytes = taken.read_bytes()
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    _open_song(bot, context)  # sorted: "01. One.mp3" first
    _press(bot, context, "ed:f:title")
    reply = _type(bot, context, "Taken")
    assert one.exists() and taken.read_bytes() == taken_bytes  # nothing overwritten without asking
    markup = reply.reply_html.await_args_list[1].kwargs["reply_markup"]
    keep, overwrite = (b.callback_data for b in markup.inline_keyboard[0][::-1])
    assert overwrite.startswith("ed:cl:ow:") and keep.startswith("ed:cl:kp:")

    token = overwrite.rsplit(":", 1)[1]
    clash = context.user_data["edit_clashes"][token]
    _press(bot, context, keep)  # keep: the clash is resolved, the file stays
    assert one.exists() and token not in context.user_data["edit_clashes"]

    context.user_data["edit_clashes"][token] = clash
    _press(bot, context, overwrite)
    assert not one.exists() and library.read_all(taken)["title"] == "Taken"
