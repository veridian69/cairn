"""The two proposal conflicts whose handlers read on after a failed insert
(plan slice 3, Task C4 Step 4), on PostgreSQL.

``CairnProposals`` catches ``StoreConstraintViolation`` at two inserts and
refuses through ``tx.query`` in the same transaction: the proposal (or
rejection) insert, and the acceptance's decision insert. Each runs inside
``attempt()``, a savepoint. PostgreSQL ends a transaction at its first
failed statement, so without the savepoint the refusal's own read fails.

The service is built directly over ``catalogue.store``; nothing of the
composed server is needed. The writer's guard checks, inside the same
transaction, that the proposal or decision does not exist yet, so a
sequential second call is refused there and never reaches the insert. The
handler is reached only when another writer commits the conflicting row
between that check and the insert. The store's own transaction holds the
writer gate, so only a connection outside the store can be that writer: a
plain psycopg connection as the clone's superuser, in autocommit, with
``session_replication_role = replica`` so that the row's foreign keys to
rows of the still-open transaction are not checked. The seam is the store
connection's ``execute``: just before it sends the one insert, the outside
connection inserts and commits the same row.

**No SQLite case.** SQLite's write lock shuts the second writer out for the
whole transaction, so there the handler is reachable only by a trigger that
refuses the insert, which is DDL, a tamper here, and which
``tests/authority/test_proposals.py::test_failed_decision_insert_rolls_back_normal_publication``
covers on SQLite. This module is PostgreSQL-only in the collection check.
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
import test_proposal_verification as p
from support.catalogue_fixture import Catalogue

from cairn.catalogue import postgres_store
from cairn.catalogue.store import (
    CatalogueStore,
    StoreConstraintViolation,
    StoreError,
    StoreIdentity,
    Utf8Text,
)
from cairn.catalogue.transactions import FailureCode, Rejected

SITE = "tests/catalogue/test_proposal_conflicts.py"
TEST_SHAPES = (
    *p.TEST_SHAPES,
    "SELECT outcome, reason_code FROM audit_events WHERE outcome = 'deny'",
    "SELECT count(*) FROM memory_proposals",
    "SELECT count(*) FROM memory_proposal_decisions",
)
_PROPOSAL_INSERT = "INSERT INTO memory_proposals VALUES"
_ACCEPTANCE_INSERT = "INSERT INTO memory_proposal_decisions VALUES (?, 'accepted'"

POSTGRES = pytest.mark.parametrize(
    "store_backend",
    [pytest.param("postgres", id="postgres", marks=pytest.mark.postgres)],
    indirect=True,
)


class _Seam:
    """A store whose write connections commit a conflicting row from
    outside the store just before the insert that starts with ``target``,
    count the constraint violations ``attempt()`` sees, and record the
    statements executed after one."""

    def __init__(self, inner: CatalogueStore, conninfo: str, target: str) -> None:
        self.inner = inner
        self.dialect = inner.dialect
        self.conninfo = conninfo
        self.target = target
        self.interfered = False
        self.violations = 0
        self.after: list[str] = []

    def describe(self) -> StoreIdentity:
        return self.inner.describe()

    def read(self) -> Any:
        return self.inner.read()

    @contextmanager
    def write(self) -> Iterator[Any]:
        with self.inner.write() as connection:
            yield _SeamConnection(connection, self)

    @contextmanager
    def resolve(self) -> Iterator[Any]:
        with self.inner.resolve() as connection:
            yield _SeamConnection(connection, self)

    def interfere(self, sql: str, parameters: Any) -> None:
        values = [
            value.encode("utf-8") if isinstance(value, Utf8Text) else value
            for value in parameters
        ]
        with psycopg.connect(self.conninfo, autocommit=True) as outside:
            outside.execute("SET search_path = cairn")
            outside.execute("SET session_replication_role = replica")
            outside.execute(sql.replace("?", "%s"), values)
        self.interfered = True


def _before(self: Any, sql: str, parameters: Any) -> None:
    """What the seam does before a statement goes on to the store. It
    returns first: no frame of this file is on the stack when the store
    logs the statement."""
    seam = self._seam
    if not seam.interfered and sql.startswith(seam.target):
        seam.interfere(sql, parameters)
    if seam.violations:
        seam.after.append(sql)


class _SeamConnection:
    def __init__(self, inner: Any, seam: _Seam) -> None:
        self._inner = inner
        self._seam = seam

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @contextmanager
    def attempt(self) -> Iterator[None]:
        try:
            with self._inner.attempt():
                yield
        except StoreConstraintViolation:
            self._seam.violations += 1
            raise


# Compiled under the store module's file name, as the fixture's read wrapper
# is, and calling the store itself, so that the statement log still names
# the producer in src: the log's frame walk ends at the first frame of a
# file outside src/cairn, which a call made from this file would be.
_namespace: dict[str, Any] = {}
exec(  # noqa: S102
    compile(
        "def execute(self, sql, parameters=(), /):\n"
        "    before(self, sql, parameters)\n"
        "    return self._inner.execute(sql, parameters)\n",
        postgres_store._SELF,
        "exec",
    ),
    {"before": _before},
    _namespace,
)
_SeamConnection.execute = _namespace["execute"]  # type: ignore[attr-defined]


def _setup(catalogue: Catalogue, target: str) -> tuple[_Seam, Any, Any, Any]:
    proposal, command, _ = p._seed(catalogue, "pending", TEST_SHAPES, SITE)
    seam = _Seam(
        catalogue.store("c"), catalogue.database("c").conninfo().reveal(), target
    )
    _, service = p._services(seam)
    return seam, service, proposal, command


def _propose(service: Any, proposal: Any) -> Any:
    return service.propose(
        p.ACTOR,
        replace(proposal, proposal_id=uuid4()),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
    )


def _accept(service: Any, command: Any) -> Any:
    return service.accept(
        p.ACTOR, command, idempotency_key=uuid4(), correlation_id=uuid4()
    )


def _rows(catalogue: Catalogue, sql: str) -> list[tuple[object, ...]]:
    with catalogue.store("c").read() as connection:
        return [tuple(row) for row in connection.execute(sql).fetchall()]


def _assert_refused(catalogue: Catalogue, seam: _Seam, outcome: Any) -> None:
    assert seam.interfered
    # The real handler ran: attempt() saw exactly one violation.
    assert seam.violations == 1
    # A later statement in the same transaction succeeded: the handler's
    # refusal reads through tx.query after the violation.
    assert seam.after, "no statement ran after the violation"
    # Today's denial, and today's audit event, committed.
    assert isinstance(outcome, Rejected), outcome
    assert outcome.failure.code is FailureCode.IDEMPOTENCY_CONFLICT
    assert _rows(
        catalogue,
        "SELECT outcome, reason_code FROM audit_events WHERE outcome = 'deny'",
    ) == [("deny", "proposal_conflict")]


@POSTGRES
def test_a_proposal_committed_by_another_writer_is_a_conflict(
    catalogue: Catalogue,
) -> None:
    seam, service, proposal, _ = _setup(catalogue, _PROPOSAL_INSERT)
    _assert_refused(catalogue, seam, _propose(service, proposal))
    # The seed's proposal and the other writer's; the refused one is not.
    assert _rows(catalogue, "SELECT count(*) FROM memory_proposals") == [(2,)]


@POSTGRES
def test_a_decision_committed_by_another_writer_is_a_conflict(
    catalogue: Catalogue,
) -> None:
    seam, service, _, command = _setup(catalogue, _ACCEPTANCE_INSERT)
    _assert_refused(catalogue, seam, _accept(service, command))
    assert _rows(catalogue, "SELECT count(*) FROM memory_proposal_decisions") == [(1,)]


@POSTGRES
def test_the_seam_keeps_the_producer_in_the_statement_log(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Every statement the service sends through the seam is logged with
    the frames of its producer in src, the handler's reads after the
    violation among them; the execution inventory counts them."""
    log = tmp_path / "statement-log"
    log.mkdir(mode=0o700)
    catalogue.statement_log = log

    def logged() -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for path in sorted(log.glob("pg-statements-*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines()
        ]

    seam, service, proposal, _ = _setup(catalogue, _PROPOSAL_INSERT)
    before = len(logged())
    _propose(service, proposal)
    through = logged()[before:]
    assert seam.violations == 1 and seam.after
    assert len(through) > len(seam.after)
    assert all(entry["frames"] for entry in through)
    producers = {entry["frames"][0][0] for entry in through}
    assert producers and all(path.startswith("src/cairn/") for path in producers)


@contextmanager
def _no_savepoint() -> Iterator[None]:
    yield


@POSTGRES
@pytest.mark.parametrize("case", ["propose", "accept"])
def test_without_attempt_the_handler_cannot_refuse(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The removable seam: ``attempt()`` a no-op on PostgreSQL's write
    connection. The failed insert ends the transaction, and the handler's
    refusal read is refused, naming the earlier failed statement."""
    target = _PROPOSAL_INSERT if case == "propose" else _ACCEPTANCE_INSERT
    seam, service, proposal, command = _setup(catalogue, target)
    monkeypatch.setattr(
        postgres_store._WriteConnection,
        "attempt",
        lambda self: _no_savepoint(),
    )
    with pytest.raises(StoreError) as caught:
        if case == "propose":
            _propose(service, proposal)
        else:
            _accept(service, command)
    assert seam.interfered
    assert seam.violations == 1
    table = "memory_proposals" if case == "propose" else "memory_proposal_decisions"
    assert str(caught.value) == (
        f"an earlier statement failed (StoreConstraintViolation {table}_pkey); "
        "nothing more runs in this transaction"
    )
