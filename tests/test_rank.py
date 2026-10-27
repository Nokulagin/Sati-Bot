"""rank(): scoring, linking uploads to catalog tracks, ordering. Pure, no network."""

import pytest

import catalog
import search
from search import fits, linked_uploads, parse_query, rank, score_candidate


@pytest.fixture(autouse=True)
def clear_links() -> None:
    search._links.clear()


def test_youtube_only_song_listed_first(make_track):
    cat = [
        make_track("it", "1", "Ebola Song", "Someone Else", 200),
        make_track("dz", "2", "Despair Blues", "Other Band", 210),
    ]
    up = make_track("yt", "u", "Kill Ebola - Pit of Despair", "Kill Ebola", 180)
    result = rank(parse_query("kill ebola pit of despair lyrics"), cat, [up])
    assert result[0].track is up
    assert len(result) == 3


def test_upload_linked_to_catalog_under_other_script(make_track):
    cat = make_track("dz", "1", "Gunjou", "YOASOBI", 250)
    up = make_track("yt", "u", "YOASOBI「群青」Official Music Video", "Ayase", 248)
    result = rank(parse_query("群青"), [cat], [up])
    assert [c.track.key for c in result] == [cat.key]
    assert result[0].uploads == [up]
    assert linked_uploads(cat.key) == [up]
    assert catalog.is_catalog_key(result[0].track.key)


def test_cyrillic_upload_linked_to_latin_catalog_track(make_track):
    cat = make_track("it", "1", "Pekarnya", "5opka", None)
    up = make_track("yt", "u", "5opka - Пекарня", "chan", None)
    result = rank(parse_query("5opka пекарня"), [cat], [up])
    assert len(result) == 1
    assert result[0].track is cat
    assert result[0].uploads == [up]


def test_cyrillic_linking_with_equal_durations(make_track):
    cat = make_track("dz", "1", "Pekarnya", "5opka", 200)
    up = make_track("yt", "u", "5opka - Пекарня", "chan", 200)
    result = rank(parse_query("5opka пекарня"), [cat], [up])
    assert len(result) == 1 and result[0].uploads == [up]


def test_wrong_version_ranked_lower(make_track):
    studio = make_track("yt", "a", "Queen - Bohemian Rhapsody", "Queen")
    live = make_track("yt", "b", "Queen - Bohemian Rhapsody (Live)", "Queen")

    def score(query, t):
        return score_candidate(query, *search.describe_track(t), t.title)

    plain = parse_query("queen bohemian rhapsody")
    asked = parse_query("queen bohemian rhapsody live")
    assert score(plain, live) < score(plain, studio)
    assert score(asked, live) > score(asked, studio)
    assert [c.track for c in rank(plain, [], [live, studio])] == [studio, live]
    assert [c.track for c in rank(asked, [], [studio, live])] == [live, studio]


def test_remix_query_ranks_remix_first_d1(make_track):
    orig = make_track("yt", "a", "Skrillex - Bangarang", "Skrillex")
    remix = make_track("yt", "b", "Skrillex - Bangarang (Zedd Remix)", "Skrillex")
    result = rank(parse_query("skrillex bangarang remix"), [], [orig, remix])
    assert [c.track for c in result] == [remix, orig]


def test_scores_bounded_and_empty_query_scores_zero(make_track):
    q = parse_query("kill ebola pit of despair")
    for title in ("Kill Ebola - Pit of Despair", "Unrelated Thing", "Kill Ebola - Pit of Despair (Live)", ""):
        s = score_candidate(q, "Kill Ebola", title, title)
        assert 0.0 <= s <= 1.0
    empty = search.Query(raw="", text="", tokens=(), versions=frozenset())
    assert score_candidate(empty, "A", "B", "B") == 0.0
    assert fits(empty, "A", "B", "B") is False


def test_fits_exact_true_and_wrong_version_false():
    q = parse_query("daft punk get lucky")
    assert fits(q, "Daft Punk", "Get Lucky", "Daft Punk - Get Lucky")
    assert not fits(q, "Daft Punk", "Get Lucky (Live)", "Daft Punk - Get Lucky (Live)")
    assert not fits(q, "Daft Punk", "Get Lucky Now", "Get Lucky Now")


def test_linked_uploads_unknown_key_is_empty_and_a_copy(make_track):
    assert linked_uploads("nope:1") == []
    cat = make_track("dz", "1", "Gunjou", "YOASOBI", 250)
    up = make_track("yt", "u", "YOASOBI「群青」Official Music Video", "x", 248)
    rank(parse_query("群青"), [cat], [up])
    linked_uploads(cat.key).clear()
    assert linked_uploads(cat.key) == [up]


def test_link_store_is_bounded(make_track, monkeypatch):
    for i in range(5003):
        search._remember_links(f"dz:{i}", [])
    assert len(search._links) == 5000
    assert "dz:0" not in search._links and "dz:5002" in search._links


def test_upload_links_to_best_catalog_candidate_and_ties_go_to_earlier(make_track):
    a = make_track("it", "1", "Gunjou", "YOASOBI", 250)
    b = make_track("dz", "2", "Gunjou", "YOASOBI", 250)
    up = make_track("yt", "u", "YOASOBI - Gunjou", "x", 250)
    result = rank(parse_query("yoasobi gunjou"), [a, b], [up])
    assert [c.track for c in result] == [a, b]
    assert result[0].uploads == [up] and result[1].uploads == []
