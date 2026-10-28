"""Offline checks for names.original_name: priority, deadline, cache and key-safe logging, with fake providers."""

import logging
import time

import httpx
import pytest

import names
from metadata import TrackMeta
from names import OriginalName

KEY = "it:1"
META = TrackMeta(title="Gunjou", artist="YOASOBI", duration=200)
ITUNES = OriginalName("YOASOBI", "群青", "iTunes JP")
GENIUS = OriginalName("ヨアソビ", "群青", "Genius")


@pytest.fixture(autouse=True)
def clear_cache():
    names._names.clear()
    names._skip_until.clear()
    yield
    names._names.clear()
    names._skip_until.clear()


def fake(result=None, delay=0.0, raises=None):
    calls = []

    def fn(*args):
        calls.append(args)
        if delay:
            time.sleep(delay)
        if raises:
            raise raises
        return result

    fn.calls = calls
    return fn


def install(monkeypatch, itunes, genius):
    monkeypatch.setattr(names, "itunes_original", itunes)
    monkeypatch.setattr(names, "genius_original", genius)


def test_native_catalog_title_skips_lookup(monkeypatch):
    it, ge = fake(ITUNES), fake(GENIUS)
    install(monkeypatch, it, ge)
    assert names.original_name(KEY, TrackMeta(title="群青", artist="YOASOBI")) is None
    assert not it.calls and not ge.calls
    assert not names._names


def test_itunes_wins_over_genius(monkeypatch):
    install(monkeypatch, fake(ITUNES), fake(GENIUS))
    assert names.original_name(KEY, META) == ITUNES


def test_genius_used_when_itunes_has_none(monkeypatch):
    install(monkeypatch, fake(None), fake(GENIUS))
    assert names.original_name(KEY, META) == GENIUS


def test_same_name_is_none(monkeypatch):
    install(monkeypatch, fake(OriginalName("YOASOBI", "Gunjou", "iTunes JP")), fake(None))
    assert names.original_name(KEY, META) is None
    assert KEY in names._names  # a cached None


def test_genius_considered_when_itunes_equals_catalog(monkeypatch):
    install(monkeypatch, fake(OriginalName("YOASOBI", "Gunjou", "iTunes JP")), fake(GENIUS))
    assert names.original_name(KEY, META) == GENIUS


def test_cyrillic_original_kept(monkeypatch):
    original = OriginalName("Земфира", "Хочешь?", "Genius")
    install(monkeypatch, fake(None), fake(original))
    assert names.original_name("gn:1", TrackMeta(title="Hochesh?", artist="Zemfira")) == original


def test_late_provider_is_skipped(monkeypatch):
    monkeypatch.setattr(names, "NAME_DEADLINE", 0.2)
    install(monkeypatch, fake(ITUNES, delay=1.0), fake(GENIUS))
    start = time.monotonic()
    assert names.original_name(KEY, META) == GENIUS
    assert time.monotonic() - start < 0.8
    assert KEY not in names._names


def test_answer_is_cached(monkeypatch):
    it, ge = fake(ITUNES), fake(GENIUS)
    install(monkeypatch, it, ge)
    assert names.original_name(KEY, META) == ITUNES
    assert names.original_name(KEY, META) == ITUNES
    assert len(it.calls) == 1 and len(ge.calls) == 1


def test_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(names, "_NAMES_MAX", 2)
    install(monkeypatch, fake(ITUNES), fake(None))
    for k in ("a", "b", "c"):
        names.original_name(k, META)
    assert list(names._names) == ["b", "c"]


def test_failure_logged_without_secrets(monkeypatch, caplog):
    token = "secret-token-123"
    monkeypatch.setenv("GENIUS_ACCESS_TOKEN", token)
    request = httpx.Request("GET", f"https://api.genius.com/search?access_token={token}")
    exc = httpx.HTTPStatusError(f"401 for {request.url} {token}", request=request, response=httpx.Response(401, request=request))
    install(monkeypatch, fake(ITUNES), fake(raises=exc))
    caplog.set_level(logging.INFO, "music-bot.names")

    assert names.original_name(KEY, META) in (None, ITUNES)

    assert caplog.records
    for record in caplog.records:
        assert token not in record.getMessage()
        assert token not in str(record.args)
        assert token not in (record.exc_text or "")
    assert any("HTTPStatusError 401" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


def test_failure_not_cached(monkeypatch):
    it, ge = fake(ITUNES), fake(raises=RuntimeError("boom"))
    install(monkeypatch, it, ge)
    names.original_name(KEY, META)
    assert KEY not in names._names
    names._skip_until.clear()  # the failed source is in backoff; this test is about the cache
    names.original_name(KEY, META)
    assert len(it.calls) == 2 and len(ge.calls) == 2


def test_failed_source_backed_off_m4r1(monkeypatch):
    it, ge = fake(raises=RuntimeError("down")), fake(GENIUS)
    install(monkeypatch, it, ge)
    assert names.original_name("it:A", META) == GENIUS
    assert names.original_name("it:B", META) == GENIUS
    assert len(it.calls) == 1  # not asked for key B
    assert len(ge.calls) == 2
    assert "it:B" not in names._names  # a skipped source counts as failed


def test_late_source_backed_off(monkeypatch):
    monkeypatch.setattr(names, "NAME_DEADLINE", 0.2)
    it, ge = fake(ITUNES, delay=0.5), fake(GENIUS)
    install(monkeypatch, it, ge)
    assert names.original_name("it:A", META) == GENIUS
    start = time.monotonic()
    assert names.original_name("it:B", META) == GENIUS
    assert time.monotonic() - start < 0.15
    assert len(it.calls) == 1 and len(ge.calls) == 2


def test_both_backed_off_returns_none_at_once(monkeypatch):
    it, ge = fake(ITUNES), fake(GENIUS)
    install(monkeypatch, it, ge)
    until = time.monotonic() + 60
    names._skip_until.update({"iTunes": until, "Genius": until})
    start = time.monotonic()
    assert names.original_name(KEY, META) is None
    assert time.monotonic() - start < names.NAME_DEADLINE / 4
    assert not it.calls and not ge.calls
    assert not names._names


def test_backoff_expires(monkeypatch):
    it, ge = fake(ITUNES), fake(GENIUS)
    install(monkeypatch, it, ge)
    names._skip_until["iTunes"] = time.monotonic() - 1
    assert names.original_name(KEY, META) == ITUNES
    assert len(it.calls) == 1

    monkeypatch.setattr(names, "NAME_BACKOFF", 0)
    it2 = fake(raises=RuntimeError("down"))
    install(monkeypatch, it2, ge)
    names.original_name("it:A", META)
    names.original_name("it:B", META)
    assert len(it2.calls) == 2
