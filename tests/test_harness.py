"""Checks for the test harness itself: the offline guard and the Track factory."""

import pytest

import catalog
import sources


def test_offline_guard_blocks_youtube_and_itunes():
    with pytest.raises(AssertionError):
        sources.SOURCES["yt"].search("q", 1)
    with pytest.raises(AssertionError):
        catalog._itunes("q", 1)


def test_make_track_builds_track(make_track):
    track = make_track()
    assert track.key == "yt:x"
    assert track.url == "https://example.invalid/yt/x"
