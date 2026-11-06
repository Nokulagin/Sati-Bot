"""Offline checks for album search: iTunes plus Deezer (plain and by artist/album), merged and ranked."""

import logging
import threading

import httpx
import pytest

import albums
import metadata
import search
from albums import Album


class FakeResponse:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


def dz(id, title, artist, nb_tracks, record_type="album"):
    return {
        "id": id,
        "title": title,
        "nb_tracks": nb_tracks,
        "record_type": record_type,
        "cover_xl": f"https://cdn.example.invalid/{id}/1000x1000.jpg",
        "artist": {"name": artist},
    }


ASTERIA_ALBUM = dz(1137442541, "7 DAYS TO DIE", "Asteria", 20)
FIELD_QUERY = 'artist:"asteria" album:"7 days to die"'

PLAIN = {
    "ebola": [dz(1, "Angry Ai", "Kill Ebola", 11, "ep")],
    "dmtboy": [dz(2, "SUCK IT!", "Dmtboy", 13)],
    "diklor": [dz(3, "Cuentos de la selva (audiolibro)", "Voces Narradas", 29), dz(4, "SPAM", "diklor", 6, "ep")],
    "heptaknot": [dz(5, "funny guy style", "Heptaknot", 11)],
    "asteria": [
        dz(6, "ASTERIA VOL. 1", "Asteria", 12),
        dz(7, "PARTY4LIFE", "Asteria", 13),
        dz(8, "SCARLET ASHES", "Asteria", 3, "ep"),
        dz(9, "Some Single", "Asteria", 1, "single"),
    ],
}


def deezer_answer(q: str):
    if q.startswith("artist:"):
        return {"data": [ASTERIA_ALBUM], "total": 1} if q == FIELD_QUERY else {"data": [], "total": 0}
    for key, data in PLAIN.items():
        if key in q:
            return {"data": data, "total": len(data)}
    return {"data": [], "total": 0}


class Net:
    """Fake metadata.http.get answering by URL and params; counts requests."""

    def __init__(self, itunes=None, deezer=deezer_answer, dz_album=None, dz_tracks=None, itunes_lookup=None):
        self.itunes = itunes if itunes is not None else {"results": []}
        self.deezer = deezer
        self.dz_album = dz_album
        self.dz_tracks = dz_tracks
        self.itunes_lookup = itunes_lookup
        self.calls: list[tuple[str, dict]] = []
        self._lock = threading.Lock()

    def __call__(self, url, params=None, **kw):
        with self._lock:
            self.calls.append((url, params))
        if "itunes.apple.com/search" in url:
            return self._answer(self.itunes)
        if "itunes.apple.com/lookup" in url:
            return self._answer(self.itunes_lookup)
        if "api.deezer.com/search/album" in url:
            return self._answer(self.deezer(params["q"]) if callable(self.deezer) else self.deezer)
        if "api.deezer.com/album/" in url:  # "/tracks" first: it also contains "/album/"
            return self._answer(self.dz_tracks if url.endswith("/tracks") else self.dz_album)
        raise AssertionError(f"unexpected request {url}")

    @staticmethod
    def _answer(body):
        if isinstance(body, Exception):
            raise body
        return FakeResponse(body)


def install(monkeypatch, **kw) -> Net:
    net = Net(**kw)
    monkeypatch.setattr(metadata.http, "get", net)
    return net


def itunes_album(id, name, artist, tracks):
    return {
        "collectionId": id,
        "collectionName": name,
        "artistName": artist,
        "trackCount": tracks,
        "releaseDate": "2024-05-01T07:00:00Z",
        "artworkUrl100": "https://img.example.invalid/100x100bb.jpg",
    }


@pytest.mark.parametrize(
    "query, expected",
    [
        ("asteria - 7 days to die", "7 DAYS TO DIE"),
        ("kill ebola - angry ai", "Angry Ai"),
        ("dmtboy - suck it", "SUCK IT!"),
        ("diklor - spam", "SPAM"),
        ("heptaknot - funny guy style", "funny guy style"),
        ("asteria 7 days to die", "7 DAYS TO DIE"),
    ],
)
def test_d6_user_album_found_first(monkeypatch, query, expected):
    install(monkeypatch)
    result = albums.search_albums(query, 10)
    assert result[0].title == expected
    assert result[0].provider == "Deezer"
    assert result[0].id.startswith("dz:")


def test_d6_deezer_album_fields(monkeypatch):
    install(monkeypatch)
    top = albums.search_albums("asteria - 7 days to die", 10)[0]
    assert top == Album(
        id="dz:1137442541",
        title="7 DAYS TO DIE",
        artist="Asteria",
        year=None,
        track_count=20,
        cover_url="https://cdn.example.invalid/1137442541/1000x1000.jpg",
        provider="Deezer",
    )


