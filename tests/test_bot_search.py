"""bot.py's search wiring: the duration filter, the failure texts (empty and SearchFailed handlers) and the shared pick logic."""

import asyncio
import importlib
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.constants import ParseMode

import search


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch, tmp_path) -> ModuleType:
    # bot.py builds its file-id cache in the working directory at import.
    monkeypatch.chdir(tmp_path)
    return importlib.import_module("bot")


def _failing_load_page(monkeypatch: pytest.MonkeyPatch, bot: ModuleType, exc: Exception) -> None:
    async def fake(search, page):
        raise exc

    monkeypatch.setattr(bot, "load_page", fake)


def _message_update() -> tuple[SimpleNamespace, AsyncMock]:
    status = AsyncMock()
    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=AsyncMock(return_value=status)))
    return update, status


def _callback_update(data: str) -> SimpleNamespace:
    return SimpleNamespace(callback_query=SimpleNamespace(data=data, answer=AsyncMock(), message=AsyncMock()))


def _context_with_search() -> SimpleNamespace:
    return SimpleNamespace(
        user_data={
            "searches": {
                "abc": {
                    "query": "q",
                    "mode": "tracks",
                    "lists": {"tracks": {"items": [], "done": False}, "albums": {"items": [], "done": False}},
                }
            }
        }
    )


def test_too_long_tracks_dropped(bot, monkeypatch, make_track):
    short = make_track(id="a", title="short", duration=100)
    long = make_track(id="b", title="long", duration=5000)
    monkeypatch.setattr(search, "search_tracks", lambda query, count: [short, long])
    assert bot.search_tracks("q", 5) == [short]


def test_search_failed_text_escapes(bot):
    text = bot.search_failed_text("a<b")
    assert "a&lt;b" in text
    assert "Nothing found" in text


def test_pick_confident_is_shared(bot):
    assert bot.pick_confident is search.pick_confident


def test_open_search_search_failed(bot, monkeypatch):
    _failing_load_page(monkeypatch, bot, search.SearchFailed("x"))
    update, status = _message_update()
    context = SimpleNamespace(user_data={})
    asyncio.run(bot.open_search(update, context, "a<b", "tracks"))
    status.edit_text.assert_awaited_once_with(bot.search_failed_text("a<b"), parse_mode=ParseMode.HTML)


def test_search_and_download_search_failed(bot, monkeypatch):
    _failing_load_page(monkeypatch, bot, search.SearchFailed("x"))
    update, status = _message_update()
    context = SimpleNamespace(user_data={})
    asyncio.run(bot.search_and_download(update, context, "a<b"))
    status.edit_text.assert_awaited_once_with(bot.search_failed_text("a<b"), parse_mode=ParseMode.HTML)


def test_handle_page_search_failed(bot, monkeypatch):
    _failing_load_page(monkeypatch, bot, search.SearchFailed("x"))
    update = _callback_update("pg:abc:1")
    context = _context_with_search()
    asyncio.run(bot.handle_page(update, context))
    update.callback_query.answer.assert_awaited_once_with("😕 The music services didn't answer, try again.")


def test_handle_other_results_search_failed(bot, monkeypatch):
    _failing_load_page(monkeypatch, bot, search.SearchFailed("x"))
    update = _callback_update("ls:abc")
    context = _context_with_search()
    asyncio.run(bot.handle_other_results(update, context))
    update.callback_query.answer.assert_awaited_once_with("😕 The music services didn't answer, try again.")


def test_other_errors_keep_generic_message(bot, monkeypatch):
    _failing_load_page(monkeypatch, bot, RuntimeError("boom"))
    update, status = _message_update()
    context = SimpleNamespace(user_data={})
    asyncio.run(bot.open_search(update, context, "a<b", "tracks"))
    status.edit_text.assert_awaited_once_with("⚠️ Search failed, please try again.")


def _auto_pick_setup(bot, monkeypatch, make_track, exc_factory):
    item = make_track(id="a", title="Song", artist="Artist")
    upload = make_track(source="sc", id="b", title="Song", artist="Artist")

    async def fake_load_page(search, page):
        return [item], False

    async def fake_get_file_id(bot_api, key, upload_chat_id):
        raise exc_factory(upload)

    show_page = AsyncMock()
    monkeypatch.setattr(bot, "load_page", fake_load_page)
    monkeypatch.setattr(bot, "pick_confident", lambda parsed, items, page_size: item)
    monkeypatch.setattr(bot, "get_file_id", fake_get_file_id)
    monkeypatch.setattr(bot, "show_page", show_page)
    update, status = _message_update()
    update.effective_message.chat_id = 1
    update.effective_message.message_id = 2
    update.effective_user = SimpleNamespace(id=1, username="u")
    context = SimpleNamespace(user_data={}, bot=AsyncMock())
    return update, context, show_page


def test_auto_pick_no_audio_match_shows_one_list_m2r1(bot, monkeypatch, make_track):
    update, context, show_page = _auto_pick_setup(
        bot, monkeypatch, make_track, lambda upload: bot.NoAudioMatch([upload], "q")
    )
    asyncio.run(bot.search_and_download(update, context, "q"))
    update.effective_message.reply_text.assert_awaited_once()  # only the "Searching…" status
    show_page.assert_not_awaited()


def test_auto_pick_track_error_still_shows_list(bot, monkeypatch, make_track):
    update, context, show_page = _auto_pick_setup(bot, monkeypatch, make_track, lambda upload: bot.TrackError("x"))
    asyncio.run(bot.search_and_download(update, context, "q"))
    show_page.assert_awaited_once()
