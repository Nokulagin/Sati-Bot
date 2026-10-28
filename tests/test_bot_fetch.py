"""bot.fetch for catalog keys: original-name search (D5), linked upload, catalog search, then NoAudioMatch (D2: never auto-download)."""

import asyncio
import importlib
from pathlib import Path
from types import ModuleType

import pytest

import names
import search
from metadata import TrackMeta
from search import parse_query
from sources import Track

KEY = "it:123"
SENTINEL = object()


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch, tmp_path) -> ModuleType:
    # bot.py builds its file-id cache in the working directory at import.
    monkeypatch.chdir(tmp_path)
    return importlib.import_module("bot")


def _track(source: str, id: str, duration: int | None = 200) -> Track:
    return Track(source, id, "Pekarnya", "5opka", duration, f"https://example.com/{source}/{id}")


class Fakes:
    def __init__(self) -> None:
        self.try_calls: list[str] = []
        self.matching_calls = 0
        self.direct_calls: list[tuple] = []
        self.unavailable: set[str] = set()
        self.too_long: set[str] = set()
        self.matching_result = None
        self.matching_names: list[tuple[str, str] | None] = []
        self.matching_metas: list[TrackMeta] = []
        self.matching_by_name: dict[tuple[str, str] | None, object] = {}
        self.original: names.OriginalName | None = None
        self.direct_result: list[Track] = []
        self.matching_raises: set[tuple[str, str] | None] = set()


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, bot: ModuleType) -> Fakes:
    f = Fakes()
    monkeypatch.setattr(bot, "catalog_meta", lambda key: TrackMeta(title="Pekarnya", artist="5opka"))

    async def fake_try_download(key, workdir, meta=None):
        f.try_calls.append(key)
        if key in f.unavailable:
            raise bot.Unavailable()
        if key in f.too_long:
            raise bot.TrackError("too long")
        return SENTINEL

    async def fake_download_matching(meta, workdir, taken=None, name=None):
        f.matching_calls += 1
        f.matching_names.append(name)
        f.matching_metas.append(meta)
        if name in f.matching_raises:
            raise bot.TrackError("live stream")
        return f.matching_by_name[name] if name in f.matching_by_name else f.matching_result

    def fake_direct_uploads(query, count, exclude=frozenset()):
        f.direct_calls.append((query, count, set(exclude)))
        return f.direct_result

    monkeypatch.setattr(bot, "try_download", fake_try_download)
    monkeypatch.setattr(bot, "download_matching", fake_download_matching)
    monkeypatch.setattr(names, "original_name", lambda key, meta: f.original)
    monkeypatch.setattr(search, "linked_uploads", lambda key: [])
    monkeypatch.setattr(search, "origin_query", lambda key: parse_query("pekarnya"))
    monkeypatch.setattr(search, "direct_uploads", fake_direct_uploads)
    return f


def _fetch(bot: ModuleType):
    return asyncio.run(bot.fetch(KEY, Path(".")))


def test_linked_upload_downloaded_without_search_ac7(monkeypatch, bot, fakes) -> None:
    u1 = _track("yt", "u1")
    monkeypatch.setattr(search, "linked_uploads", lambda key: [u1])

    assert _fetch(bot) is SENTINEL
    assert fakes.try_calls == [u1.key]
    assert fakes.matching_calls == 0
    assert fakes.direct_calls == []


def test_unavailable_linked_upload_excluded_later(monkeypatch, bot, fakes) -> None:
    u1 = _track("yt", "u1")
    query = parse_query("5opka pekarnya")
    monkeypatch.setattr(search, "linked_uploads", lambda key: [u1])
    monkeypatch.setattr(search, "origin_query", lambda key: query)
    fakes.unavailable.add(u1.key)

    with pytest.raises(bot.TrackError):
        _fetch(bot)

    assert fakes.matching_calls == 1
    [(q, count, exclude)] = fakes.direct_calls
    assert u1.key in exclude
    assert q == query


def test_linked_upload_track_error_moves_on_m2r3(monkeypatch, bot, fakes) -> None:
    u1 = _track("yt", "u1")
    u2 = _track("yt", "u2")
    monkeypatch.setattr(search, "linked_uploads", lambda key: [u1, u2])
    fakes.too_long.add(u1.key)

    assert _fetch(bot) is SENTINEL
    assert fakes.try_calls == [u1.key, u2.key]


def test_linked_upload_track_error_reaches_d2(monkeypatch, bot, fakes) -> None:
    u1 = _track("yt", "u1")
    query = parse_query("5opka pekarnya")
    monkeypatch.setattr(search, "linked_uploads", lambda key: [u1])
    monkeypatch.setattr(search, "origin_query", lambda key: query)
    fakes.too_long.add(u1.key)

    with pytest.raises(bot.TrackError):
        _fetch(bot)

    assert fakes.matching_calls == 1
    [(q, count, exclude)] = fakes.direct_calls
    assert u1.key in exclude


