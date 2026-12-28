"""The dreaming report's read of a PostgreSQL store: which facts are live,
what is read of each, the pages, and that a run writes nothing."""

from __future__ import annotations

import threading
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from support import catalogue_rows
from support.store import catalogue_store
from test_derive_descriptors import (
    CREDENTIAL_ID,
    NOW,
    PRINCIPAL_ID,
    STATEMENTS,
    Stub,
    _ingest,
    _run,
    _superuser,
    _transactions,
    data,
)

from cairn.authority.gate import Actor
from cairn.authority.mutations import CairnAuthority, Descriptors, InvalidateFacts
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import Committed
from cairn.operations import derive_descriptors as derive
from cairn.operations import dreaming_report
from cairn.operations.dreaming_report import Fact, read_facts
from cairn.runtime.dreaming import write_report
from cairn.runtime.logging import configure_logging
from cairn.screening import SecretScreen

__all__ = ["data"]  # the fixture

pytestmark = pytest.mark.postgres


def _read(data: Path, now: datetime = NOW) -> dict[str, Fact]:
    return {f.fact_id: f for f in read_facts(catalogue_store(data), now=now)}


def _set(data: Path, fact_id: str, column: str, value: object) -> None:
    """A stored value no writer of the product would leave behind here."""
    assert column in {"body", "valid_from", "valid_to", "recorded_at"}
    with _superuser(data) as connection:
        connection.execute("SET session_replication_role = replica")
        connection.execute(
            f"UPDATE cairn.facts SET {column} = %s WHERE fact_id = %s",
            (value, fact_id),
        )


def test_what_is_read_of_a_fact(data: Path) -> None:
    plain = _ingest(data, "The kiln is in hall B.")
    described = _ingest(
        data,
        "É" * 200,
        descriptor=Descriptors(subject="kiln", questions=("Where is the kiln?",)),
    )
    facts = _read(data)
    assert set(facts) == {plain, described}
    assert facts[plain] == Fact(
        fact_id=plain,
        scope=("acme", "[]"),
        recorded_at=canonical_timestamp(NOW),
        writer=str(PRINCIPAL_ID),
        size=22,
        body="The kiln is in hall B.",
        ends=False,
        has_subject=False,
        has_questions=False,
        has_statements=False,
    )
    long = facts[described]
    assert (long.size, long.has_subject, long.has_questions) == (400, True, True)


def test_a_statements_row_is_seen_and_another_recipe_is_not(data: Path) -> None:
    body = "The kiln in hall seven was relined with new brick. " * 9
    fact = _ingest(data, body)
    _run(data, Stub())
    assert _read(data)[fact].has_statements is False
    answer = derive.Answer(
        content='{"statements": ["The kiln in hall seven was relined with new brick."]}'
    )
    report = _run(data, Stub(answer), recipe=STATEMENTS)
    assert report.described == 1
    assert _read(data)[fact].has_statements is True


def test_only_live_facts_are_read(data: Path) -> None:
    kept = _ingest(data, "Kept.")
    gone = _ingest(data, "Gone.")
    ended, ends, later, future = (_ingest(data, f"Fact {n}.") for n in range(4))
    _set(data, ended, "valid_to", canonical_timestamp(NOW))
    _set(data, ends, "valid_to", canonical_timestamp(NOW + timedelta(seconds=1)))
    _set(data, later, "valid_from", canonical_timestamp(NOW + timedelta(seconds=1)))
    _set(data, future, "recorded_at", canonical_timestamp(NOW + timedelta(seconds=1)))
    authority = CairnAuthority(
        catalogue_store(data),
        _transactions(data),
        lambda: NOW,
        uuid4,
        exact_evidence_enabled=False,
        screen=SecretScreen(),
    )
    outcome = authority.invalidate(
        Actor(principal_id=PRINCIPAL_ID, credential_id=CREDENTIAL_ID),
        InvalidateFacts(fact_ids=(UUID(gone),), reason="moved", superseded_by=None),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
    )
    assert isinstance(outcome, Committed)
    facts = _read(data)
    assert set(facts) == {kept, ends}
    assert (facts[kept].ends, facts[ends].ends) == (False, True)


def test_a_fact_invalidated_after_the_moment_of_the_run_is_live(data: Path) -> None:
    """Whichever page it is on: a run counts the store as of one moment."""
    fact = _ingest(data, "Replaced later.")
    at = canonical_timestamp(NOW + timedelta(seconds=1))
    with _superuser(data) as connection:
        connection.execute("SET session_replication_role = replica")
        connection.execute(
            "INSERT INTO cairn.fact_invalidations "
            "(fact_id, invalidated_at, principal_id, reason) VALUES (%s, %s, %s, %s)",
            (fact, at, str(PRINCIPAL_ID), b"moved"),
        )
    assert set(_read(data)) == {fact}
    assert _read(data, NOW + timedelta(seconds=1)) == {}


def test_a_store_with_too_much_text_is_refused_before_it_is_compared(
    data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(3):
        _ingest(data, f"Fact {n}.")
    monkeypatch.setattr(dreaming_report, "MAX_BODY_BYTES", 21)
    assert len(_read(data)) == 3
    monkeypatch.setattr(dreaming_report, "MAX_BODY_BYTES", 20)
    with pytest.raises(dreaming_report.DreamingTooLarge):
        _read(data)


def test_a_body_that_is_not_utf8_is_read_as_unreadable(data: Path) -> None:
    fact = _ingest(data, "The kiln.")
    _set(data, fact, "body", b"kiln \xff")
    read = _read(data)[fact]
    assert (read.body, read.size) == (None, 6)


@pytest.mark.parametrize("page", [1, 2, 3, 5, 6])
def test_every_fact_is_read_once_whatever_the_page(
    data: Path, page: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dreaming_report, "PAGE_ROWS", page)
    written = sorted(_ingest(data, f"Fact {n}.") for n in range(5))
    pauses: list[None] = []
    facts = read_facts(
        catalogue_store(data), now=NOW, pause=lambda: pauses.append(None)
    )
    assert [fact.fact_id for fact in facts] == written
    assert len(pauses) == 5 // page


def test_a_run_leaves_the_store_as_it_was(data: Path, tmp_path: Path) -> None:
    for n in range(3):
        _ingest(data, f"PR 7220012 is open, note {n}.")

    def contents() -> dict[str, list[str]]:
        return {
            table: sorted(
                map(repr, catalogue_rows.rows(data, f"SELECT * FROM {table}"))
            )
            for table in catalogue_rows.tables(data)
        }

    before = contents()
    assert len(before["facts"]) == 3
    write_report(
        catalogue_store(data),
        date(2026, 12, 19),
        data=tmp_path,
        clock=lambda: datetime(2026, 12, 19, 3, tzinfo=UTC),
        stopping=threading.Event(),
        logger=configure_logging(StringIO()),
    )
    assert (tmp_path / "dreaming" / "report-2026-12-19.json").is_file()
    assert contents() == before
