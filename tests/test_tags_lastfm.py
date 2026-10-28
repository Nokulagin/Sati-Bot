"""Offline checks for the Last.fm tag provider, against canned Last.fm JSON; the api_key must never leak."""

import logging

import httpx
import pytest

import metadata

KEY = "SECRETKEY"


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


FILLER_ROUTES = {
    "itunes.apple.com/search": {"results": []},
    "api.deezer.com/search": {"data": []},
    "musicbrainz.org/ws/2/recording": {"recordings": []},
}


def install(monkeypatch, routes):
    """Patch metadata.http.get; routes maps a URL substring to a body, an exception to raise, or a function of params.

    Providers not listed in routes answer with an empty "no match" body. Returns the calls.
    """
    calls = []
    routes = {**routes, **{part: body for part, body in FILLER_ROUTES.items() if part not in routes}}
    monkeypatch.setattr(metadata.time, "sleep", lambda _seconds: None)  # MusicBrainz rate limit

    def fake(url, params=None, headers=None, timeout=None):
        calls.append((url, params, headers))
        for part, body in routes.items():
            if part in url:
                if callable(body):
                    body = body(params)
                if isinstance(body, Exception):
                    raise body
                return FakeResponse(body)
        raise AssertionError(f"unexpected request to {url}")

    monkeypatch.setattr(metadata.http, "get", fake)
    return calls


def lastfm(search, info):
    """A Last.fm route that answers track.search with ``search`` and track.getInfo with ``info``."""
    return lambda params: {"track.search": search, "track.getInfo": info}[params["method"]]


TRACK = {"name": "Lemon", "artist": "Kenshi Yonezu", "url": "https://www.last.fm/music/x/_/Lemon"}
SEARCH = {"results": {"trackmatches": {"track": [TRACK]}}}
INFO = {
    "track": {
        "duration": "255000",
        "album": {
            "artist": "Kenshi Yonezu",
            "title": "Lemon - Single",
            "image": [
                {"#text": "https://lastfm.freetls.fastly.net/i/u/34s/small.png", "size": "small"},
                {"#text": "https://lastfm.freetls.fastly.net/i/u/300x300/big.png", "size": "extralarge"},
                {"#text": "https://lastfm.freetls.fastly.net/i/u/300x300/" + metadata.LASTFM_PLACEHOLDER + ".png", "size": "mega"},
                {"#text": "", "size": ""},
            ],
            "@attr": {"position": "3"},
        },
        "toptags": {"tag": [{"name": "j-pop"}, {"name": "japanese"}]},
    }
}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("LASTFM_API_KEY", KEY)
    monkeypatch.delenv("GENIUS_ACCESS_TOKEN", raising=False)


@pytest.mark.parametrize("value", [None, "  "])
def test_lastfm_skipped_without_key(monkeypatch, caplog, value):
    if value is None:
        monkeypatch.delenv("LASTFM_API_KEY")
    else:
        monkeypatch.setenv("LASTFM_API_KEY", value)
    calls = install(monkeypatch, {})
    with caplog.at_level(logging.DEBUG):
        assert metadata.find_metadata("Kenshi Yonezu", "Lemon", 255) is None
    assert calls and not any("audioscrobbler" in url for url, _, _ in calls)
    assert not any("Last.fm" in r.getMessage() for r in caplog.records)


def test_lastfm_match_fields(monkeypatch):
    calls = install(monkeypatch, {"audioscrobbler": lastfm(SEARCH, INFO)})
    meta = metadata.find_metadata("Kenshi Yonezu", "Lemon", 255)
    assert meta.provider == "Last.fm"
    assert (meta.title, meta.artist) == ("Lemon", "Kenshi Yonezu")
    assert meta.album == "Lemon - Single"
    assert meta.album_artist == "Kenshi Yonezu"
    assert meta.cover_url == "https://lastfm.freetls.fastly.net/i/u/300x300/big.png"
    assert meta.track_number == 3
    assert meta.genre == "j-pop"
    assert meta.duration == 255
    methods = [p["method"] for url, p, _ in calls if "audioscrobbler" in url]
    assert methods == ["track.search", "track.getInfo"]
    assert not any("musicbrainz" in url for url, _, _ in calls)


def test_lastfm_single_track_dict_is_wrapped(monkeypatch):
    search = {"results": {"trackmatches": {"track": TRACK}}}
    install(monkeypatch, {"audioscrobbler": lastfm(search, INFO)})
    meta = metadata.LastFm().lookup("Kenshi Yonezu", "Lemon", 255)
    assert meta is not None and meta.album == "Lemon - Single"


