"""The descriptor identifiers' control-character check is exactly Unicode
category Cc, proven over every code point against the earlier predicate.

If Python's Unicode database ever changed Cc membership, the exhaustive
comparison below would fail, naming the first code point that differs."""

import sys
import unicodedata

import pytest

from cairn.catalogue import descriptors
from cairn.catalogue.descriptors import _CONTROL, shape_failure


def _oracle(text: str) -> bool:
    """The check as it was before the precompiled pattern."""
    return any(unicodedata.category(char) == "Cc" for char in text)


def _new(text: str) -> bool:
    return _CONTROL.search(text) is not None


def test_every_code_point_is_judged_as_the_oracle_judges_it() -> None:
    differing = [
        point
        for point in range(sys.maxunicode + 1)
        if _oracle(chr(point)) != _new(chr(point))
    ]
    assert differing == [], f"first differing code point U+{differing[0]:04X}"
    assert sys.maxunicode == 0x10FFFF
    # Cc has been 65 code points; if that changes, so must this module.
    assert sum(_oracle(chr(p)) for p in range(sys.maxunicode + 1)) == 65


@pytest.mark.parametrize(
    "text",
    [
        "",
        "plain-id.v2",
        "tab\there",
        "nbsp\u00a0and\u0085nel",
        "del\x7f",
        "zero width\u200bjoiner",
        "surrogate \ud800 alone",
        "emoji \U0001f600 and \x9f",
        "\u2028line separator",
        "\ufeffbom",
    ],
)
def test_mixed_strings_are_judged_as_the_oracle_judges_them(text: str) -> None:
    assert _new(text) == _oracle(text)


def test_shape_failure_refuses_a_control_character_in_an_identifier() -> None:
    assert shape_failure("s", ("What is this about?",), ("ok-id",)) is False
    for bad in ("a\x00b", "a\x1fb", "a\x7fb", "a\x85b", "a\x9fb"):
        assert shape_failure("s", ("What is this about?",), (bad,)) is True
    # Not Cc: a no-break space and a line separator are allowed, as before.
    for good in ("a\u00a0b", "a\u2028b"):
        assert shape_failure("s", ("What is this about?",), (good,)) is False
    assert descriptors.MAX_IDENTIFIERS == 16