def test_album_search_itunes_down_keeps_deezer(monkeypatch, caplog):
    install(monkeypatch, itunes=httpx.ConnectError("down"))
    with caplog.at_level(logging.WARNING, logger="music-bot.albums"):
        result = albums.search_albums("dmtboy - suck it", 10)
    assert [a.title for a in result] == ["SUCK IT!"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and warnings[0].startswith("iTunes album search failed")


def test_album_search_all_failed_raises(monkeypatch):
    install(monkeypatch, itunes=httpx.ConnectError("down"), deezer=lambda q: httpx.ConnectError("down"))
    with pytest.raises(search.SearchFailed):
        albums.search_albums("kill ebola - angry ai", 10)


def test_album_search_deezer_error_body_is_failure(monkeypatch, caplog):
    install(monkeypatch, deezer=lambda q: {"error": {"code": 4}})
    with caplog.at_level(logging.WARNING, logger="music-bot.albums"):
        result = albums.search_albums("kill ebola - angry ai", 10)
    assert result == []
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    deezer_calls = 1 + len(albums.album_splits("kill ebola - angry ai"))
    assert len(warnings) == deezer_calls
    assert all(w.startswith("Deezer") for w in warnings)

    install(monkeypatch, itunes=httpx.ConnectError("down"), deezer=lambda q: {"error": {"code": 4}})
    with pytest.raises(search.SearchFailed):
        albums.search_albums("kill ebola - angry ai", 10)


def test_album_search_same_album_kept_once(monkeypatch):
    install(
        monkeypatch,
        itunes={"results": [itunes_album(111, "Angry Ai - EP", "Kill Ebola", 5)]},
    )
    result = albums.search_albums("kill ebola - angry ai", 10)
    assert len(result) == 1
    assert result[0].provider == "iTunes"
    assert result[0].id == "111"


def test_deezer_single_dropped(monkeypatch):
    install(monkeypatch)
    titles = [a.title for a in albums.search_albums("asteria", 10)]
    assert "Some Single" not in titles
    assert "SCARLET ASHES" in titles

    data = [dz(1, "One", "A", 1), dz(2, "Two", "A", 8, "single"), dz(3, "Three", "A", 8), {"title": "no id", "nb_tracks": 9}]
    install(monkeypatch, deezer=lambda q: {"data": data})
    assert [a.id for a in albums._deezer_albums("a", 10)] == ["dz:3"]


def test_deezer_error_body_raises(monkeypatch):
    install(monkeypatch, deezer=lambda q: {"error": {"code": 4}})
    with pytest.raises(LookupError):
        albums._deezer_albums("x", 5)


def test_album_splits_examples():
    assert albums.album_splits("asteria 7 days to die") == [
        ("asteria", "7 days to die"),
        ("asteria 7", "days to die"),
        ("asteria 7 days", "to die"),
    ]
    assert albums.album_splits("diklor spam") == [("diklor", "spam")]
    assert albums.album_splits("spam") == []
    assert albums.album_splits("") == []
    # a separator wins over word splits, in both directions
    assert albums.album_splits("kill ebola - angry ai") == [("kill ebola", "angry ai"), ("angry ai", "kill ebola")]
    assert albums.album_splits("a | b - c") == [("a | b", "c"), ("c", "a | b")]  # " - " is tried first
    assert albums.album_splits("a | b") == [("a", "b"), ("b", "a")]
    assert albums.album_splits("asteria — 7 days") == [("asteria", "7 days"), ("7 days", "asteria")]
    # quotes are removed; a pair with an empty part is dropped
    assert albums.album_splits('"diklor" - "spam"') == [("diklor", "spam"), ("spam", "diklor")]
    assert albums.album_splits("lonely - ") == []


def test_helpers():
    assert albums.deezer_field_query("asteria", "7 days to die") == FIELD_QUERY
    assert albums.plain_title("Angry Ai - EP") == "Angry Ai"
    assert albums.plain_title("Song - Single") == "Song"
    assert albums.plain_title("Angry Ai") == "Angry Ai"


def test_merge_albums_ties_keep_call_order_and_low_scores_stay():
    q = search.parse_query("zzz qqq")
    a = Album("1", "Alpha", "Xenon", None, 5, None)
    b = Album("dz:2", "Beta", "Yodel", None, 5, None, "Deezer")
    c = Album("dz:3", "Alpha - EP", "Xenon", None, 5, None, "Deezer")  # same album as a
    assert albums.merge_albums(q, [[a], [b, c]], 10) == [a, b]
    assert albums.merge_albums(q, [[a], [b, c]], 1) == [a]


def test_album_search_request_count(monkeypatch):
    net = install(monkeypatch)
    albums.search_albums("asteria 7 days to die", 10)
    assert len(net.calls) <= 5
    assert len(net.calls) == 5


DZ_INFO = {
    "id": 1137442541,
    "title": "7 DAYS TO DIE",
    "artist": {"name": "Asteria"},
    "release_date": "2026-11-04",
    "genres": {"data": [{"name": "Dance"}]},
    "cover_xl": "https://cdn.example.invalid/1137442541/1000x1000.jpg",
    "nb_tracks": 3,
}
DZ_TRACKS = {
    "data": [
        {"title": "Three", "track_position": 1, "disk_number": 2, "duration": 180, "artist": {"name": "Guest"}},
        {"title": "Two", "track_position": 2, "disk_number": 1, "duration": 200},
        {"title": "One", "track_position": 1, "disk_number": 1, "duration": 150, "artist": {"name": "Asteria"}},
    ]
}


def test_deezer_album_tracks_metas(monkeypatch):
    net = install(monkeypatch, dz_album=DZ_INFO, dz_tracks=DZ_TRACKS)
    album, metas = albums.album_tracks("dz:1137442541")
    assert album == Album(
        id="dz:1137442541",
        title="7 DAYS TO DIE",
        artist="Asteria",
        year="2026",
        track_count=3,
        cover_url=DZ_INFO["cover_xl"],
        provider="Deezer",
    )
    assert [m.title for m in metas] == ["One", "Two", "Three"]
    assert [(m.disc_number, m.track_number) for m in metas] == [(1, 1), (1, 2), (2, 1)]
    assert [m.duration for m in metas] == [150, 200, 180]
    assert [m.artist for m in metas] == ["Asteria", "Asteria", "Guest"]  # missing artist falls back to the album's
    for m in metas:
        assert m.year == "2026"
        assert m.genre == "Dance"
        assert m.provider == "Deezer"
        assert m.album == "7 DAYS TO DIE"
        assert m.album_artist == "Asteria"
        assert m.cover_url == DZ_INFO["cover_xl"]
    assert [url for url, _ in net.calls] == [
        "https://api.deezer.com/album/1137442541",
        "https://api.deezer.com/album/1137442541/tracks",
    ]
    assert net.calls[1][1] == {"limit": 100}


def test_deezer_album_error_raises_lookup(monkeypatch):
    error = {"error": {"code": 800}}
    install(monkeypatch, dz_album=error, dz_tracks=DZ_TRACKS)
    with pytest.raises(LookupError, match="dz:1137442541"):
        albums.album_tracks("dz:1137442541")
    install(monkeypatch, dz_album=DZ_INFO, dz_tracks=error)
    with pytest.raises(LookupError, match="dz:1137442541"):
        albums.album_tracks("dz:1137442541")
    install(monkeypatch, dz_album=DZ_INFO, dz_tracks=httpx.ConnectError("down"))
    with pytest.raises(LookupError):
        albums.album_tracks("dz:1137442541")


def test_album_tracks_itunes_id_unchanged(monkeypatch):
    lookup = {
        "results": [
            {
                "wrapperType": "collection",
                "collectionName": "Album",
                "artistName": "Artist",
                "trackCount": 1,
                "releaseDate": "2024-05-01T07:00:00Z",
                "artworkUrl100": "https://img.example.invalid/100x100bb.jpg",
                "primaryGenreName": "Rock",
            },
            {"wrapperType": "track", "kind": "song", "trackName": "Song", "artistName": "Artist",
             "trackNumber": 1, "discNumber": 1, "trackTimeMillis": 123000},
        ]
    }
    net = install(monkeypatch, itunes_lookup=lookup)
    album, metas = albums.album_tracks("1440857781")
    assert net.calls == [("https://itunes.apple.com/lookup", {"id": "1440857781", "entity": "song"})]
    assert album.provider == "iTunes"
    assert album.id == "1440857781"
    assert [(m.title, m.provider, m.duration, m.genre) for m in metas] == [("Song", "iTunes", 123, "Rock")]


def test_album_cache_prefix():
    assert albums.album_cache_prefix("dz:1137442541") == "deezer:1137442541"
    assert albums.album_cache_prefix("1440857781") == "itunes:1440857781"


def test_catalog_album_items_cache_keys(monkeypatch, tmp_path):
    import importlib

    from metadata import TrackMeta

    monkeypatch.chdir(tmp_path)  # bot.py builds its file-id cache in the cwd at import
    bot = importlib.import_module("bot")
    dz_album = Album("dz:1137442541", "T", "A", None, 2, None, "Deezer")
    it_album = Album("123", "T", "A", None, 2, None)
    metas = [TrackMeta(title="a", artist="A", disc_number=1, track_number=1), TrackMeta(title="b", artist="A")]
    assert [i.cache_key for i in bot.catalog_album_items(dz_album, metas)] == [
        "deezer:1137442541:1-1",
        "deezer:1137442541:1-1",  # no numbers: disc 1, position i=1
    ]
    assert [i.cache_key for i in bot.catalog_album_items(it_album, metas)] == ["itunes:123:1-1", "itunes:123:1-1"]
