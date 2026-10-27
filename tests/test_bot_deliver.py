"""bot.deliver_to_chat and handle_chosen_inline for catalog keys with no sure match: NoAudioMatch shows the uploads, nothing is downloaded (D2)."""

import asyncio
import importlib
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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

    delivered = asyncio.run(bot.deliver_to_chat(context, 1, "it:1", "Song", 2, status))

    assert delivered is False
    markup = status.edit_text.await_args.kwargs["reply_markup"]
    assert [button.callback_data for row in markup.inline_keyboard for button in row] == [
        "dl:" + u1.key,
        "dl:" + u2.key,
    ]
    status.delete.assert_not_awaited()
    context.bot.send_audio.assert_not_awaited()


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

    delivered = asyncio.run(bot.deliver_to_chat(context, 1, "it:1", "Song", 2, status))

    assert delivered is False
    status.edit_text.assert_awaited_once()
    assert status.edit_text.await_args.args == ("❌ nope",)
    assert "reply_markup" not in status.edit_text.await_args.kwargs