def test_no_match_lists_uploads_without_download_d2(monkeypatch, bot, fakes) -> None:
    u2, u3 = _track("yt", "u2"), _track("sc", "u3")
    query = parse_query("5opka pekarnya")
    monkeypatch.setattr(search, "origin_query", lambda key: query)
    fakes.direct_result = [u2, u3]

    with pytest.raises(bot.NoAudioMatch) as exc_info:
        _fetch(bot)

    assert exc_info.value.uploads == [u2, u3]
    assert exc_info.value.query == query.raw
    assert u2.key not in fakes.try_calls
    assert u3.key not in fakes.try_calls
    assert fakes.try_calls == []


def test_origin_unknown_uses_catalog_artist_title(monkeypatch, bot, fakes) -> None:
    monkeypatch.setattr(search, "origin_query", lambda key: None)

    with pytest.raises(bot.TrackError):
        _fetch(bot)

    [(q, _, _)] = fakes.direct_calls
    assert q == parse_query("5opka Pekarnya")


@pytest.mark.parametrize("result", [[], [_track("yt", "long", duration=5000)]])
def test_nothing_found_is_plain_track_error(bot, fakes, result) -> None:
    fakes.direct_result = result

    with pytest.raises(bot.TrackError) as exc_info:
        _fetch(bot)

    assert not isinstance(exc_info.value, bot.NoAudioMatch)
    assert "couldn't find this track" in str(exc_info.value)


ORIGINAL = names.OriginalName("YOASOBI", "群青", "iTunes JP")
ORIGINAL_NAME = ("YOASOBI", "群青")


def test_original_name_searched_before_linked_uploads_d5(monkeypatch, bot, fakes) -> None:
    u1 = _track("yt", "u1")
    monkeypatch.setattr(search, "linked_uploads", lambda key: [u1])
    fakes.original = ORIGINAL
    fakes.matching_by_name[ORIGINAL_NAME] = SENTINEL

    assert _fetch(bot) is SENTINEL
    assert fakes.try_calls == []
    assert fakes.matching_names == [ORIGINAL_NAME]


def test_no_original_name_keeps_m2_order_ac7(monkeypatch, bot, fakes) -> None:
    u1 = _track("yt", "u1")
    monkeypatch.setattr(search, "linked_uploads", lambda key: [u1])

    assert _fetch(bot) is SENTINEL
    assert fakes.try_calls == [u1.key]
    assert fakes.matching_calls == 0


def test_original_name_miss_falls_back_to_linked_then_english_d5(monkeypatch, bot, fakes) -> None:
    u1 = _track("yt", "u1")
    monkeypatch.setattr(search, "linked_uploads", lambda key: [u1])
    fakes.original = ORIGINAL
    fakes.unavailable.add(u1.key)
    fakes.matching_by_name[ORIGINAL_NAME] = None
    fakes.matching_result = SENTINEL

    assert _fetch(bot) is SENTINEL
    assert fakes.matching_names == [ORIGINAL_NAME, None]
    assert fakes.try_calls == [u1.key]


def test_linked_upload_already_taken_by_name_search_not_retried(monkeypatch, bot, fakes) -> None:
    u1, u2 = _track("yt", "u1"), _track("yt", "u2")
    monkeypatch.setattr(search, "linked_uploads", lambda key: [u1, u2])
    fakes.original = ORIGINAL
    fakes.matching_by_name[ORIGINAL_NAME] = None
    original_matching = bot.download_matching

    async def matching_taking_u1(meta, workdir, taken=None, name=None):
        if name:
            taken.add(u1.key)  # the name search already used this upload
        return await original_matching(meta, workdir, taken, name)

    monkeypatch.setattr(bot, "download_matching", matching_taking_u1)

    assert _fetch(bot) is SENTINEL
    assert fakes.try_calls == [u2.key]


def test_original_name_never_reaches_tags(monkeypatch, bot, fakes) -> None:
    fakes.original = ORIGINAL
    fakes.matching_by_name[ORIGINAL_NAME] = None
    fakes.matching_result = SENTINEL

    assert _fetch(bot) is SENTINEL
    assert fakes.matching_names == [ORIGINAL_NAME, None]
    assert [(m.artist, m.title) for m in fakes.matching_metas] == [("5opka", "Pekarnya")] * 2


def test_original_name_track_error_moves_on_s10r1(monkeypatch, bot, fakes) -> None:
    u1 = _track("yt", "u1")
    monkeypatch.setattr(search, "linked_uploads", lambda key: [u1])
    fakes.original = ORIGINAL
    fakes.matching_raises.add(ORIGINAL_NAME)

    assert _fetch(bot) is SENTINEL
    assert fakes.try_calls == [u1.key]
    assert fakes.matching_names == [ORIGINAL_NAME]


def test_original_name_track_error_reaches_d2(monkeypatch, bot, fakes) -> None:
    fakes.original = ORIGINAL
    fakes.matching_raises.add(ORIGINAL_NAME)
    fakes.matching_by_name[None] = None
    fakes.direct_result = [_track("yt", "u2")]

    with pytest.raises(bot.NoAudioMatch):
        _fetch(bot)

    assert fakes.matching_names == [ORIGINAL_NAME, None]
