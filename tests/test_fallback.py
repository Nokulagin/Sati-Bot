"""Checks for the catalog-pick fallback in search: origin_query, fallback_uploads and direct_uploads."""

import time

import pytest

import catalog
import search
import sources
from search import direct_uploads, fallback_uploads, origin_query, parse_query, search_tracks


class FakeSource:
    """A Source stand-in whose search() records its calls and returns, sleeps or raises as told."""

    def __init__(self, result=None, delay=0.0, exc=None):
        self.result = result or []
        self.delay = delay
        self.exc = exc
        self.calls: list[tuple[str, int]] = []

    def search(self, query, count):
        self.calls.append((query, count))
        if self.delay:
            time.sleep(self.delay)
        if self.exc:
            raise self.exc
        return list(self.result)


@pytest.fixture
def install(monkeypatch):
    def _install(yt=None, sc=None, providers=None):
        yt = yt or FakeSource()
        sc = sc or FakeSource()
        monkeypatch.setattr(catalog, "PROVIDERS", providers or {})
        monkeypatch.setattr(sources, "SOURCES", {"yt": yt, "sc": sc})
        return yt, sc

    return _install


def test_fallback_uploads_best_first_d2(make_track):
    q = parse_query("5opka пекарня")
    other = make_track(source="yt", id="fb-other", title="Some Other Song", artist="x")
    best = make_track(source="yt", id="fb-best", title="5opka - Pekarnya", artist="5opka")
    excluded = make_track(source="yt", id="fb-excluded", title="5opka - Pekarnya", artist="5opka")
    dup = make_track(source="yt", id="fb-other", title="5opka - Pekarnya", artist="5opka")
    result = fallback_uploads(q, [other, excluded, best, dup], {excluded.key})
    assert result == [best, other]


def test_direct_uploads_searches_both_with_query_text(install):
    yt, sc = install()
    assert direct_uploads(parse_query("blinding lights lyrics"), 7) == []
    assert yt.calls == [("blinding lights", 7)]
    assert sc.calls == [("blinding lights", 7)]


def test_direct_uploads_one_failing_source(install, make_track, monkeypatch):
    q = parse_query("blinding lights")
    t_yt = make_track(source="yt", id="du-1", title="The Weeknd - Blinding Lights", artist="The Weeknd")
    t_sc = make_track(source="sc", id="du-2", title="The Weeknd - Blinding Lights", artist="The Weeknd")

    install(yt=FakeSource(exc=RuntimeError("down")), sc=FakeSource([t_sc]))
    assert direct_uploads(q, 5) == [t_sc]

    monkeypatch.setattr(search, "SEARCH_DEADLINE", 0.2)
    install(yt=FakeSource([t_yt]), sc=FakeSource([t_sc], delay=1.0))
    start = time.monotonic()
    assert direct_uploads(q, 5) == [t_yt]
    assert time.monotonic() - start < 0.8

    boom = RuntimeError("down")
    install(yt=FakeSource(exc=boom), sc=FakeSource(exc=boom))
    assert direct_uploads(q, 5) == []


def test_direct_uploads_remembers(install, make_track):
    a = make_track(source="yt", id="rm-1", title="Blinding Lights", artist="The Weeknd")
    b = make_track(source="sc", id="rm-2", title="Blinding Lights", artist="The Weeknd")
    install(yt=FakeSource([a]), sc=FakeSource([b]))
    result = direct_uploads(parse_query("blinding lights"), 5)
    assert {t.key for t in result} == {a.key, b.key}
    for t in result:
        assert sources.known_track(t.key) == t


def test_origin_query_recorded(install, make_track):
    it = make_track(source="it", id="1", title="Blinding Lights", artist="The Weeknd")
    assert it.key == "it:1"
    install(providers={"iTunes": lambda text, count: [it]})
    search_tracks("Blinding Lights lyrics", 5)
    origin = origin_query("it:1")
    assert origin is not None and origin.raw == "Blinding Lights lyrics"
    assert origin_query("it:unknown") is None
