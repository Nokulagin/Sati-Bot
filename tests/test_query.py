"""Checks for search.parse_query and tokens: noise is removed, version words and real titles are kept."""

import time

import search
from search import parse_query, tokens


def test_noise_removed_versions_kept():
    cases = [
        ("Blinding Lights lyrics", "Blinding Lights", set()),
        ("Daft Punk - Get Lucky (Official Audio) HD", "Daft Punk - Get Lucky", set()),
        ("the weeknd blinding lights official video", "the weeknd blinding lights", set()),
        ("queen bohemian rhapsody live", "queen bohemian rhapsody live", {"live"}),
        ("5opka пекарня текст", "5opka пекарня", set()),
        ("Song (Live at Wembley)", "Song (Live at Wembley)", {"live"}),
        ("Artist - Song - official video", "Artist - Song", set()),
        ("Artist - Song | Official Music Video", "Artist - Song", set()),
        ("Song m/v", "Song", set()),
    ]
    for raw, text, versions in cases:
        query = parse_query(raw)
        assert query.text == text, raw
        assert query.versions == versions, raw
        assert "  " not in query.text, raw
        assert query.tokens == tuple(tokens(text)), raw
    assert parse_query("  padded  ").raw == "padded"
    assert tokens("5opka Пекарня") == tokens("5opka pekarnya")


def test_titles_with_noise_like_words_kept():
    for raw in ("Lana Del Rey Video Games", "Video Games", "Audio Slave", "Official Secrets"):
        assert parse_query(raw).text == raw
    assert parse_query("lyrics").text == "lyrics"
    for raw in ("Official", "Audio Video", "  Official Video HD "):
        assert parse_query(raw).text == raw.strip(), raw


def test_remix_is_a_request_d1():
    query = parse_query("skrillex bangarang remix")
    assert query.text == "skrillex bangarang remix"
    assert "remix" in query.tokens
    assert query.versions == {"remix"}

    query = parse_query("Bangarang (Remix) official video")
    assert query.text == "Bangarang (Remix)"
    assert query.versions == {"remix"}

    query = parse_query("Bangarang (Official Remix Video)")
    assert query.text == "Bangarang remix"
    assert query.versions == {"remix"}

    query = parse_query("bangarang remix official video")
    assert query.text == "bangarang remix"
    assert query.versions == {"remix"}


def test_unclosed_noise_bracket_removed():
    query = parse_query("Song (Official Video")
    assert query.text == "Song"

    query = parse_query("Bangarang (Official Remix Video")
    assert query.text == "Bangarang remix"
    assert query.versions == {"remix"}

    query = parse_query("Song (Live")
    assert query.text == "Song (Live"

    query = parse_query("Daft Punk - Get Lucky (Official Audio) HD")
    assert query.text == "Daft Punk - Get Lucky"


def test_long_query_capped_and_fast():
    start = time.perf_counter()
    q = parse_query("(lyrics " * 500)
    assert time.perf_counter() - start < 0.5
    assert len(q.raw) <= search.MAX_QUERY_CHARS


def test_short_query_unchanged_by_cap():
    raw = "a" * 199
    assert parse_query(raw).raw == raw
