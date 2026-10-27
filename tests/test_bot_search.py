"""bot.py's search wiring: the duration filter, the failure text and the shared pick logic."""

import importlib
from types import ModuleType

import pytest

import search


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch, tmp_path) -> ModuleType:
    # bot.py builds its file-id cache in the working directory at import.
    monkeypatch.chdir(tmp_path)
    return importlib.import_module("bot")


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
