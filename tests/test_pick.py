"""pick_confident(): auto-pick only the result the user clearly meant; otherwise None (ask). Pure, no network."""

from search import parse_query, pick_confident


def test_noise_query_auto_picks(make_track):
    up = make_track("yt", "u", "The Weeknd - Blinding Lights (Official Video)", "The Weeknd", 200)
    assert pick_confident(parse_query("blinding lights lyrics"), [up]) is up

    cat = make_track("it", "1", "Pekarnya", "5opka", 200)
    assert pick_confident(parse_query("5opka пекарня"), [cat]) is cat


def test_two_artists_ask(make_track):
    it = make_track("it", "1", "Bohemian Rhapsody", "Queen", 355)
    dz = make_track("dz", "2", "Bohemian Rhapsody", "Panic! At The Disco", 354)
    assert pick_confident(parse_query("bohemian rhapsody"), [it, dz]) is None

    # No song is named in the query, so nothing is auto-picked.
    get_lucky = make_track("it", "3", "Get Lucky", "Daft Punk", 248)
    assert pick_confident(parse_query("daft punk"), [get_lucky]) is None


def test_wrong_version_not_picked(make_track):
    live = make_track("yt", "u", "Queen - Bohemian Rhapsody (Live Aid 1985)", "Queen", 360)
    assert pick_confident(parse_query("queen bohemian rhapsody"), [live]) is None
    assert pick_confident(parse_query("queen bohemian rhapsody live"), [live]) is live


def test_remix_query_picks_only_a_remix_d1(make_track):
    original = make_track("it", "1", "Bangarang", "Skrillex", 215)
    remix = make_track("dz", "2", "Bangarang (Remix)", "Skrillex", 230)
    assert pick_confident(parse_query("skrillex bangarang remix"), [original, remix]) is remix
    assert pick_confident(parse_query("skrillex bangarang remix"), [original]) is None
