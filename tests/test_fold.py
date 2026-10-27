"""Checks for metadata._fold and translit: Cyrillic, Latin and Japanese titles fold to the same key."""

from metadata import TrackMeta, _fold, artists_overlap, match_score, translit


def test_cyrillic_and_latin_fold_equal():
    for group in (
        ("Пекарня", "Pekarnya", "Pekarnja", "Pekarnia"),
        ("Хлеб", "Hleb", "Khleb"),
        ("Дмитрий", "Dmitry", "Dmitriy"),
        ("Щука", "Shchuka", "Schuka"),
    ):
        assert len({_fold(name) for name in group}) == 1, group


def test_latin_and_japanese_folds_unchanged():
    # The "j"→"y" collapse turns the old "gunjo" into "gunyo"; both spellings still fold alike.
    assert _fold("群青") == _fold("Gunjou") == _fold("Gunyou") == "gunyo"
    assert _fold("Daft Punk") == "daftpunk"
    assert _fold("YOASOBI") == "yoasobi"


def test_translit():
    assert translit("Кино") == "Kino"
    assert translit("Щука") == "Shchuka"
    assert translit("Ж") == "Zh"
    assert translit("объем ь") == "obem "
    assert translit("Ъ Ь") == " "
    assert translit("abc 123 群青") == "abc 123 群青"


def test_artists_overlap_cyrillic():
    assert artists_overlap("Кино", "Kino")


def test_match_score_cyrillic_title():
    assert match_score(TrackMeta(title="Pekarnya", artist="5opka"), 180, "5opka", "Пекарня", 181) > 0
