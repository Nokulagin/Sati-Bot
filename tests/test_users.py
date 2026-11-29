"""users.UserStore, bot.DownloadQueue ordering, the /grand admin command and per-user download counters."""

import asyncio
import importlib
import logging
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import users
from users import UserStore

OWNER = users.ADMINS[0]


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch, tmp_path) -> ModuleType:
    monkeypatch.chdir(tmp_path)
    module = importlib.import_module("bot")
    monkeypatch.setattr(module, "users", UserStore(tmp_path / "test_users.db"))
    return module


# --------------------------------------------------------------------------- #
# UserStore
# --------------------------------------------------------------------------- #


def test_owner_is_seeded_as_admin_and_repromoted(tmp_path) -> None:
    path = tmp_path / "u.db"
    store = UserStore(path)
    assert store.role(OWNER) == "admin"
    store.set_role(OWNER, "user")
    assert UserStore(path).role(OWNER) == "admin"  # a restart restores the owner


def test_touch_adds_user_and_refreshes_name(tmp_path) -> None:
    store = UserStore(tmp_path / "u.db")
    store.touch(7, "old")
    store.touch(7, "new")
    row = store.get(7)
    assert row == {"id": 7, "name": "new", "role": "user", "download_track_count": 0, "download_album_count": 0, "folder": None}


def test_set_role_inserts_and_rejects_unknown(tmp_path) -> None:
    store = UserStore(tmp_path / "u.db")
    store.set_role(9, "admin")
    assert store.is_admin(9)
    store.set_role(9, "user")
    assert store.role(9) == "user"
    with pytest.raises(ValueError):
        store.set_role(9, "owner")


def test_add_downloads_increments(tmp_path) -> None:
    store = UserStore(tmp_path / "u.db")
    store.add_downloads(3, tracks=1)
    store.add_downloads(3, tracks=5, albums=1)
    row = store.get(3)
    assert (row["download_track_count"], row["download_album_count"]) == (6, 1)


# --------------------------------------------------------------------------- #
# DownloadQueue
# --------------------------------------------------------------------------- #


def test_queue_serves_requests_in_order(bot: ModuleType) -> None:
    async def scenario() -> list[str]:
        queue = bot.DownloadQueue(1)
        order: list[str] = []

        async def job(name: str, ticket) -> None:
            async with queue.slot(ticket):
                await asyncio.sleep(0)
                order.append(name)

        # Album A takes three places at once, then single track B, then album C.
        a = [queue.ticket() for _ in range(3)]
        b = queue.ticket()
        c = [queue.ticket() for _ in range(2)]
        names = ["A1", "A2", "A3", "B", "C1", "C2"]
        # Start the jobs in a scrambled order: the tickets decide, not task start order.
        jobs = list(zip(names, [*a, b, *c]))
        await asyncio.gather(*(job(n, t) for n, t in reversed(jobs)))
        return order

    assert asyncio.run(scenario()) == ["A1", "A2", "A3", "B", "C1", "C2"]


def test_queue_skips_cancelled_waiter_and_frees_worker(bot: ModuleType) -> None:
    async def scenario() -> tuple[list[str], int]:
        queue = bot.DownloadQueue(1)
        order: list[str] = []
        gate = asyncio.Event()

        async def job(name: str) -> None:
            async with queue.slot():
                if name == "first":
                    await gate.wait()
                order.append(name)

        first = asyncio.create_task(job("first"))
        await asyncio.sleep(0)
        doomed = asyncio.create_task(job("doomed"))
        last = asyncio.create_task(job("last"))
        await asyncio.sleep(0)
        doomed.cancel()
        gate.set()
        await asyncio.gather(first, last, return_exceptions=True)
        with pytest.raises(asyncio.CancelledError):
            await doomed
        return order, queue.free

    order, free = asyncio.run(scenario())
    assert order == ["first", "last"]
    assert free == 1


# --------------------------------------------------------------------------- #
# /grand
# --------------------------------------------------------------------------- #