def test_lastfm_error_body_is_no_match(monkeypatch):
    error = {"error": 6, "message": "Track not found"}
    calls = install(monkeypatch, {"audioscrobbler": lastfm(error, INFO)})
    assert metadata.find_metadata("Kenshi Yonezu", "Lemon", 255) is None
    assert any("musicbrainz" in url for url, _, _ in calls)


def test_lastfm_info_error_keeps_search_fields(monkeypatch):
    install(monkeypatch, {"audioscrobbler": lastfm(SEARCH, {"error": 6, "message": "Track not found"})})
    meta = metadata.LastFm().lookup("Kenshi Yonezu", "Lemon", 255)
    assert meta is not None
    assert (meta.title, meta.artist, meta.provider) == ("Lemon", "Kenshi Yonezu", "Last.fm")
    assert meta.album is None and meta.genre is None and meta.cover_url is None


def test_lastfm_length_mismatch_rejected(monkeypatch):
    info = {"track": {**INFO["track"], "duration": "600000"}}
    install(monkeypatch, {"audioscrobbler": lastfm(SEARCH, info)})
    assert metadata.LastFm().lookup("Kenshi Yonezu", "Lemon", 255) is None


def test_lastfm_broken_info_keeps_search_fields(monkeypatch, caplog):
    install(monkeypatch, {"audioscrobbler": lastfm(SEARCH, {"nothing": 1})})
    with caplog.at_level(logging.INFO):
        meta = metadata.LastFm().lookup("Kenshi Yonezu", "Lemon", 255)
    assert meta is not None and meta.album is None
    assert any("details unavailable" in r.getMessage() and "KeyError" in r.getMessage() for r in caplog.records)


def test_lastfm_late_broken_info_sets_nothing_m3r1(monkeypatch, caplog):
    info = {"track": {**INFO["track"], "toptags": {"tag": [{"url": "x"}]}}}
    install(monkeypatch, {"audioscrobbler": lastfm(SEARCH, info)})
    with caplog.at_level(logging.INFO):
        meta = metadata.LastFm().lookup("Kenshi Yonezu", "Lemon", 255)
    assert meta is not None
    assert (meta.title, meta.artist) == ("Lemon", "Kenshi Yonezu")
    assert meta.duration is None
    assert meta.album is None and meta.album_artist is None
    assert meta.cover_url is None and meta.track_number is None and meta.genre is None
    assert any("details unavailable" in r.getMessage() and "KeyError" in r.getMessage() for r in caplog.records)


def test_lastfm_broken_info_still_rejects_other_length(monkeypatch):
    info = {"track": {**INFO["track"], "duration": "600000", "toptags": {"tag": [{"url": "x"}]}}}
    install(monkeypatch, {"audioscrobbler": lastfm(SEARCH, info)})
    assert metadata.LastFm().lookup("Kenshi Yonezu", "Lemon", 255) is None


def test_lastfm_key_never_in_logs_or_errors(monkeypatch, caplog):
    url = f"https://ws.audioscrobbler.com/2.0/?method=track.search&api_key={KEY}&format=json"
    calls = install(monkeypatch, {"audioscrobbler": status_error(url, 403)})
    with caplog.at_level(logging.DEBUG):
        assert metadata.find_metadata("Kenshi Yonezu", "Lemon", 255) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("Last.fm lookup failed" in r.getMessage() for r in warnings)
    for record in caplog.records:
        assert KEY not in record.getMessage()
        assert KEY not in repr(record.args)
    assert any("musicbrainz" in u for u, _, _ in calls)

    with pytest.raises(httpx.HTTPError) as caught:
        metadata.LastFm().lookup("Kenshi Yonezu", "Lemon", 255)
    assert KEY not in str(caught.value)
    assert str(caught.value) == "Last.fm request failed: HTTPStatusError 403"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


def test_lastfm_transport_error_is_sanitized(monkeypatch):
    install(monkeypatch, {"audioscrobbler": httpx.ConnectError(f"cannot reach ...api_key={KEY}")})
    with pytest.raises(httpx.HTTPError) as caught:
        metadata.LastFm().lookup("Kenshi Yonezu", "Lemon", 255)
    assert str(caught.value) == "Last.fm request failed: ConnectError"
    assert caught.value.__cause__ is None


def test_order_genius_itunes_deezer_lastfm_musicbrainz():
    assert [p.name for p in metadata.PROVIDERS] == ["Genius", "iTunes", "Deezer", "Last.fm", "MusicBrainz"]
