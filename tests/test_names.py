"""Checks for names.native_part and is_native: a track's own-script name is picked out of its title."""

import pytest

from names import is_native, native_part


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("群青 (Gunjou)", "群青"),
        ("米津玄師 (Kenshi Yonezu)", "米津玄師"),
        ("Хочешь? (Do You Want?)", "Хочешь?"),
        ("Do You Want? (Хочешь?)", "Хочешь?"),
        ("ハルジオン・Halzion", "ハルジオン"),
        ("恋はDOMINO!", "恋はDOMINO!"),
        ("群青 (TV Size)", "群青 (TV Size)"),
        ("Lemon", None),
        ("YOASOBI", None),
        ("", None),
    ],
)
def test_native_part(text, expected):
    assert native_part(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("群青", True),
        ("Хочешь", True),
        ("사랑", True),
        ("Café Del Mar", False),
        ("5opka", False),
        ("\uff2c\uff45\uff4d\uff4f\uff4e", False),  # fullwidth "Lemon"
        ("\uff78\uff9e\uff9d\uff7c\uff9e\uff6e\uff73", True),  # half-width katakana
        ("123 !?", False),
        ("", False),
    ],
)
def test_is_native(text, expected):
    assert is_native(text) is expected
