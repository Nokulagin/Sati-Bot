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


def test_close_different_songs_ask_ac4(make_track):
    a = make_track("it", "1", "Let It Be", "The Beatles", 243)
    b = make_track("it", "2", "Let It Be Me", "The Beatles", 150)
    assert pick_confident(parse_query("the beatles let it be"), [a, b]) is None


def test_clear_winner_picked(make_track):
    a = make_track("it", "1", "Let It Be", "The Beatles", 243)
    b = make_track("it", "2", "Hey Jude", "The Beatles", 431)
    assert pick_confident(parse_query("the beatles let it be"), [a, b]) is a


def test_two_uploads_of_one_song_not_ambiguous(make_track):
    first = make_track("yt", "u1", "Kill Ebola - Pit of Despair", "Kill Ebola", 200)
    second = make_track("yt", "u2", "Kill Ebola - Pit of Despair (Lyrics)", "fan", 201)
    assert pick_confident(parse_query("kill ebola pit of despair"), [first, second]) is first


def test_linked_upload_score_counts(make_track):
    import search

    a = make_track("it", "link-1", "Let It Be", "The Beatles", 243)
    b = make_track("it", "link-2", "Lass es sein", "The Beatles", 150)
    query = parse_query("the beatles let it be")
    assert pick_confident(query, [a, b]) is a  # no link yet: b scores low

    upload = make_track("yt", "lu", "The Beatles - Let It Be Me", "The Beatles", 150)
    search._remember_links(b.key, [upload])
    assert pick_confident(query, [a, b]) is None


def test_remix_query_still_picks_the_remix_d1(make_track):
    original = make_track("it", "1", "Bangarang", "Skrillex", 215)
    remix = make_track("dz", "2", "Bangarang (Remix)", "Skrillex", 230)
    assert pick_confident(parse_query("skrillex bangarang remix"), [original, remix]) is remix


def test_wrong_version_does_not_block_pick(make_track):
    studio = make_track("it", "1", "Bohemian Rhapsody", "Queen", 354)
    live = make_track("yt", "u", "Bohemian Rhapsody (Live Aid)", "Queen", 360)
    assert pick_confident(parse_query("queen bohemian rhapsody"), [studio, live]) is studio
