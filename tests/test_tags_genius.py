"""Offline checks for the Genius tag provider in metadata.find_metadata, against canned Genius and iTunes JSON."""

import logging

import httpx
import pytest

import metadata

TOKEN = "sekret-genius-token"


class FakeResponse:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


def status_error(url: str, status: int = 500) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError("error", request=request, response=httpx.Response(status, request=request))


# D4: a Genius match has gaps, so the next providers are asked to fill them; by default they find nothing.
FILLER_ROUTES = {
    "itunes.apple.com/search": {"results": []},
    "api.deezer.com/search": {"data": []},
    "musicbrainz.org/ws/2/recording": {"recordings": []},
}


def install(monkeypatch, routes):
    """Patch metadata.http.get; routes maps a URL substring to a body, or an exception to raise. Returns the calls.

    Providers not listed in routes answer with an empty "no match" body.
    """
    calls = []
    routes = {**routes, **{part: body for part, body in FILLER_ROUTES.items() if part not in routes}}
    monkeypatch.setattr(metadata.time, "sleep", lambda _seconds: None)  # MusicBrainz rate limit

    def fake(url, params=None, headers=None, timeout=None):
        calls.append((url, params, headers))
        for part, body in routes.items():
            if part in url:
                if isinstance(body, Exception):
                    raise body
                return FakeResponse(body)
        raise AssertionError(f"unexpected request to {url}")

    monkeypatch.setattr(metadata.http, "get", fake)
    return calls


def song(title="Lemon", artist="米津玄師 (Kenshi Yonezu)", id=1, **extra):
    result = {
        "id": id,
        "title": title,
        "primary_artist": {"name": artist},
        "song_art_image_url": "https://images.genius.com/lemon.jpg",
        "release_date_components": {"year": 2018, "month": 2, "day": 14},
    }
    result.update(extra)
    return result


def search_body(*songs):
    return {"response": {"hits": [{"type": "song", "result": s} for s in songs]}}


DETAILS = {
    "response": {
        "song": {
            "album": {"name": "Lemon", "artist": {"name": "米津玄師"}},
            "release_date": "2018-02-14",
        }
    }
}

ITUNES = {
    "results": [
        {"trackName": "Lemon", "artistName": "Kenshi Yonezu", "collectionName": "iTunes Album", "trackTimeMillis": 255000}
    ]
}


@pytest.fixture(autouse=True)
def token(monkeypatch):
    monkeypatch.setenv("GENIUS_ACCESS_TOKEN", TOKEN)


@pytest.mark.parametrize("value", [None, "  "])
def test_genius_skipped_without_token(monkeypatch, caplog, value):
    if value is None:
        monkeypatch.delenv("GENIUS_ACCESS_TOKEN")
    else:
        monkeypatch.setenv("GENIUS_ACCESS_TOKEN", value)
    calls = install(monkeypatch, {"itunes.apple.com/search": ITUNES})
    with caplog.at_level(logging.DEBUG):
        meta = metadata.find_metadata("Kenshi Yonezu", "Lemon", 255)
    assert meta is not None and meta.provider == "iTunes"
    assert calls and all(url.startswith("https://itunes.apple.com/search") for url, _, _ in calls)
    assert not any("Genius" in r.getMessage() for r in caplog.records)


def test_genius_first_with_token(monkeypatch):
    calls = install(
        monkeypatch,
        {"api.genius.com/search": search_body(song()), "api.genius.com/songs/1": DETAILS},
    )
    meta = metadata.find_metadata("Kenshi Yonezu", "Lemon", 255)
    assert meta.provider == "Genius"
    assert meta.artist == "米津玄師"
    assert meta.title == "Lemon"
    assert meta.cover_url == "https://images.genius.com/lemon.jpg"
    assert meta.year == "2018"
    assert meta.album == "Lemon"
    assert meta.album_artist == "米津玄師"
    assert meta.filled_from is None
    assert [url for url, _, _ in calls[:2]] == ["https://api.genius.com/search", "https://api.genius.com/songs/1"]
    # iTunes is asked only as a filler for Genius's gaps, with Genius's names.
    itunes = [params for url, params, _ in calls if "itunes" in url]
    assert itunes == [{"term": "米津玄師 Lemon", "entity": "song", "limit": 10}]


def test_genius_english_credit_matches_native_artist(monkeypatch):
    install(monkeypatch, {"api.genius.com/search": search_body(song()), "api.genius.com/songs/1": DETAILS})
    meta = metadata.find_metadata("Kenshi Yonezu", "Lemon", None)
    assert meta.provider == "Genius"
    assert meta.artist == "米津玄師"


