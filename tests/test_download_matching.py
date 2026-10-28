"""bot.download_matching: with a name (D5) only YouTube is searched under it; without, YouTube then SoundCloud."""

import asyncio
import importlib
from pathlib import Path
from types import ModuleType

import pytest

from metadata import TrackMeta
from sources import Track

SENTINEL = object()


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch, tmp_path) -> ModuleType:
    # bot.py builds its file-id cache in the working directory at import.
    monkeypatch.chdir(tmp_path)
    return importlib.import_module("bot")


class FakeSource:
    def __init__(self, key: str, results: list[Track]) -> None:
        self.key = key
        self.name = key
        self.results = results
        self.queries: list[str] = []

    def search(self, query: str, count: int) -> list[Track]:
        self.queries.append(query)
        return self.results


class Fakes:
    def __init__(self) -> None:
        self.yt = FakeSource("yt", [])
        self.sc = FakeSource("sc", [])
        self.downloads: list[tuple[str, TrackMeta | None]] = []


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, bot: ModuleType) -> Fakes:
    f = Fakes()

    async def fake_try_download(key, workdir, meta=None):
        f.downloads.append((key, meta))
        return SENTINEL

    monkeypatch.setattr(bot, "SOURCES", {"yt": f.yt, "sc": f.sc})
    monkeypatch.setattr(bot, "try_download", fake_try_download)
    return f


def test_name_search_uses_youtube_only(bot, fakes) -> None:
    meta = TrackMeta(title="Gunjou", artist="YOASOBI", duration=248)
    upload = Track("yt", "u1", "YOASOBI「群青」Official Music Video", "YOASOBI", 250, "https://example.com/yt/u1")
    fakes.yt.results = [upload]

    result = asyncio.run(bot.download_matching(meta, Path("."), name=("YOASOBI", "群青")))

    assert result is SENTINEL
    assert fakes.yt.queries == ["YOASOBI 群青"]
    assert fakes.sc.queries == []
    assert fakes.downloads == [(upload.key, meta)]


def test_without_name_unchanged(bot, fakes) -> None:
    meta = TrackMeta(title="Gunjou", artist="YOASOBI", duration=248)
    upload = Track("sc", "s1", "Gunjou", "YOASOBI", 248, "https://example.com/sc/s1")
    fakes.sc.results = [upload]

    result = asyncio.run(bot.download_matching(meta, Path(".")))

    assert result is SENTINEL
    assert fakes.yt.queries == ["YOASOBI Gunjou"]
    assert fakes.sc.queries == ["YOASOBI Gunjou"]
    assert fakes.downloads == [(upload.key, meta)]