def _command(user_id: int, args: list[str]) -> tuple[SimpleNamespace, SimpleNamespace]:
    message = AsyncMock()
    message.text = "/grand " + " ".join(args)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=user_id, username="someone"), effective_message=message)
    return update, SimpleNamespace(args=args)


def test_grand_ignores_non_admin_and_logs(bot: ModuleType, caplog: pytest.LogCaptureFixture) -> None:
    update, context = _command(42, ["42", "admin"])
    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(bot.handle_grand(update, context))
    update.effective_message.reply_text.assert_not_awaited()
    update.effective_message.reply_html.assert_not_awaited()
    assert bot.users.role(42) is None
    assert "Non-admin 42" in caplog.text and "/grand 42 admin" in caplog.text


def test_grand_bad_args_show_usage(bot: ModuleType) -> None:
    update, context = _command(OWNER, ["abc", "boss"])
    asyncio.run(bot.handle_grand(update, context))
    assert "Usage" in update.effective_message.reply_html.await_args.args[0]


def test_grand_sets_role(bot: ModuleType) -> None:
    update, context = _command(OWNER, ["77", "Admin"])
    asyncio.run(bot.handle_grand(update, context))
    assert bot.users.role(77) == "admin"
    update.effective_message.reply_text.assert_awaited_once_with("✅ 77 is now admin.")


# --------------------------------------------------------------------------- #
# Download counters
# --------------------------------------------------------------------------- #


def _counts(bot: ModuleType, user_id: int) -> tuple[int, int]:
    row = bot.users.get(user_id) or {"download_track_count": 0, "download_album_count": 0}
    return row["download_track_count"], row["download_album_count"]


def test_delivered_track_is_counted(bot: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_file_id(bot_api, key, upload_chat_id):
        return "file", None

    monkeypatch.setattr(bot, "get_file_id", fake_get_file_id)
    context = SimpleNamespace(bot=AsyncMock())
    assert asyncio.run(bot.deliver_to_chat(context, 1, 5, "yt:a", "Song", 2, AsyncMock())) is True
    assert _counts(bot, 5) == (1, 0)


@pytest.mark.parametrize("error", ["no_match", "track_error"])
def test_failed_track_is_not_counted(bot: ModuleType, monkeypatch: pytest.MonkeyPatch, error: str) -> None:
    async def fake_get_file_id(bot_api, key, upload_chat_id):
        if error == "no_match":
            raise bot.NoAudioMatch([], "q")
        raise bot.TrackError("nope")

    monkeypatch.setattr(bot, "get_file_id", fake_get_file_id)
    context = SimpleNamespace(bot=AsyncMock())
    asyncio.run(bot.deliver_to_chat(context, 1, 5, "it:1", "Song", 2, AsyncMock()))
    assert _counts(bot, 5) == (0, 0)


def test_inline_track_is_counted(bot: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_file_id(bot_api, key, upload_chat_id):
        return "file", None

    monkeypatch.setattr(bot, "get_file_id", fake_get_file_id)
    monkeypatch.setattr(bot, "CACHE_CHAT_ID", -100)
    for inline_id in ("m", None):  # placeholder replaced, and a cached audio sent directly
        update = SimpleNamespace(
            chosen_inline_result=SimpleNamespace(inline_message_id=inline_id, result_id="yt:a", from_user=SimpleNamespace(id=6))
        )
        asyncio.run(bot.handle_chosen_inline(update, SimpleNamespace(bot=AsyncMock())))
    assert _counts(bot, 6) == (2, 0)


@pytest.mark.parametrize(("result", "expected"), [((7, 9), (7, 1)), ((0, 9), (0, 0))])
def test_album_counts_its_sent_tracks(bot: ModuleType, monkeypatch: pytest.MonkeyPatch, result, expected) -> None:
    async def fake_deliver_album(context, chat_id, heading, items, status):
        return result

    async def loader():
        return "heading", [object()]

    monkeypatch.setattr(bot, "deliver_album", fake_deliver_album)
    context = SimpleNamespace(bot=AsyncMock(), user_data={})
    assert asyncio.run(bot.run_album_job(context, 8, loader)) == result
    assert _counts(bot, 8) == expected
