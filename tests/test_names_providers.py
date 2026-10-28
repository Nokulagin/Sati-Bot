"""Offline checks for names.itunes_original and names.genius_original against canned iTunes and Genius JSON."""

import httpx
import pytest

import metadata
import names
from metadata import TrackMeta
from names import OriginalName, genius_original, itunes_original


class Calls(list):
    """Recorded (url, params, headers) tuples; .timeouts holds each request's timeout."""

    def __init__(self):
        super().__init__()
        self.timeouts = []


class FakeResponse:
    def __init__(self, data, status: int = 200):
        self._data, self.status = data, status

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status >= 400:
            request = httpx.Request("GET", "https://api.genius.com/search")
            raise httpx.HTTPStatusError("error", request=request, response=httpx.Response(self.status, request=request))


def install(monkeypatch, *responses, status: int = 200):
    """Patch metadata.http.get to return the canned JSON bodies in order; returns the recorded (url, params, headers)."""
    calls, queue = Calls(), list(responses)

    def fake(url, params=None, headers=None, timeout=None):
        calls.append((url, params, headers))
        calls.timeouts.append(timeout)
        return FakeResponse(queue.pop(0), status)

    monkeypatch.setattr(metadata.http, "get", fake)
    return calls


def itunes_json(*tracks):
    results = [
        {"wrapperType": "track", "trackId": i, "trackName": name, "artistName": artist, "trackTimeMillis": millis}
        for i, (name, artist, millis) in enumerate(tracks, 1)
    ]
    return {"resultCount": len(results), "results": results}


def genius_json(*songs):
    hits = [
        {"type": "song", "result": {"id": i, "title": title, "primary_artist": {"name": artist}}}
        for i, (title, artist) in enumerate(songs, 1)
    ]
    return {"response": {"hits": hits}}


GUNJOU = TrackMeta(title="Gunjou", artist="YOASOBI", duration=248)


def test_itunes_by_id_jp_names(monkeypatch):
    calls = install(monkeypatch, itunes_json(("群青", "YOASOBI", 248000)))
    assert itunes_original("it:1", GUNJOU) == OriginalName("YOASOBI", "群青", "iTunes JP")
    assert len(calls) == 1
    url, params, _ = calls[0]
    assert url == "https://itunes.apple.com/lookup"
    assert params["id"] == "1" and params["country"] == "jp" and params["lang"] == "ja_jp"


def test_itunes_latin_in_jp_store_is_none_without_search(monkeypatch):
    calls = install(monkeypatch, itunes_json(("Bohemian Rhapsody", "Queen", 354000)))
    meta = TrackMeta(title="Bohemian Rhapsody", artist="Queen", duration=354)
    assert itunes_original("it:2", meta) is None
    assert len(calls) == 1


def test_itunes_not_in_jp_store_searches(monkeypatch):
    calls = install(
        monkeypatch,
        itunes_json(),
        itunes_json(("群青", "YOASOBI", 300000), ("群青", "YOASOBI", 248000)),
    )
    assert itunes_original("it:1", GUNJOU) == OriginalName("YOASOBI", "群青", "iTunes JP")
    assert [c[0] for c in calls] == ["https://itunes.apple.com/lookup", "https://itunes.apple.com/search"]
    params = calls[1][1]
    assert params["term"] == "YOASOBI Gunjou" and params["entity"] == "song" and params["limit"] == 10
    assert params["country"] == "jp" and params["lang"] == "ja_jp"


def test_itunes_deezer_key_searches(monkeypatch):
    calls = install(monkeypatch, itunes_json(("群青", "YOASOBI", 248000)))
    assert itunes_original("dz:5", GUNJOU) == OriginalName("YOASOBI", "群青", "iTunes JP")
    assert [c[0] for c in calls] == ["https://itunes.apple.com/search"]


def test_genius_without_token_makes_no_request(monkeypatch):
    monkeypatch.delenv("GENIUS_ACCESS_TOKEN", raising=False)
    assert genius_original(GUNJOU) is None


def test_genius_token_only_in_header(monkeypatch):
    monkeypatch.setenv("GENIUS_ACCESS_TOKEN", "secret-token-123")
    calls = install(monkeypatch, genius_json(("群青 (Gunjou)", "YOASOBI")))
    genius_original(GUNJOU)
    url, params, headers = calls[0]
    assert "secret-token-123" not in url
    assert "secret-token-123" not in repr(params)
    assert headers == {"Authorization": "Bearer secret-token-123"}


def test_genius_skips_translation_pages(monkeypatch):
    monkeypatch.setenv("GENIUS_ACCESS_TOKEN", "t")
    install(
        monkeypatch,
        genius_json(("Kenshi Yonezu - Lemon (English Translation)", "Genius English Translations"),
                    ("Lemon", "米津玄師 (Kenshi Yonezu)")),
    )
    meta = TrackMeta(title="Lemon", artist="Kenshi Yonezu", duration=255)
    assert genius_original(meta) == OriginalName("米津玄師", "Lemon", "Genius")


def test_genius_bracket_alternative(monkeypatch):
    monkeypatch.setenv("GENIUS_ACCESS_TOKEN", "t")
    install(monkeypatch, genius_json(("群青 (Gunjou)", "YOASOBI")))
    assert genius_original(GUNJOU) == OriginalName("YOASOBI", "群青", "Genius")


def test_genius_western_song_is_none(monkeypatch):
    monkeypatch.setenv("GENIUS_ACCESS_TOKEN", "t")
    install(monkeypatch, genius_json(("Bohemian Rhapsody", "Queen")))
    assert genius_original(TrackMeta(title="Bohemian Rhapsody", artist="Queen", duration=354)) is None


def test_genius_http_error_propagates(monkeypatch):
    monkeypatch.setenv("GENIUS_ACCESS_TOKEN", "t")
    install(monkeypatch, {}, status=401)
    with pytest.raises(httpx.HTTPStatusError):
        genius_original(GUNJOU)


def test_name_requests_use_short_timeout(monkeypatch):
    monkeypatch.setenv("GENIUS_ACCESS_TOKEN", "x")
    calls = install(monkeypatch, itunes_json(), itunes_json(), genius_json())
    itunes_original("it:1", GUNJOU)  # lookup, then search
    genius_original(GUNJOU)
    assert [c[0] for c in calls] == [
        "https://itunes.apple.com/lookup",
        "https://itunes.apple.com/search",
        "https://api.genius.com/search",
    ]
    assert calls.timeouts == [names.NAME_REQUEST_TIMEOUT] * 3
