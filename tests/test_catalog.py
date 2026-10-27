"""Checks for catalog.merge_catalog and search_catalog: rank interleaving, same-song dedupe and provider failures."""

import catalog
from catalog import merge_catalog


def test_merge_interleaves_and_drops_same_song(make_track):
    a1 = make_track(source="it", id="1", title="Alpha", artist="Artist One")
    a2 = make_track(source="it", id="2", title="Beta", artist="Artist Two")
    b1 = make_track(source="dz", id="3", title="Gamma", artist="Artist Three")
    assert merge_catalog([[a1, a2], [b1]]) == [a1, b1, a2]

    it = make_track(source="it", id="10", title="Gunjou", artist="YOASOBI", duration=250)
    dz = make_track(source="dz", id="11", title="Gunjou", artist="YOASOBI", duration=252)
    assert merge_catalog([[it], [dz]]) == [it]


def test_one_failing_catalog_keeps_the_other(make_track, monkeypatch):
    def broken(q, n):
        raise RuntimeError("down")

    t = make_track(source="dz", id="1", title="T", artist="A")
    monkeypatch.setattr(catalog, "PROVIDERS", {"iTunes": broken, "Deezer": lambda q, n: [t]})
    assert catalog.search_catalog("q", 5) == [t]
