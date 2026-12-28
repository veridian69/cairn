"""The dreaming report's counts, on facts with a known answer."""

from __future__ import annotations

import json
import random
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pytest

from cairn.authority import lexical
from cairn.authority.recall_pipeline import _near_duplicate, _polarity
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.operations.dreaming_report import BATCH, Counts, Fact, count

NOW = datetime(2026, 12, 27, 3, 0, 0, tzinfo=UTC)
KILN = (
    "The north kiln in hall seven fires stoneware glaze at cone ten "
    "every second Tuesday morning before the studio opens for visitors"
)


def _fact(name: str, body: str | None, *, days: float = 1, **fields: object) -> Fact:
    fact = Fact(
        fact_id=name,
        scope=("acme", "[]"),
        recorded_at=canonical_timestamp(NOW - timedelta(days=days)),
        writer="spike",
        size=len(body.encode()) if body is not None else 3,
        body=body,
        ends=False,
        has_subject=False,
        has_questions=False,
        has_statements=False,
    )
    return replace(fact, **fields)  # type: ignore[arg-type]


def _all(*facts: Fact) -> Counts:
    return count(facts, now=NOW)["all"]


def test_an_empty_store_counts_nothing() -> None:
    report = count([], now=NOW)
    assert list(report) == ["all", "days_30", "days_7"]
    assert all(c.facts == 0 and c.writers == {} for c in report.values())


def test_periods_go_by_when_a_fact_was_recorded() -> None:
    report = count(
        [
            _fact("a", "one", days=1),
            _fact("b", "two", days=8),
            _fact("c", "x", days=31),
        ],
        now=NOW,
    )
    assert [c.facts for c in report.values()] == [3, 2, 1]


def test_long_facts_and_their_statements() -> None:
    found = _all(
        _fact("a", "x" * 399),
        _fact("b", "x" * 400),
        _fact("c", "é" * 200, has_statements=True),
    )
    assert (found.long, found.long_without_statements) == (2, 1)


def test_a_duplicate_is_an_earlier_fact_of_the_same_scope_and_polarity() -> None:
    first = _fact("a", KILN, days=9)
    found = _all(first, _fact("b", KILN + " again"))
    assert (found.duplicates_same_writer, found.duplicates_other_writer) == (1, 0)
    found = _all(first, _fact("b", KILN, writer="val"))
    assert (found.duplicates_same_writer, found.duplicates_other_writer) == (0, 1)
    for other in (
        _fact("b", KILN, scope=("acme", '[["project","x"]]')),
        _fact("b", KILN + " not"),
        _fact("b", "The south kiln is cold"),
    ):
        found = _all(first, other)
        assert (found.duplicates_same_writer, found.duplicates_other_writer) == (0, 0)


def test_a_duplicate_counts_in_the_period_of_the_later_fact() -> None:
    report = count([_fact("a", KILN, days=40), _fact("b", KILN, days=10)], now=NOW)
    assert [c.duplicates_same_writer for c in report.values()] == [1, 1, 0]


def test_the_shortcut_finds_what_comparing_every_pair_finds() -> None:
    chance = random.Random(1068)
    words = [f"word{n}" for n in range(60)]
    facts: list[Fact] = []
    for n in range(300):
        if facts and chance.random() < 0.5:
            tokens = (chance.choice(facts).body or "").split()
            for _ in range(chance.randrange(4)):
                tokens[chance.randrange(len(tokens))] = chance.choice(words)
        else:
            tokens = chance.choices(words, k=chance.randrange(1, 40))
        facts.append(
            _fact(
                f"{n:04}",
                " ".join(tokens),
                days=20 - n / 100,
                writer=chance.choice(["spike", "val"]),
            )
        )
    same = other = 0
    for at, later in enumerate(facts):
        writers = {
            earlier.writer
            for earlier in facts[:at]
            if _near_duplicate(
                lexical.counts(later.body or "").keys(),
                lexical.counts(earlier.body or "").keys(),
                later.body or "",
                earlier.body or "",
                _polarity(later.body or ""),
                _polarity(earlier.body or ""),
            )
        }
        same += later.writer in writers
        other += bool(writers) and later.writer not in writers
    assert same > 20 and other > 5
    found = _all(*facts)
    assert (found.duplicates_same_writer, found.duplicates_other_writer) == (
        same,
        other,
    )


def test_a_body_without_words_duplicates_only_an_equal_one() -> None:
    found = _all(_fact("a", "?!", days=3), _fact("b", "?!", days=2), _fact("c", "!!"))
    assert found.duplicates_same_writer == 1


def test_progress_groups_and_what_may_be_outdated() -> None:
    found = _all(
        _fact("a", "PR 7220012 is open", days=5),
        _fact("b", "Next for pull request #07220012: review", days=4),
        _fact("c", "Progress on issue 7220012, then PR 7220099", days=3, ends=True),
        _fact("d", "PR 7220012 merged", days=2),
        # No status word, another scope, and a group of two.
        _fact("e", "PR 7220012 has a long title"),
        _fact("f", "PR 7220012 is open", scope=("other", "[]")),
        _fact("g", "PR 7220099 is open"),
        _fact("h", "PR 7220099 is done"),
    )
    assert found.progress_groups == 1
    assert found.progress_facts == 4
    assert found.largest_progress_group == 4
    # Not the newest, and not the one that ends.
    assert found.possibly_outdated == 2


def test_a_group_counts_in_a_period_by_its_facts_there() -> None:
    report = count(
        [
            _fact("a", "Issue 7220007 open", days=20),
            _fact("b", "Issue 7220007 in work", days=3),
            _fact("c", "Issue 7220007 done", days=2),
        ],
        now=NOW,
    )
    week = report["days_7"]
    assert (week.progress_groups, week.progress_facts) == (1, 2)
    assert (week.largest_progress_group, week.possibly_outdated) == (3, 1)


def test_an_unreadable_body_is_counted_and_compared_with_nothing() -> None:
    found = _all(_fact("a", None, size=500), _fact("b", None, size=500))
    assert (found.facts, found.unreadable, found.long) == (2, 2, 2)
    assert (found.duplicates_same_writer, found.progress_groups) == (0, 0)


def test_writers() -> None:
    writers = _all(
        _fact("a", "one", has_subject=True),
        _fact("b", "x" * 400, has_questions=True),
        _fact("c", "three", writer="val"),
    ).writers
    assert asdict(writers["spike"]) == {
        "facts": 2,
        "long": 1,
        "without_subject": 1,
        "without_questions": 1,
    }
    assert writers["val"].facts == 1


def test_a_report_names_no_body_scope_or_fact() -> None:
    fact = _fact("fact-identity", "PR 7220012 open marzipan", scope=("realmname", "[]"))
    text = json.dumps({k: asdict(v) for k, v in count([fact], now=NOW).items()})
    for private in ("fact-identity", "marzipan", "realmname"):
        assert private not in text


def test_a_pause_that_raises_stops_the_run() -> None:
    class Stop(Exception):
        pass

    def stop() -> None:
        raise Stop

    with pytest.raises(Stop):
        count([_fact(f"{n:03}", "one") for n in range(BATCH)], now=NOW, pause=stop)
