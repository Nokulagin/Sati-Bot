"""Checks that the yt-dlp search calls in sources.py carry a socket timeout, so hung searches end."""

import sources


def test_search_sets_socket_timeout(monkeypatch):
    seen = []

    class FakeYoutubeDL:
        def __init__(self, opts):
            seen.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            return {"entries": []}

    monkeypatch.setattr(sources.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    assert sources.SOURCES["yt"].search("q", 1) == []
    assert sources.SOURCES["sc"].search("q", 1) == []
    assert [o["socket_timeout"] for o in seen] == [10, 10]
