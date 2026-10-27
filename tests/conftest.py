"""Shared pytest harness: offline guard, import-time env setup and a Track factory."""

import os
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# bot.py reads BOT_TOKEN at import and calls load_dotenv(); keep tests off .env.
os.environ.setdefault("BOT_TOKEN", "1:x")

import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *a, **k: False

import yt_dlp  # noqa: E402

import metadata  # noqa: E402
import sources  # noqa: E402


def boom(*a, **k):
    raise AssertionError("network call in an offline test")


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any test that reaches the network via httpx or yt-dlp."""
    # Patch the attribute on the shared client; catalog and albums hold the same object.
    monkeypatch.setattr(metadata.http, "get", boom)
    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", boom)


@pytest.fixture
def make_track() -> Callable[..., sources.Track]:
    def factory(
        source: str = "yt",
        id: str = "x",
        title: str = "",
        artist: str = "",
        duration: int | None = None,
    ) -> sources.Track:
        return sources.Track(
            source=source,
            id=id,
            title=title,
            artist=artist,
            duration=duration,
            url=f"https://example.invalid/{source}/{id}",
        )

    return factory