def test_genius_translation_page_skipped(monkeypatch):
    translation = song(title="Lemon (English Translation)", artist="Genius English Translations", id=2)
    install(
        monkeypatch,
        {
            "api.genius.com/search": search_body(translation, song(id=1)),
            "api.genius.com/songs/1": DETAILS,
        },
    )
    meta = metadata.find_metadata("Kenshi Yonezu", "Lemon", None)
    assert meta.provider == "Genius"
    assert meta.title == "Lemon"
    assert meta.artist == "米津玄師"


def test_genius_translation_page_alone_falls_through(monkeypatch):
    translation = song(title="Lemon (English Translation)", artist="Genius English Translations", id=2)
    install(monkeypatch, {"api.genius.com/search": search_body(translation), "itunes.apple.com/search": ITUNES})
    assert metadata.find_metadata("Kenshi Yonezu", "Lemon", 255).provider == "iTunes"


def test_genius_default_cover_ignored(monkeypatch):
    placeholder = song(song_art_image_url="https://assets.genius.com/images/default_cover_image.png")
    install(monkeypatch, {"api.genius.com/search": search_body(placeholder), "api.genius.com/songs/1": DETAILS})
    meta = metadata.find_metadata("Kenshi Yonezu", "Lemon", None)
    assert meta.provider == "Genius"
    assert meta.cover_url is None


def test_genius_year_from_release_date_when_components_null(monkeypatch):
    install(
        monkeypatch,
        {
            "api.genius.com/search": search_body(song(release_date_components=None)),
            "api.genius.com/songs/1": DETAILS,
        },
    )
    assert metadata.find_metadata("Kenshi Yonezu", "Lemon", None).year == "2018"


def test_genius_null_album_is_safe(monkeypatch):
    body = {"response": {"song": {"album": None, "release_date": None}}}
    install(monkeypatch, {"api.genius.com/search": search_body(song()), "api.genius.com/songs/1": body})
    meta = metadata.find_metadata("Kenshi Yonezu", "Lemon", None)
    assert meta.provider == "Genius"
    assert meta.album is None and meta.album_artist is None
    assert meta.year == "2018"


def test_genius_details_failure_keeps_search_fields(monkeypatch, caplog):
    install(
        monkeypatch,
        {
            "api.genius.com/search": search_body(song()),
            "api.genius.com/songs/1": status_error("https://api.genius.com/songs/1"),
        },
    )
    with caplog.at_level(logging.DEBUG):
        meta = metadata.find_metadata("Kenshi Yonezu", "Lemon", None)
    assert meta.provider == "Genius"
    assert meta.artist == "米津玄師"
    assert meta.year == "2018"
    assert meta.cover_url == "https://images.genius.com/lemon.jpg"
    assert meta.album is None
    infos = [r for r in caplog.records if r.levelno == logging.INFO and "Genius details unavailable" in r.getMessage()]
    assert len(infos) == 1
    assert infos[0].args == (1, "HTTPStatusError")
    assert TOKEN not in infos[0].getMessage()


def test_genius_token_only_in_header_and_never_logged(monkeypatch, caplog):
    calls = install(
        monkeypatch,
        {
            "api.genius.com/search": status_error("https://api.genius.com/search"),
            "itunes.apple.com/search": ITUNES,
        },
    )
    with caplog.at_level(logging.DEBUG):
        meta = metadata.find_metadata("Kenshi Yonezu", "Lemon", 255)
    assert meta.provider == "iTunes"
    assert any(r.levelno == logging.WARNING and "Genius lookup failed" in r.getMessage() for r in caplog.records)
    for record in caplog.records:
        assert TOKEN not in record.getMessage()
        assert TOKEN not in repr(record.args)
    for url, params, headers in calls:
        assert TOKEN not in url
        assert TOKEN not in repr(params)
    genius = [c for c in calls if "genius" in c[0]]
    assert genius[0][2] == {"Authorization": f"Bearer {TOKEN}"}


def test_malformed_body_does_not_raise(monkeypatch, caplog):
    calls = install(monkeypatch, {"api.genius.com/search": {"meta": {"status": 200}}, "itunes.apple.com/search": ITUNES})
    with caplog.at_level(logging.DEBUG):
        meta = metadata.find_metadata("Kenshi Yonezu", "Lemon", 255)
    assert meta.provider == "iTunes"
    assert any("Genius lookup failed" in r.getMessage() for r in caplog.records)
    assert any("itunes" in url for url, _, _ in calls)
