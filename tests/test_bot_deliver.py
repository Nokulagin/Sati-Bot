"""bot.deliver_to_chat and handle_chosen_inline for catalog keys with no sure match: NoAudioMatch shows the uploads, nothing is downloaded (D2)."""

import asyncio
import importlib
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import telegram.error
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from sources import Track


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch, tmp_path) -> ModuleType:
    # bot.py builds its file-id cache in the working directory at import.
    monkeypatch.chdir(tmp_path)
    return importlib.import_module("bot")


def _track(source: str, id: str, duration: int | None = 200) -> Track:
    return Track(source, id, "Pekarnya", "5opka", duration, f"https://example.com/{source}/{id}")


def test_no_audio_match_shows_list_d2(bot: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    u1 = _track("yt", "a")
    u2 = _track("sc", "b")

    async def fake_get_file_id(bot_api, key, upload_chat_id):
        raise bot.NoAudioMatch([u1, u2], "q")

    monkeypatch.setattr(bot, "get_file_id", fake_get_file_id)
    context = SimpleNamespace(bot=AsyncMock())
    status = AsyncMock()

    delivered = asyncio.run(bot.deliver_to_chat(context, 1, 1, "it:1", "Song", 2, status))

    assert delivered is True
    markup = status.edit_text.await_args.kwargs["reply_markup"]
    assert [button.callback_data for row in markup.inline_keyboard for button in row] == [
        "dl:" + u1.key,
        "dl:" + u2.key,
    ]
    status.delete.assert_not_awaited()
    context.bot.send_audio.assert_not_awaited()


def test_no_audio_match_keeps_other_results_button(bot: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    u1 = _track("yt", "a")
    u2 = _track("sc", "b")

    async def fake_get_file_id(bot_api, key, upload_chat_id):
        raise bot.NoAudioMatch([u1, u2], "q")

    monkeypatch.setattr(bot, "get_file_id", fake_get_file_id)
    context = SimpleNamespace(bot=AsyncMock())
    status = AsyncMock()
    others = InlineKeyboardMarkup([[InlineKeyboardButton("🔎 Other results", callback_data="ls:abc")]])

    delivered = asyncio.run(bot.deliver_to_chat(context, 1, 1, "it:1", "Song", 2, status, others))

    assert delivered is True
    markup = status.edit_text.await_args.kwargs["reply_markup"]
    assert [button.callback_data for row in markup.inline_keyboard for button in row] == [
        "dl:" + u1.key,
        "dl:" + u2.key,
        "ls:abc",
    ]
    assert markup.inline_keyboard[-1][0].callback_data == "ls:abc"


def test_inline_no_audio_match_offers_search(bot: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    u1 = _track("yt", "a")
    u2 = _track("sc", "b")

    async def fake_get_file_id(bot_api, key, upload_chat_id):
        raise bot.NoAudioMatch([u1, u2], "q")

    monkeypatch.setattr(bot, "get_file_id", fake_get_file_id)
    context = SimpleNamespace(bot=AsyncMock())
    update = SimpleNamespace(
        chosen_inline_result=SimpleNamespace(
            inline_message_id="m", result_id="it:1", from_user=SimpleNamespace(id=5)
        )
    )

    asyncio.run(bot.handle_chosen_inline(update, context))

    context.bot.edit_message_text.assert_awaited()
    reply_markup = context.bot.edit_message_text.await_args.kwargs["reply_markup"]
    assert reply_markup.inline_keyboard[0][0].switch_inline_query_current_chat == "q"


def test_plain_track_error_unchanged(bot: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_file_id(bot_api, key, upload_chat_id):
        raise bot.TrackError("nope")

    monkeypatch.setattr(bot, "get_file_id", fake_get_file_id)
    context = SimpleNamespace(bot=AsyncMock())
    status = AsyncMock()

    delivered = asyncio.run(bot.deliver_to_chat(context, 1, 1, "it:1", "Song", 2, status))

    assert delivered is False
    status.edit_text.assert_awaited_once()
    assert status.edit_text.await_args.args == ("❌ nope",)
    assert "reply_markup" not in status.edit_text.await_args.kwargs


def _inline_update() -> SimpleNamespace:
    return SimpleNamespace(
        chosen_inline_result=SimpleNamespace(
            inline_message_id="m", result_id="it:1", from_user=SimpleNamespace(id=5)
        )
    )


def test_inline_no_audio_match_caps_query(bot: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    u1 = _track("yt", "a")
    u2 = _track("sc", "b")

    async def fake_get_file_id(bot_api, key, upload_chat_id):
        raise bot.NoAudioMatch([u1, u2], "x" * 300)

    monkeypatch.setattr(bot, "get_file_id", fake_get_file_id)
    context = SimpleNamespace(bot=AsyncMock())

    asyncio.run(bot.handle_chosen_inline(_inline_update(), context))

    button = context.bot.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert len(button.switch_inline_query_current_chat) == 256


def test_inline_no_audio_match_edit_error_is_caught(bot: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_file_id(bot_api, key, upload_chat_id):
        raise bot.NoAudioMatch([_track("yt", "a")], "q")

    monkeypatch.setattr(bot, "get_file_id", fake_get_file_id)
    context = SimpleNamespace(bot=AsyncMock())
    context.bot.edit_message_text.side_effect = telegram.error.BadRequest("bad")

    asyncio.run(bot.handle_chosen_inline(_inline_update(), context))

    context.bot.edit_message_text.assert_awaited_once()
