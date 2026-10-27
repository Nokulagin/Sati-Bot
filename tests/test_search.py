"""Checks for search.search_tracks with fake providers: failure isolation, deadline, fallback and concurrency."""

import threading
import time

import pytest

import catalog
import search
import sources
from search import SearchFailed, search_tracks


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


def provider(result=None, delay=0.0, exc=None):
    fake = FakeSource(result, delay, exc)
    return fake, fake.search


@pytest.fixture
def install(monkeypatch):
    def _install(itunes=None, deezer=None, yt=None, sc=None):
        itunes = itunes or FakeSource()
        deezer = deezer or FakeSource()
        yt = yt or FakeSource()
        sc = sc or FakeSource()
        monkeypatch.setattr(catalog, "PROVIDERS", {"iTunes": itunes.search, "Deezer": deezer.search})
        monkeypatch.setattr(sources, "SOURCES", {"yt": yt, "sc": sc})
        return itunes, deezer, yt, sc

    return _install


def test_failing_provider_does_not_hide_others(install, make_track):
    t = make_track(source="yt", id="1", title="Blinding Lights", artist="The Weeknd")
    install(itunes=FakeSource(exc=RuntimeError("down")), yt=FakeSource([t]))
    assert search_tracks("blinding lights", 5) == [t]


def test_all_failed_raises_search_failed(install):
    boom = RuntimeError("down")
    install(FakeSource(exc=boom), FakeSource(exc=boom), FakeSource(exc=boom), FakeSource(exc=boom))
    with pytest.raises(SearchFailed):
        search_tracks("blinding lights", 5)


def test_all_empty_returns_empty(install):
    install()
    assert search_tracks("blinding lights", 5) == []


def test_providers_run_concurrently(install, make_track):
    t = make_track(source="yt", id="1", title="Song", artist="Artist")
    install(FakeSource(delay=0.4), FakeSource(delay=0.4), FakeSource([t], delay=0.4))
    start = time.monotonic()
    assert search_tracks("song", 5) == [t]
    assert time.monotonic() - start < 0.9


def test_soundcloud_only_called_as_fallback(install, make_track):
    t = make_track(source="yt", id="1", title="Song", artist="Artist")
    _, _, _, sc = install(yt=FakeSource([t]))
    search_tracks("song", 5)
    assert sc.calls == []

    sc_track = make_track(source="sc", id="2", title="Song", artist="Artist")
    _, _, _, sc = install(yt=FakeSource(exc=RuntimeError("down")), sc=FakeSource([sc_track]))
    assert search_tracks("song", 5) == [sc_track]
    assert sc.calls == [("song", 5)]


def test_youtube_and_soundcloud_counts_are_capped(install):
    _, _, yt, sc = install()
    search_tracks("song", 40)
    assert yt.calls == [("song", search.YT_MAX_RESULTS)]
    assert sc.calls == [("song", search.YT_MAX_RESULTS)]


def test_late_youtube_does_not_block_catalogs(install, make_track, monkeypatch):
    monkeypatch.setattr(search, "SEARCH_DEADLINE", 0.2)
    t = make_track(source="it", id="1", title="Song", artist="Artist")
    _, _, _, sc = install(itunes=FakeSource([t]), yt=FakeSource(delay=1.0))
    start = time.monotonic()
    assert search_tracks("song", 5) == [t]
    assert time.monotonic() - start < 0.8
    assert len(sc.calls) == 1


def test_late_youtube_and_failing_soundcloud_with_failed_catalogs_raises(install, monkeypatch):
    monkeypatch.setattr(search, "SEARCH_DEADLINE", 0.2)
    boom = RuntimeError("down")
    install(FakeSource(exc=boom), FakeSource(exc=boom), FakeSource(delay=1.0), FakeSource(exc=boom))
    with pytest.raises(SearchFailed):
        search_tracks("song", 5)


def test_empty_youtube_with_failing_soundcloud_is_not_a_failure(install):
    install(yt=FakeSource(), sc=FakeSource(exc=RuntimeError("down")))
    assert search_tracks("song", 5) == []


def test_noise_query_sends_same_text(install):
    seen = []
    for q in ("blinding lights lyrics", "blinding lights"):
        it, dz, yt, _ = install()
        search_tracks(q, 5)
        seen.append((it.calls[0][0], dz.calls[0][0], yt.calls[0][0]))
    assert seen[0] == seen[1] == ("blinding lights",) * 3


def test_soundcloud_fallback_is_bounded(install, make_track, monkeypatch):
    monkeypatch.setattr(search, "FALLBACK_DEADLINE", 0.2)
    t = make_track(source="it", id="1", title="Song", artist="Artist")
    install(itunes=FakeSource([t]), sc=FakeSource(delay=1.0))
    start = time.monotonic()
    assert search_tracks("song", 5) == [t]
    assert time.monotonic() - start < 0.8


def test_late_soundcloud_counts_as_failed(install, monkeypatch):
    monkeypatch.setattr(search, "FALLBACK_DEADLINE", 0.2)
    boom = RuntimeError("down")
    install(FakeSource(exc=boom), FakeSource(exc=boom), FakeSource(exc=boom), FakeSource(delay=1.0))
    start = time.monotonic()
    with pytest.raises(SearchFailed):
        search_tracks("song", 5)
    assert time.monotonic() - start < 0.8


def test_link_store_uses_the_lock():
    results = []
    worker = threading.Thread(target=lambda: results.append(search.linked_uploads("it:1")))
    search._lock.acquire()
    try:
        worker.start()
        worker.join(0.1)
        assert worker.is_alive()
    finally:
        search._lock.release()
    worker.join(2)
    assert not worker.is_alive()
    assert results == [[]]


def test_link_store_concurrent_writes(make_track):
    track = make_track(source="yt", id="1", title="Song", artist="Artist")
    errors = []

    def write(n):
        try:
            for i in range(1000):
                search._remember_links(f"it:{n}-{i}", [track])
        except Exception as exc:
            errors.append(exc)

    search._links.clear()
    try:
        threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        assert errors == []
        assert len(search._links) <= 5000
    finally:
        search._links.clear()
