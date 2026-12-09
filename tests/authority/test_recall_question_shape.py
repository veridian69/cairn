"""The question-shape rule recall applies before reading anything."""

import time

import pytest

from cairn.authority.recall_pipeline import _QUESTION_OPENERS, question_shaped

OPENERS = sorted(_QUESTION_OPENERS)


def test_opener_set_is_exactly_the_decided_list() -> None:
    assert _QUESTION_OPENERS == frozenset(
        "who whom whose what when where why how which is are was were do does "
        "did can could should would will has have had".split()
    )


@pytest.mark.parametrize("opener", OPENERS)
def test_each_opener_makes_a_question(opener: str) -> None:
    assert question_shaped(f"{opener} the nightly backup runs at two")
    assert question_shaped(f"{opener.upper()} the nightly backup runs at two")
    assert question_shaped(f"{opener.capitalize()}")


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        # By the mark, whatever the first word.
        ("The nightly backup runs at two?", True),
        ("nightly backup time ?  ", True),
        ("?", True),
        # Contractions of an opener with a clitic.
        ("What's the backup time", True),
        ("who's on call this week", True),
        ("Where's the PostgreSQL speed gate set", True),
        ("how's the release going", True),
        ("When's PR 9104 merging", True),
        ("What’s the backup time", True),
        ("who'd approve the merge", True),
        ("what're the gates", True),
        # Leading punctuation and quotes around the first word.
        ('"What is the port', True),
        ("(how the cache warms", True),
        ("  \t\n What is the port  \n", True),
        # Statements.
        ("The nightly backup runs at a set time.", False),
        ("May 2026 release notes", False),
        ("may the backup run twice", False),
        ("Might as well keep the cache", False),
        ("Shall-grade requirements list", False),
        ("Am I on call is tracked here", False),
        ("Don't deploy on Fridays", False),
        ("Cannot reach the PostgreSQL host", False),
        ("Isn't it", False),
        ("What-if analysis of the backup", False),
        ("whatever the cache holds", False),
        ("Showing what the backup does", False),
        ("The deploy is what we discussed when the gate failed", False),
        ("  The nightly backup runs at two.  ", False),
        ("PR 9104 merged on 3 December 2026", False),
        ("v0.7.13 changed how recall ranks", False),
        # Non-ASCII text.
        ("Wann läuft das nächtliche Backup", False),
        ("Die Sicherung läuft um zwei Uhr?", True),
        ("Ἀθῆναι is the capital", False),
        ("¿Qué hora es", False),
        ("Zürich office opens at eight", False),
        # Empty and blank are validation's business.
        ("", False),
        ("   \n\t", False),
    ],
)
def test_question_shape_table(query: str, expected: bool) -> None:
    assert question_shaped(query) is expected


def test_long_input_is_linear() -> None:
    # One giant word, one giant run of spaces and a long sentence: each is a
    # single pass. Quadratic work on these sizes would take minutes.
    size = 4_000_000
    inputs = ["a" * size, " " * size + "x", "the cache " * (size // 10), "'" * size]
    start = time.perf_counter()
    assert [question_shaped(text) for text in inputs] == [False] * 4
    assert question_shaped("what " + "a" * size)
    assert question_shaped("a" * size + "?")
    assert time.perf_counter() - start < 5
