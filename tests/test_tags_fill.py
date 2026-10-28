"""D4: Genius's fields win and the next matching provider fills its gaps; catalog picks never ask providers."""

import logging

import httpx
import metadata
from metadata import Provider, TrackMeta


class Fake(Provider):
    def __init__(self, name, result=None, error=None, enabled=True):
        self.name = name
        self.result = result
        self.error = error
        self._enabled = enabled
        self.calls = []

    def enabled(self):
        return self._enabled

    def lookup(self, artist, title, duration):
        self.calls.append((artist, title, duration))
        if self.error:
            raise self.error
        return self.result


def genius_meta(**extra):
    fields = dict(
        title="Lemon", artist="Kenshi Yonezu", cover_url="https://genius/cover.jpg", year="2018", provider="Genius"
    )
    fields.update(extra)
    return TrackMeta(**fields)


def itunes_meta(**extra):
    fields = dict(
        title="Lemon (iTunes)", artist="Yonezu", album="Lemon", genre="J-Pop", track_number=3,
        cover_url="https://itunes/cover.jpg", year="2019", provider="iTunes",
    )
    fields.update(extra)
    return TrackMeta(**fields)


def deezer_meta(**extra):
    fields = dict(title="Lemon", artist="Kenshi Yonezu", album="Deezer Album", genre="Pop", provider="Deezer")
    fields.update(extra)
    return TrackMeta(**fields)


def install(monkeypatch, *providers):
    monkeypatch.setattr(metadata, "PROVIDERS", list(providers))


def test_genius_gaps_filled_from_next_match_d4(monkeypatch):
    install(monkeypatch, Fake("Genius", genius_meta()), Fake("iTunes", itunes_meta()))
    meta = metadata.find_metadata("kenshi yonezu", "lemon", 240)
    assert (meta.title, meta.artist) == ("Lemon", "Kenshi Yonezu")
    assert meta.cover_url == "https://genius/cover.jpg"
    assert meta.year == "2018"
    assert meta.genre == "J-Pop"
    assert meta.track_number == 3
    assert meta.album == "Lemon"
    assert meta.provider == "Genius"
    assert meta.filled_from == "iTunes"


def test_filler_searched_with_genius_names(monkeypatch):
    itunes = Fake("iTunes", itunes_meta())
    install(monkeypatch, Fake("Genius", genius_meta()), itunes)
    metadata.find_metadata("yonezu", "lemon lyrics", 240)
    assert itunes.calls == [("Kenshi Yonezu", "Lemon", 240)]


def test_failing_filler_skipped(monkeypatch, caplog):
    itunes = Fake("iTunes", error=httpx.ConnectError("down"))
    deezer = Fake("Deezer", deezer_meta())
    install(monkeypatch, Fake("Genius", genius_meta()), itunes, deezer)
    with caplog.at_level(logging.WARNING, logger="music-bot.metadata"):
        meta = metadata.find_metadata("a", "b", 100)
    assert meta.provider == "Genius"
    assert meta.album == "Deezer Album"
    assert meta.filled_from == "Deezer"
    assert "iTunes lookup failed for 'Kenshi Yonezu' - 'Lemon'" in caplog.text


def test_only_one_filler_used(monkeypatch):
    deezer = Fake("Deezer", deezer_meta())
    install(monkeypatch, Fake("Genius", genius_meta()), Fake("iTunes", itunes_meta(genre=None)), deezer)
    meta = metadata.find_metadata("a", "b", 100)
    assert meta.filled_from == "iTunes"
    assert meta.genre is None
    assert deezer.calls == []


def test_genius_fields_never_overwritten(monkeypatch):
    genius = genius_meta(album="Genius Album", track_number=1)
    install(monkeypatch, Fake("Genius", genius), Fake("iTunes", itunes_meta()))
    meta = metadata.find_metadata("a", "b", 100)
    assert (meta.album, meta.track_number) == ("Genius Album", 1)
    assert meta.genre == "J-Pop"


def test_no_filler_returns_genius_as_is(monkeypatch):
    install(monkeypatch, Fake("Genius", genius_meta()), Fake("iTunes", None), Fake("Deezer", None))
    meta = metadata.find_metadata("a", "b", 100)
    assert meta == genius_meta()
    assert meta.filled_from is None


def test_disabled_filler_not_called(monkeypatch):
    itunes = Fake("iTunes", itunes_meta(), enabled=False)
    install(monkeypatch, Fake("Genius", genius_meta()), itunes, Fake("Deezer", deezer_meta()))
    meta = metadata.find_metadata("a", "b", 100)
    assert itunes.calls == []
    assert meta.filled_from == "Deezer"


def test_non_genius_base_not_filled(monkeypatch):
    genius = Fake("Genius", genius_meta(), enabled=False)
    deezer = Fake("Deezer", deezer_meta())
    install(monkeypatch, genius, Fake("iTunes", itunes_meta(album=None)), deezer)
    meta = metadata.find_metadata("a", "b", 100)
    assert meta.provider == "iTunes"
    assert meta.filled_from is None
    assert meta.album is None
    assert genius.calls == [] and deezer.calls == []


def test_no_match_anywhere(monkeypatch):
    install(monkeypatch, Fake("Genius", None), Fake("iTunes", None))
    assert metadata.find_metadata("a", "b", 100) is None


def test_catalog_meta_never_asks_providers_d4(monkeypatch, tmp_path):
    boom = [Fake("Genius", error=AssertionError("asked Genius")), Fake("iTunes", error=AssertionError("asked iTunes"))]
    install(monkeypatch, *boom)
    monkeypatch.setattr(metadata, "_write_tags", lambda mp3, meta, cover: None)
    meta = TrackMeta(title="Song", artist="Artist", album="Album", provider="iTunes")
    tagged = metadata.enrich(tmp_path / "a.mp3", {"id": "x", "title": "Artist - Song"}, None, tmp_path, meta=meta)
    assert tagged.provider == "iTunes"
    assert tagged.album == "Album"
    assert all(p.calls == [] for p in boom)


def test_enrich_logs_gaps_from(monkeypatch, tmp_path, caplog):
    install(monkeypatch, Fake("Genius", genius_meta(cover_url=None)), Fake("iTunes", itunes_meta(cover_url=None)))
    monkeypatch.setattr(metadata, "_write_tags", lambda mp3, meta, cover: None)
    info = {"id": "vid1", "title": "Kenshi Yonezu - Lemon", "duration": 240}
    with caplog.at_level(logging.INFO, logger="music-bot.metadata"):
        tagged = metadata.enrich(tmp_path / "a.mp3", info, None, tmp_path)
    assert tagged.provider == "Genius"
    assert "from Genius (gaps from iTunes)" in caplog.text
