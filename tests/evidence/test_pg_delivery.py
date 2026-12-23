"""Delivery on PostgreSQL in one transaction per row (slice 5, PR 5.1b;
design note 1 with its build conditions and the owner's rulings of 29
November 2026).

Every case ends on a state "Custody states" allows: a valid starting state
stays valid, pre-existing damage is recorded with both copies kept, and the
next pass converges only from intact states and cleared transient faults.

Devices: a ``Double`` (``support.pg_custody``) wrapping the real adapter,
whose ``before`` hook runs inside the row's admitted transaction (the
"pause" of the note: the test's action happens there, synchronously);
``commit=`` hooks of
``CatalogueTransactions``, which roll back explicitly and then raise and are
delivery-classification tests only (a real COMMIT rejection is covered at
the store boundary); ``pg_relay`` armed from inside the row's transaction,
so that it acts on the row's own COMMIT, or on the recorder's when the row
rolls back; ``failing_at``, ``replacing_at`` and ``disconnecting_at`` at one
statement of the fixture's store.
"""

from __future__ import annotations

import statistics
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from typing import Any, cast
from uuid import UUID

import anyio
import psycopg
import pytest
from support.catalogue_fixture import Catalogue
from support.catalogue_scan import disconnecting_at, failing_at, replacing_at
from support.pg_custody import (
    AT,
    EXACT,
    EXTERNAL,
    INSTANCE_ID,
    NOW,
    OTHER,
    PAYLOAD,
    UNRECORDED,
    UNSET,
    Double,
    World,
    canary_probe,
    digest,
    world_for,
)
from support.pg_relay import MODES, Mode, Relay
from support.tamper import connect as pg_connect

from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.store import (
    StoreContention,
    StoreError,
    StoreFenced,
    StoreWriteConnection,
)
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import CatalogueTransactions, CompoundTransaction
from cairn.evidence.adapter import PayloadCorrupt, PayloadStored
from cairn.evidence.attic_common import AtticStorageError
from cairn.evidence.delivery import DeliveryReport, deliver_evidence_outbox
from cairn.evidence.pg_attic import PostgresAttic
from cairn.operations.metrics import Metrics, OutboxQueue
from cairn.projection.delivery import DeliveryReport as ProjectionReport
from cairn.runtime.delivery import _drain_once
from cairn.runtime.logging import LogEvent

pytestmark = pytest.mark.postgres

SECOND = UUID("44444444-4444-4444-8444-444444444444")
THIRD = UUID("45555555-5555-4555-8555-555555555555")
CORRUPTION = "attic_corruption"
UNAVAILABLE = "attic_unavailable"
# Delivery's statements, as the registry holds them.
INSERT = "INSERT INTO attic_payloads (evidence_id, payload, digest) VALUES (?, ?, ?)"
UPDATE = (
    "UPDATE evidence_outbox SET attempts = attempts + 1, last_attempt_at = ?, "
    "last_failure_code = ? WHERE work_id = ? AND evidence_id = ? AND attempts = ? "
    "RETURNING work_id"
)
DELETE = (
    "DELETE FROM evidence_outbox WHERE work_id = ? AND evidence_id = ? "
    "AND attempts = ? AND EXISTS (SELECT 1 FROM attic_payloads p "
    "WHERE p.evidence_id = evidence_outbox.evidence_id "
    "AND p.payload = evidence_outbox.payload AND p.digest = ?) "
    "RETURNING work_id"
)
# Short bounds for the stores a case builds itself: a lost writer then holds
# the gate for about 1.5 s (the wait bound) instead of 6 s.
FAST = {"statement_timeout_ms": 500, "lock_timeout_ms": 500}


@pytest.fixture
def world(catalogue: Catalogue) -> World:
    return world_for(catalogue)


class Events:
    """A logger that keeps each event and its fields, and runs a hook when
    an event of a given kind is emitted."""

    def __init__(self, on: dict[LogEvent, Callable[[], None]] | None = None) -> None:
        self.events: list[tuple[LogEvent, dict[str, Any]]] = []
        self.on = on or {}

    def emit(self, event: LogEvent, **fields: Any) -> None:
        self.events.append((event, fields))
        hook = self.on.get(event)
        if hook is not None:
            hook()

    def kinds(self) -> list[str]:
        return [event.value for event, _ in self.events]


def _deliver(
    transactions: CatalogueTransactions,
    attic: Any,
    *,
    logger: Any = None,
    metrics: Metrics | None = None,
) -> DeliveryReport:
    return deliver_evidence_outbox(
        transactions, attic, clock=lambda: NOW, logger=logger, metrics=metrics
    )


def _transactions(
    store: Any, commit: Callable[[StoreWriteConnection], None] | None = None
) -> CatalogueTransactions:
    return CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=lambda: INSTANCE_ID,
        commit=commit,
    )


@pytest.fixture
def stores(world: World) -> Iterator[Callable[..., PostgresStore]]:
    """Stores of the world's database built by a case, through ``login``
    when given (a relay's), sharing the fixture's published lease."""
    made: list[PostgresStore] = []
    database = world.catalogue.database("main")

    def build(login: Any = None, **options: Any) -> PostgresStore:
        lease = world.catalogue._leases.lease(database.app.login())
        made.append(
            PostgresStore(login or database.app.login(), lease=lease, **options)
        )
        return made[-1]

    try:
        yield build
    finally:
        for store in made:
            store.close()


@pytest.fixture
def relay(world: World) -> Iterator[Relay]:
    login = world.catalogue.database("main").app.login()
    with Relay(login.host, login.port) as relay:
        yield relay


@contextmanager
def _superuser(world: World) -> Iterator[psycopg.Connection[Any]]:
    conninfo = world.catalogue.database("main").conninfo()
    with pg_connect(conninfo, autocommit=True) as connection:
        yield connection


def _pid(tx: CompoundTransaction) -> int:
    """The backend of the transaction's own connection (test-only access to
    the raw connection)."""
    connection: Any = tx._connection
    return int(connection._raw.info.backend_pid)


def _terminate(world: World, pid: int) -> None:
    with _superuser(world) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        _until(
            lambda: (
                admin.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE pid = %s", (pid,)
                ).fetchone()
                is None
            ),
            "the backend to end",
        )


def _until(condition: Callable[[], bool], what: str, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"waited for {what}")
        time.sleep(0.02)


def _bump(world: World, work_id: str) -> None:
    """Another writer's retry record, committed beside the row's
    transaction: it holds no lock the row's transaction waits for."""
    with world.catalogue.tamper("main") as connection:
        connection.execute(
            "UPDATE evidence_outbox SET attempts = attempts + 1 WHERE work_id = ?",
            (work_id,),
        )


def _end_lease(world: World) -> None:
    """The ownership lost: the lease's backend terminated, as slice 4's
    fence tests end it. The fixture's next admission is fenced."""
    login = world.catalogue.database("main").app.login()
    lease = world.catalogue._leases.lease(login)
    with _superuser(world) as admin:
        pid = lease.ownership.pid
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        _until(
            lambda: (
                admin.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE pid = %s", (pid,)
                ).fetchone()
                is None
            ),
            "the lease backend to end",
        )


# Every entry a case seeds carries an earlier retry record, so that a new
# record and a retained one are told apart by attempts, time and code.
PRIOR_ATTEMPTS = 2
PRIOR_AT = "2026-11-28T09:00:00.000000Z"
PRIOR_CODE = "prior_failure"
RECORDED_AT = canonical_timestamp(NOW)


def _enqueue(
    world: World,
    work: int,
    payload: bytes = PAYLOAD,
    evidence: UUID = EXACT,
    created_at: str = AT,
) -> str:
    work_id = world.enqueue(work, payload, evidence, created_at)
    world.retried(work_id, PRIOR_ATTEMPTS, PRIOR_AT, PRIOR_CODE)
    return work_id


def _entry(work_id: str) -> Any:
    """An entry as seeded: its earlier retry record retained."""
    return (work_id, PAYLOAD, PRIOR_ATTEMPTS, PRIOR_AT, PRIOR_CODE)


def _recorded(work_id: str, code: str) -> Any:
    """An entry with one new retry record, at this run's time."""
    return (work_id, PAYLOAD, PRIOR_ATTEMPTS + 1, RECORDED_AT, code)


def _bumped(work_id: str) -> Any:
    """An entry another writer moved on: attempts only."""
    return (work_id, PAYLOAD, PRIOR_ATTEMPTS + 1, PRIOR_AT, PRIOR_CODE)


def _second_row(world: World) -> str:
    """A second eligible row, after the first: untouched when the batch
    stops at the first."""
    world.add_record(SECOND, PAYLOAD)
    return _enqueue(world, 2, PAYLOAD, SECOND, "2026-11-29T12:00:01.000000Z")


def _failed(kind: str) -> tuple[LogEvent, dict[str, Any]]:
    """The stop's one log event: the class name, nothing else (decision 14)."""
    return (
        LogEvent.EVIDENCE_DELIVERY_FAILED,
        {"exception_type": kind, "transport": None},
    )


# --- Dispatch (decision 15) ----------------------------------------------------


class _NotTransactional:
    def __init__(self) -> None:
        self.stored = 0

    def store(self, evidence_id: UUID, payload: bytes) -> Any:
        self.stored += 1
        return PayloadStored()

    def fetch(self, evidence_id: UUID) -> Any:
        raise AssertionError("not called")

    def search(self, query: str, limit: int) -> tuple[UUID, ...]:
        return ()


def test_an_attic_without_store_in_is_refused_before_anything_is_sent(
    world: World,
) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    attic = _NotTransactional()
    admitted = world.catalogue.admissions
    with pytest.raises(AtticStorageError) as refused:
        _deliver(world.transactions, attic)
    assert refused.value.code == "attic_not_transactional"
    assert world.catalogue.admissions == admitted
    assert attic.stored == 0
    assert world.entries() == [_entry(work_id)]


# --- Committed outcomes (rules 11 and 12) --------------------------------------


def _next_pass(world: World) -> tuple[list[Any], DeliveryReport]:
    """The next pass with the real adapter, and the entries it leaves."""
    report = _deliver(world.transactions, world.attic)
    return world.entries(), report


def test_a_row_is_stored_and_confirmed_in_one_transaction(world: World) -> None:
    _enqueue(world, 1, PAYLOAD)
    double = Double(world.attic)
    assert _deliver(world.transactions, double) == DeliveryReport(1, 0, 0)
    assert double.calls == 1
    assert world.payloads() == [(str(EXACT), PAYLOAD, digest(PAYLOAD))]
    assert world.entries() == []
    assert _next_pass(world) == ([], DeliveryReport(0, 0, 0))


def test_the_imported_two_copy_state_converges_in_one_pass(world: World) -> None:
    assert world.attic.store(EXACT, PAYLOAD) == PayloadStored()
    _enqueue(world, 1, PAYLOAD)
    assert _deliver(world.transactions, world.attic) == DeliveryReport(1, 0, 0)
    assert world.payloads() == [(str(EXACT), PAYLOAD, digest(PAYLOAD))]
    assert world.entries() == []


def _alter_entry(world: World, work_id: str) -> None:
    # The entry's bytes are frozen by trigger: data mode holds it off.
    with world.catalogue.tamper("main", "data") as connection:
        connection.execute(
            "UPDATE evidence_outbox SET payload = ? WHERE work_id = ?",
            (OTHER, work_id),
        )


@pytest.mark.parametrize(
    "case", ["altered-entry", "external-record", "refused-beside-an-equal-copy"]
)
def test_a_record_the_bytes_do_not_match_is_recorded_without_the_adapter(
    catalogue: Catalogue, case: str
) -> None:
    world = world_for(
        catalogue,
        length=len(PAYLOAD) + 1 if case == "refused-beside-an-equal-copy" else None,
    )
    evidence = EXTERNAL if case == "external-record" else EXACT
    work_id = _enqueue(world, 1, PAYLOAD, evidence)
    if case == "altered-entry":
        _alter_entry(world, work_id)
    if case == "refused-beside-an-equal-copy":
        world.insert_payload(PAYLOAD, digest(PAYLOAD))
    copies = world.payloads()
    double = Double(world.attic)
    assert _deliver(world.transactions, double) == DeliveryReport(0, 1, 1)
    assert double.calls == 0
    ((_, bytes_, attempts, at, code),) = world.entries()
    assert (attempts, at, code) == (PRIOR_ATTEMPTS + 1, RECORDED_AT, CORRUPTION)
    assert bytes_ == (OTHER if case == "altered-entry" else PAYLOAD)
    assert world.payloads() == copies


def test_each_duplicate_entry_is_recorded_when_selected_and_both_are_kept(
    world: World,
) -> None:
    first = _enqueue(world, 1, PAYLOAD, created_at=AT)
    second = _enqueue(world, 2, PAYLOAD, created_at="2026-11-29T12:00:01.000000Z")
    double = Double(world.attic)
    assert _deliver(world.transactions, double) == DeliveryReport(0, 2, 2)
    assert double.calls == 0
    assert world.entries() == [
        _recorded(first, CORRUPTION),
        _recorded(second, CORRUPTION),
    ]
    assert world.payloads() == []


# --- The adapter's corruption (rules 6 and 7) ----------------------------------


def _bad_row(tx: CompoundTransaction, _: int) -> None:
    tx.execute(INSERT, (str(EXACT), OTHER, digest(OTHER)))


@pytest.mark.parametrize(
    "case", ["differing-copy", "equal-bytes-wrong-digest", "writes-then-corrupt"]
)
def test_an_adapter_corrupt_answer_is_rolled_back_and_recorded(
    world: World, case: str
) -> None:
    if case == "differing-copy":
        world.insert_payload(OTHER, digest(OTHER))
    elif case == "equal-bytes-wrong-digest":
        world.insert_payload(PAYLOAD, bytes(32))
    copies = world.payloads()
    work_id = _enqueue(world, 1, PAYLOAD)
    double = (
        Double(world.attic, before=_bad_row, answer=PayloadCorrupt(), write=False)
        if case == "writes-then-corrupt"
        else Double(world.attic)
    )
    assert _deliver(world.transactions, double) == DeliveryReport(0, 1, 1)
    assert world.entries() == [_recorded(work_id, CORRUPTION)]
    # Nothing the adapter wrote survives; what was there is kept.
    assert world.payloads() == copies


# --- Unproven custody and known aborts (rule 8, round 1's P1) ------------------


def _other_bytes(tx: CompoundTransaction, _: int) -> None:
    tx.execute(INSERT, (str(EXACT), OTHER, digest(PAYLOAD)))


@pytest.mark.parametrize(
    ("before", "answer", "write"),
    [
        pytest.param(None, PayloadStored(), False, id="stored-without-writing"),
        pytest.param(_other_bytes, PayloadStored(), False, id="wrote-other-bytes"),
        pytest.param(None, None, True, id="unexpected-answer"),
        pytest.param(None, "stored", True, id="not-a-result"),
    ],
)
def test_a_success_the_copy_does_not_prove_is_not_confirmed(
    world: World, before: Any, answer: object, write: bool
) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    double = Double(world.attic, before=before, answer=answer, write=write)
    assert _deliver(world.transactions, double) == DeliveryReport(0, 1, 1)
    assert world.entries() == [_recorded(work_id, UNAVAILABLE)]
    assert world.payloads() == []
    assert _next_pass(world) == ([], DeliveryReport(1, 0, 0))


def test_a_backend_lost_before_the_insert_is_a_known_abort(world: World) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    double = Double(world.attic, before=lambda tx, _: _terminate(world, _pid(tx)))
    assert _deliver(world.transactions, double) == DeliveryReport(0, 1, 1)
    assert world.entries() == [_recorded(work_id, UNAVAILABLE)]
    assert world.payloads() == []
    assert _next_pass(world) == ([], DeliveryReport(1, 0, 0))


def test_a_refused_insert_is_a_known_abort(world: World) -> None:
    """The owner's ruling of 29 November 2026: with no CHECK on a text
    column of the table, the injected refusal is the foreign key's."""
    work_id = _enqueue(world, 1, PAYLOAD)
    with failing_at(
        world.catalogue.path("main"),
        INSERT,
        1,
        str(UNRECORDED).encode(),
        "fk_attic_payloads_evidence",
        sqlstate="23503",
    ):
        report = _deliver(world.transactions, world.attic)
    assert report == DeliveryReport(0, 1, 1)
    assert world.entries() == [_recorded(work_id, UNAVAILABLE)]
    assert world.payloads() == []


# --- Each predicate alone (round 2, finding 4; build condition 1) --------------


def test_attempts_moved_after_the_re_read_confirm_nothing(world: World) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    double = Double(world.attic, before=lambda tx, _: _bump(world, work_id))
    assert _deliver(world.transactions, double) == DeliveryReport(0, 0, 1)
    # The DELETE matched nothing and the recorder's attempt was stale.
    assert world.entries() == [_bumped(work_id)]
    assert world.payloads() == []


def test_a_row_moved_before_its_re_read_is_stale(world: World) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    commits: list[int] = []

    def commit(connection: StoreWriteConnection) -> None:
        connection.commit()
        commits.append(1)
        if len(commits) == 1:  # the batch's
            _bump(world, work_id)

    double = Double(world.attic)
    report = _deliver(_transactions(world.catalogue.store("main"), commit), double)
    assert report == DeliveryReport(0, 0, 1)
    assert double.calls == 0
    assert world.entries() == [_bumped(work_id)]


@pytest.mark.parametrize(
    ("statement", "position", "value", "case"),
    [
        pytest.param(UPDATE, 5, 7, "refused", id="early-update-attempts"),
        pytest.param(UPDATE, 4, str(SECOND), "refused", id="early-update-evidence"),
        pytest.param(DELETE, 2, str(SECOND), "stored", id="delete-evidence"),
        pytest.param(UPDATE, 4, str(SECOND), "unproven", id="recorder-evidence"),
    ],
)
def test_each_predicate_of_each_conditional_statement_holds_alone(
    world: World, statement: str, position: int, value: Any, case: str
) -> None:
    """A valid, different value reaches PostgreSQL in that one statement,
    the work id and the rest current, and matches no row."""
    world.add_record(SECOND, PAYLOAD)
    evidence = EXTERNAL if case == "refused" else EXACT
    work_id = _enqueue(world, 1, PAYLOAD, evidence)
    double = (
        Double(world.attic, answer=PayloadStored(), write=False)
        if case == "unproven"
        else Double(world.attic)
    )
    with replacing_at(world.catalogue.path("main"), statement, position, value):
        report = _deliver(world.transactions, double)
    if case == "stored":
        # The DELETE proved nothing: the row rolls back, the recorder records.
        assert report == DeliveryReport(0, 1, 1)
        assert world.entries() == [_recorded(work_id, UNAVAILABLE)]
    else:
        assert report == DeliveryReport(0, 0, 1)
        assert world.entries() == [_entry(work_id)]
    assert world.payloads() == []


# --- Fencing, contention, cleanup, admission, unexpected, COMMIT (rules 1-5,
# 9, 10) ------------------------------------------------------------------------


def test_a_lease_lost_during_a_row_raises_at_the_next_admission(world: World) -> None:
    world.add_record(SECOND, PAYLOAD)
    _enqueue(world, 1, PAYLOAD, created_at=AT)
    second = _enqueue(world, 2, PAYLOAD, SECOND, "2026-11-29T12:00:01.000000Z")
    double = Double(
        world.attic, before=lambda tx, call: _end_lease(world) if call == 1 else None
    )
    with pytest.raises(StoreFenced):
        _deliver(world.transactions, double)
    # The admitted row finished under the database's rules; nothing after it.
    assert world.entries() == [_entry(second)]
    assert world.payloads() == [(str(EXACT), PAYLOAD, digest(PAYLOAD))]


@contextmanager
def _held(world: World, statement: str) -> Iterator[Callable[[], None]]:
    """A superuser session holding what ``statement`` locks until the
    returned release is called (or the block ends)."""
    conninfo = world.catalogue.database("main").conninfo()
    session = pg_connect(conninfo)
    session.execute(statement)

    def release() -> None:
        if not session.closed:
            session.rollback()
            session.close()

    try:
        yield release
    finally:
        release()


def test_a_session_holding_the_gate_stops_the_batch_at_admission(
    world: World, stores: Callable[..., PostgresStore]
) -> None:
    world.add_record(SECOND, PAYLOAD)
    _enqueue(world, 1, PAYLOAD, created_at=AT)
    second = _enqueue(world, 2, PAYLOAD, SECOND, "2026-11-29T12:00:01.000000Z")
    with ExitStack() as stack:
        releases: list[Callable[[], None]] = []
        commits: list[int] = []

        def commit(connection: StoreWriteConnection) -> None:
            connection.commit()
            commits.append(1)
            if len(commits) == 2:  # the first row's
                gate = "SELECT * FROM cairn.instance_gate FOR UPDATE"
                releases.append(stack.enter_context(_held(world, gate)))

        events = Events(on={LogEvent.EVIDENCE_DELIVERY_FAILED: lambda: releases[0]()})
        transactions = _transactions(stores(**FAST), commit)
        report = _deliver(transactions, PostgresAttic(transactions), logger=events)
    assert report == DeliveryReport(1, 0, 1)
    assert _failed("StoreContention") in events.events
    assert world.entries() == [_entry(second)]
    assert world.payloads() == [(str(EXACT), PAYLOAD, digest(PAYLOAD))]


def test_a_lock_met_during_the_work_stops_the_batch(
    world: World, stores: Callable[..., PostgresStore]
) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    transactions = _transactions(stores(**FAST))
    with ExitStack() as stack:
        releases: list[Callable[[], None]] = []

        def lock(tx: CompoundTransaction, _: int) -> None:
            table = "LOCK TABLE cairn.attic_payloads IN ACCESS EXCLUSIVE MODE"
            releases.append(stack.enter_context(_held(world, table)))

        events = Events(on={LogEvent.EVIDENCE_DELIVERY_FAILED: lambda: releases[0]()})
        double = Double(PostgresAttic(transactions), before=lock)
        report = _deliver(transactions, double, logger=events)
    assert report == DeliveryReport(0, 0, 1)
    assert _failed("StoreContention") in events.events
    assert world.entries() == [_entry(work_id)]
    assert _next_pass(world) == ([], DeliveryReport(1, 0, 0))


@pytest.mark.parametrize(
    "raised", [StoreContention, StoreError], ids=["contention", "store-error"]
)
def test_an_error_at_commit_stops_the_batch_without_a_retry_record(
    world: World, raised: type[Exception]
) -> None:
    """Delivery classification only: the hook rolls back and raises, as a
    COMMIT the server refused would leave it (decision 12)."""
    work_id = _enqueue(world, 1, PAYLOAD)
    commits: list[int] = []

    def commit(connection: StoreWriteConnection) -> None:
        commits.append(1)
        if len(commits) == 2:  # the row's
            connection.rollback()
            raise raised("refused at commit")
        connection.commit()

    events = Events()
    transactions = _transactions(world.catalogue.store("main"), commit)
    report = _deliver(transactions, PostgresAttic(transactions), logger=events)
    assert report == DeliveryReport(0, 0, 1)
    assert _failed(raised.__name__) in events.events
    assert world.entries() == [_entry(work_id)]
    assert world.payloads() == []


@pytest.mark.parametrize(
    "raised", [StoreContention, ValueError], ids=["contention", "ordinary"]
)
def test_a_rollback_that_fails_after_the_work_raised_stops_the_batch(
    world: World, raised: type[Exception]
) -> None:
    """The work's backend is gone before it raises, so the rollback fails
    and replaces its exception (rule 4); no retry is recorded."""
    work_id = _enqueue(world, 1, PAYLOAD)

    def lose_then_raise(tx: CompoundTransaction, _: int) -> None:
        _terminate(world, _pid(tx))
        raise raised("the work failed")

    events = Events()
    double = Double(world.attic, before=lose_then_raise)
    assert _deliver(world.transactions, double, logger=events) == DeliveryReport(
        0, 0, 1
    )
    assert LogEvent.EVIDENCE_DELIVERY_FAILED in [event for event, _ in events.events]
    assert world.entries() == [_entry(work_id)]
    assert _next_pass(world) == ([], DeliveryReport(1, 0, 0))


@contextmanager
def _pool_taken(store: PostgresStore) -> Iterator[Callable[[], None]]:
    """A reader queued for the store's one connection while the delivery
    still holds it: the pool serves waiters first come, so the reader has
    it when the delivery asks again. Released by the returned call."""
    released = threading.Event()

    def read() -> None:
        with store.read():
            released.wait(10)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    _until(
        lambda: store._pool.get_stats().get("requests_waiting", 0) >= 1,
        "the reader to queue",
    )
    try:
        yield released.set
    finally:
        released.set()
        thread.join(10)


def test_the_pool_exhausted_at_admission_stops_the_batch(
    world: World, stores: Callable[..., PostgresStore]
) -> None:
    world.add_record(SECOND, PAYLOAD)
    _enqueue(world, 1, PAYLOAD, created_at=AT)
    second = _enqueue(world, 2, PAYLOAD, SECOND, "2026-11-29T12:00:01.000000Z")
    store = stores(max_connections=1, pool_timeout=0.5, **FAST)
    with ExitStack() as stack:
        releases: list[Callable[[], None]] = []
        commits: list[int] = []

        def commit(connection: StoreWriteConnection) -> None:
            connection.commit()
            commits.append(1)
            if len(commits) == 2:  # the first row's, inside its block
                releases.append(stack.enter_context(_pool_taken(store)))

        events = Events(on={LogEvent.EVIDENCE_DELIVERY_FAILED: lambda: releases[0]()})
        transactions = _transactions(store, commit)
        report = _deliver(transactions, PostgresAttic(transactions), logger=events)
    assert report == DeliveryReport(1, 0, 1)
    assert _failed("StoreUnavailable") in events.events
    assert world.entries() == [_entry(second)]
    assert world.payloads() == [(str(EXACT), PAYLOAD, digest(PAYLOAD))]


def test_an_unexpected_exception_propagates_and_records_nothing(world: World) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)

    def fail(tx: CompoundTransaction, _: int) -> None:
        raise TypeError("a defect")

    with pytest.raises(TypeError):
        _deliver(world.transactions, Double(world.attic, before=fail))
    assert world.entries() == [_entry(work_id)]
    assert world.payloads() == []


# --- A lost COMMIT, at the row's and at the recorder's (build conditions 3, 4) -


def _settled(world: World) -> None:
    """No backend of the database but the lease's is left inside a
    transaction: a silent loss ends at the store's idle bound."""
    login = world.catalogue.database("main").app.login()
    lease = world.catalogue._leases.lease(login).ownership.pid
    query = (
        "SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
        "AND state LIKE 'idle in transaction%%' AND pid NOT IN (pg_backend_pid(), %s)"
    )
    with _superuser(world) as admin:
        _until(
            lambda: admin.execute(query, (lease,)).fetchone() is None,
            "the abandoned transaction to end",
        )


@pytest.mark.parametrize("target", ["row", "recorder"])
@pytest.mark.parametrize("mode", MODES)
def test_a_lost_commit_stops_the_batch_and_the_next_pass_converges(
    world: World,
    stores: Callable[..., PostgresStore],
    relay: Relay,
    mode: Mode,
    target: str,
) -> None:
    """Armed inside the row's transaction, after the batch's COMMIT: the
    next COMMIT is the row's, or, when the row rolls back, the recorder's."""
    work_id = _enqueue(world, 1, PAYLOAD)
    app = world.catalogue.database("main").app.login()
    store = stores(relay.login(app), **FAST)
    transactions = _transactions(store)
    double = Double(
        PostgresAttic(transactions),
        before=lambda tx, _: relay.arm(mode),
        answer=None if target == "recorder" else UNSET,
    )
    events = Events()
    if mode == "silent":
        # The abandoned backend keeps the gate past the fresh count's lock
        # wait, so the count fails and the run raises (decision 14).
        with pytest.raises(StoreContention):
            _deliver(transactions, double, logger=events)
    else:
        report = _deliver(transactions, double, logger=events)
    assert relay.fired == [mode] and relay.armed == 0
    assert _failed("CatalogueTransactionError") in events.events
    _settled(world)
    entries, payloads = world.entries(), world.payloads()
    stored = [(str(EXACT), PAYLOAD, digest(PAYLOAD))]
    pending: tuple[list[Any], list[Any]] = ([_entry(work_id)], [])
    # What the lost COMMIT would have made, had it been reached and kept.
    landed: tuple[list[Any], list[Any]] = (
        ([], stored) if target == "row" else ([_recorded(work_id, UNAVAILABLE)], [])
    )
    expected = {
        "closed": [pending],
        "silent": [pending],
        "discarded": [landed],
        "running": [pending, landed],
    }[mode]
    assert (entries, payloads) in expected
    if mode != "silent":
        assert report == DeliveryReport(0, 0, len(entries))
    assert _next_pass(world)[0] == []
    assert world.payloads() == stored


# --- The recorder's own boundary (R1 to R6; build condition 2) -----------------


def test_a_row_moved_before_the_recorder_is_not_recorded(world: World) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    double = Double(
        world.attic, before=lambda tx, _: _bump(world, work_id), answer=None
    )
    assert _deliver(world.transactions, double) == DeliveryReport(0, 0, 1)
    assert world.entries() == [_bumped(work_id)]


def test_a_lease_lost_before_the_recorder_raises(world: World) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    double = Double(world.attic, before=lambda tx, _: _end_lease(world), answer=None)
    with pytest.raises(StoreFenced):
        _deliver(world.transactions, double)
    assert world.entries() == [_entry(work_id)]


def test_contention_at_the_recorder_stops_the_batch(
    world: World, stores: Callable[..., PostgresStore]
) -> None:
    """Another session locks the entry while the row's transaction, which
    only read it, is still open; the recorder's UPDATE then waits for it."""
    work_id = _enqueue(world, 1, PAYLOAD)
    second = _second_row(world)
    transactions = _transactions(stores(**FAST))
    with ExitStack() as stack:
        releases: list[Callable[[], None]] = []

        def lock_the_entry(tx: CompoundTransaction, _: int) -> None:
            entry = (
                "SELECT 1 FROM cairn.evidence_outbox "
                f"WHERE work_id = '{work_id}' FOR UPDATE"
            )
            releases.append(stack.enter_context(_held(world, entry)))

        events = Events(on={LogEvent.EVIDENCE_DELIVERY_FAILED: lambda: releases[0]()})
        double = Double(PostgresAttic(transactions), before=lock_the_entry, answer=None)
        report = _deliver(transactions, double, logger=events)
    assert report == DeliveryReport(0, 0, 2)
    assert _failed("StoreContention") in events.events
    # The batch stopped: the second row was never attempted.
    assert world.entries() == [_entry(work_id), _entry(second)]
    assert double.calls == 1


def test_the_pool_exhausted_before_the_recorder_stops_the_batch(
    world: World, stores: Callable[..., PostgresStore]
) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    second = _second_row(world)
    store = stores(max_connections=1, pool_timeout=0.5, **FAST)
    transactions = _transactions(store)
    with ExitStack() as stack:
        releases: list[Callable[[], None]] = []

        def take_the_pool(tx: CompoundTransaction, _: int) -> None:
            releases.append(stack.enter_context(_pool_taken(store)))

        events = Events(on={LogEvent.EVIDENCE_DELIVERY_FAILED: lambda: releases[0]()})
        double = Double(PostgresAttic(transactions), before=take_the_pool, answer=None)
        report = _deliver(transactions, double, logger=events)
    assert report == DeliveryReport(0, 0, 2)
    assert _failed("StoreUnavailable") in events.events
    assert world.entries() == [_entry(work_id), _entry(second)]
    assert double.calls == 1


def test_a_disconnect_at_the_recorders_update_stops_the_batch(world: World) -> None:
    """Armed at the recorder's own UPDATE: the row's work issues none (its
    proof fails at the DELETE), so the first UPDATE sent is the recorder's."""
    work_id = _enqueue(world, 1, PAYLOAD)
    second = _second_row(world)
    double = Double(world.attic, answer=PayloadStored(), write=False)
    events = Events()
    with disconnecting_at(world.catalogue.path("main"), UPDATE) as fault:
        report = _deliver(world.transactions, double, logger=events)
    # The connection was lost at that send, and only there.
    assert [what for _, _, what in fault.evidence] == ["lost"]
    assert report == DeliveryReport(0, 0, 2)
    assert _failed("StoreUnavailable") in events.events
    assert world.entries() == [_entry(work_id), _entry(second)]
    assert double.calls == 1


# --- Reports, the gauge and the loop's pacing (decision 14) --------------------


def test_a_batch_stopped_at_its_second_commit_reports_its_progress(
    world: World, stores: Callable[..., PostgresStore], relay: Relay
) -> None:
    """Three rows; the second COMMIT is lost. The report has the first
    delivery and a fresh count, and the loop's pass sums to a redrain."""
    world.add_record(SECOND, PAYLOAD)
    world.add_record(THIRD, PAYLOAD)
    for n, evidence in enumerate((EXACT, SECOND, THIRD), 1):
        _enqueue(world, n, PAYLOAD, evidence, f"2026-11-29T11:00:0{n}.000000Z")
    app = world.catalogue.database("main").app.login()
    transactions = _transactions(stores(relay.login(app), **FAST))
    double = Double(
        PostgresAttic(transactions),
        before=lambda tx, call: relay.arm("closed") if call == 2 else None,
    )
    metrics = _seeded_metrics()
    delivered, remaining = anyio.run(
        lambda: _drain_once(
            transactions,
            attic=double,
            index=None,
            clock=lambda: NOW,
            metrics=metrics,
            logger=None,
        )
    )
    assert (delivered, remaining) == (1, 2)
    assert relay.fired == ["closed"]
    # The two rows left, the older of them created at 11:00:02.
    assert _gauge(metrics) == (2.0, 3598.0)


def test_a_failed_fresh_count_raises_and_the_pass_contributes_nothing(
    world: World, stores: Callable[..., PostgresStore], relay: Relay
) -> None:
    _enqueue(world, 1, PAYLOAD)
    app = world.catalogue.database("main").app.login()
    transactions = _transactions(stores(relay.login(app), **FAST))
    double = Double(
        PostgresAttic(transactions), before=lambda tx, _: relay.arm("silent")
    )
    events = Events()
    metrics = _seeded_metrics()
    pass_ = anyio.run(
        lambda: _drain_once(
            transactions,
            attic=double,
            index=None,
            clock=lambda: NOW,
            metrics=metrics,
            logger=events,  # type: ignore[arg-type]
        )
    )
    assert pass_ == (0, 0)
    assert _failed("StoreContention") in events.events
    # A failed count updates no gauge: the earlier sample stands.
    assert _gauge(metrics) == (99.0, 1.0)
    _settled(world)


_UNREADABLE = "9999-99-99T99:99:99.999999Z"


def _gauge(metrics: Metrics) -> tuple[float, float]:
    """The evidence queue's depth and oldest age, as rendered."""
    text = metrics.render()[0].decode("utf-8")
    values = {}
    for line in text.splitlines():
        for name in ("cairn_outbox_depth", "cairn_outbox_oldest_age_seconds"):
            if line.startswith(f'{name}{{queue="evidence"}} '):
                values[name] = float(line.rsplit(" ", 1)[1])
    return (
        values["cairn_outbox_depth"],
        values["cairn_outbox_oldest_age_seconds"],
    )


def _seeded_metrics() -> Metrics:
    metrics = Metrics()
    metrics.set_outbox_state(OutboxQueue.EVIDENCE, depth=99, oldest_age_seconds=1.0)
    return metrics


@pytest.mark.parametrize("stopped", [False, True], ids=["complete", "partial"])
@pytest.mark.parametrize("readable", [True, False], ids=["readable", "unreadable"])
def test_a_report_keeps_its_counts_whatever_the_age_reads(
    world: World, stopped: bool, readable: bool
) -> None:
    """The kept entry is a refused record's; an unreadable creation time
    is logged and leaves the gauge's last sample alone."""
    # The deliverable row first, the refused one after it, either way.
    world.add_record(SECOND, PAYLOAD)
    _enqueue(world, 1, PAYLOAD, SECOND, "2026-11-29T10:00:00.000000Z")
    later = "2026-11-29T11:00:00.000000Z" if readable else _UNREADABLE
    _enqueue(world, 2, PAYLOAD, EXTERNAL, later)
    commits: list[int] = []

    def commit(connection: StoreWriteConnection) -> None:
        commits.append(1)
        if stopped and len(commits) == 3:  # the refused row's
            connection.rollback()
            raise StoreError("refused at commit")
        connection.commit()

    metrics = _seeded_metrics()
    events = Events()
    transactions = _transactions(world.catalogue.store("main"), commit)
    report = _deliver(
        transactions, PostgresAttic(transactions), logger=events, metrics=metrics
    )
    assert report == DeliveryReport(1, 0 if stopped else 1, 1)
    unreadable = LogEvent.EVIDENCE_OUTBOX_AGE_UNREADABLE.value in events.kinds()
    assert unreadable is not readable
    # The kept entry is an hour old; an unreadable one leaves the earlier
    # sample, depth and age alike.
    assert _gauge(metrics) == ((1.0, 3600.0) if readable else (99.0, 1.0))
    assert LogEvent.EVIDENCE_DELIVERY_COMPLETED.value in events.kinds()


# --- No payload in a diagnostic (plan, "Global constraints") -------------------

_DELIVERY_SITES = {
    "src/cairn/evidence/delivery.py::" + site
    for site in (
        "_fetch_identities#1",
        "_deliver_row.<locals>.work#1",
        "_deliver_row.<locals>.work#2",
        "_deliver_row.<locals>.work#5",
        "_record_retry.<locals>.work#1",
        "_remaining_state#1",
    )
} | {
    "src/cairn/evidence/pg_attic.py::" + site
    for site in (
        "record_digest#1",
        "PostgresAttic.store_in#1",
        "PostgresAttic.store_in#2",
    )
}


def _abort_then_deliver(world: World, payload: bytes) -> list[str]:
    """A known abort first (the insert refused by the foreign key, which
    the recorder records), then the delivery itself."""
    codes = []
    events = Events()
    world.enqueue(1, payload)
    with failing_at(
        world.catalogue.path("main"),
        INSERT,
        1,
        str(UNRECORDED).encode(),
        "fk_attic_payloads_evidence",
        sqlstate="23503",
    ):
        if _deliver(world.transactions, world.attic, logger=events) != (
            DeliveryReport(0, 1, 1)
        ):
            codes.append("abort_not_recorded")
    if _deliver(world.transactions, world.attic, logger=events) != (
        DeliveryReport(1, 0, 0)
    ):
        codes.append("canary_not_delivered")
    if world.payloads() != [(str(EXACT), payload, digest(payload))]:
        codes.append("canary_not_stored")
    # The canary leads the payload; the delivery's own events carry codes
    # and class names only.
    head, fields = payload.split(b" ", 1)[0], repr(events.events)
    if head.decode("utf-8") in fields or head.hex() in fields:
        codes.append("canary_in_delivery_events")
    return codes


def test_a_delivered_canary_reaches_no_diagnostic(
    catalogue: Catalogue, tmp_path: Any, capfd: pytest.CaptureFixture[str]
) -> None:
    """The shared probe (``support.pg_custody.canary_probe``), whose stated
    limits are in its docstring, around a known abort and a delivery."""
    codes = canary_probe(
        catalogue, tmp_path, capfd, _abort_then_deliver, _DELIVERY_SITES
    )
    if codes:
        pytest.fail(", ".join(codes), pytrace=False)


# --- The guarded path's cost (decision 9) --------------------------------------


@pytest.mark.parametrize("imported", [False, True], ids=["payload-only", "imported"])
def test_the_guarded_path_on_a_mebibyte(
    world: World, imported: bool, record_property: Callable[[str, object], None]
) -> None:
    """Fifty one-row passes through the real path, each a 1 MiB payload,
    with an equal copy already stored when ``imported``. Measured on the
    fixture: loopback, data in memory, so a floor rather than a figure for
    a disk. Recorded as test properties, and printed for ``-s``."""
    payload = bytes(range(256)) * 4096
    timings = []
    for n in range(50):
        evidence = UUID(f"46{n:06x}-6666-4666-8666-666666666666")
        world.add_record(evidence, payload)
        if imported:
            assert world.attic.store(evidence, payload) == PayloadStored()
        world.enqueue(100 + n, payload, evidence)
        started = time.perf_counter()
        report = _deliver(world.transactions, world.attic)
        timings.append((time.perf_counter() - started) * 1000)
        assert report == DeliveryReport(1, 0, 0)
    median, worst = statistics.median(timings), max(timings)
    record_property("median_ms", round(median, 1))
    record_property("max_ms", round(worst, 1))
    print(
        f"guarded path, {'imported' if imported else 'payload-only'}: "
        f"median {median:.1f} ms, max {worst:.1f} ms over 50"
    )


# --- Review round 1: interruptions, recorded fencing, the recorder's own rules --


class _Interrupt(BaseException):
    """Stands for ``KeyboardInterrupt`` or ``SystemExit``: not an Exception."""


def _lose_and_raise(world: World, error: BaseException) -> Callable[..., None]:
    """A row hook that ends its own backend and then raises ``error``, so
    that the rollback fails and raises a different error in its place."""

    def act(tx: CompoundTransaction, _: int) -> None:
        _terminate(world, _pid(tx))
        raise error

    return act


def _recorder_clock(world: World, error: BaseException, lose: bool) -> Any:
    """The run's clock, which the recorder's work reads first: on that call
    it ends the recorder's backend (when ``lose``) and raises ``error``. The
    row's work, answered ``None``, reads no clock."""
    calls: list[int] = []
    login = world.catalogue.database("main").app.login()

    def clock() -> Any:
        calls.append(1)
        if len(calls) == 1:
            if lose:
                lease = world.catalogue._leases.lease(login).ownership.pid
                with _superuser(world) as admin:
                    row = admin.execute(
                        "SELECT pid FROM pg_stat_activity "
                        "WHERE datname = current_database() "
                        "AND state LIKE 'idle in transaction%%' "
                        "AND pid NOT IN (pg_backend_pid(), %s)",
                        (lease,),
                    ).fetchone()
                assert row is not None, "the recorder's transaction is open"
                _terminate(world, int(row[0]))
            raise error
        return NOW

    return clock


def _deliver_with_clock(world: World, attic: Any, clock: Any, **kw: Any) -> Any:
    return deliver_evidence_outbox(world.transactions, attic, clock=clock, **kw)


@pytest.mark.parametrize("boundary", ["row", "recorder"])
def test_an_interruption_survives_a_failing_rollback(
    world: World, boundary: str
) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    if boundary == "row":
        double = Double(world.attic, before=_lose_and_raise(world, _Interrupt()))
        with pytest.raises(_Interrupt):
            _deliver(world.transactions, double)
    else:
        clock = _recorder_clock(world, _Interrupt(), lose=True)
        with pytest.raises(_Interrupt):
            _deliver_with_clock(world, Double(world.attic, answer=None), clock)
    assert world.entries() == [_entry(work_id)]


def test_an_interruption_after_the_payload_write_rolls_back_and_retries(
    world: World,
) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)

    def interrupt(tx: CompoundTransaction, _: int) -> None:
        assert world.attic.store_in(tx, EXACT, PAYLOAD, digest(PAYLOAD)) == (
            PayloadStored()
        )
        raise _Interrupt()

    with pytest.raises(_Interrupt):
        _deliver(world.transactions, Double(world.attic, before=interrupt))
    assert world.entries() == [_entry(work_id)]
    assert world.payloads() == []

    assert _next_pass(world) == ([], DeliveryReport(1, 0, 0))
    assert world.payloads() == [(str(EXACT), PAYLOAD, digest(PAYLOAD))]


@pytest.mark.parametrize("boundary", ["row", "recorder"])
def test_recorded_fencing_survives_a_failing_rollback(
    world: World, boundary: str
) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    if boundary == "row":
        double = Double(world.attic, before=_lose_and_raise(world, StoreFenced()))
        with pytest.raises(StoreFenced):
            _deliver(world.transactions, double)
    else:
        clock = _recorder_clock(world, StoreFenced(), lose=True)
        with pytest.raises(StoreFenced):
            _deliver_with_clock(world, Double(world.attic, answer=None), clock)
    assert world.entries() == [_entry(work_id)]


def test_a_cleanup_failure_at_the_recorder_stops_the_batch(world: World) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)
    second = _second_row(world)
    events = Events()
    clock = _recorder_clock(world, ValueError("the work failed"), lose=True)
    double = Double(world.attic, answer=None)
    report = _deliver_with_clock(world, double, clock, logger=events)
    assert report == DeliveryReport(0, 0, 2)
    assert LogEvent.EVIDENCE_DELIVERY_FAILED in [event for event, _ in events.events]
    assert world.entries() == [_entry(work_id), _entry(second)]
    assert double.calls == 1


def test_an_unexpected_exception_in_the_recorders_work_propagates(
    world: World,
) -> None:
    """R6: nothing replaces it, and it is not a store failure."""
    work_id = _enqueue(world, 1, PAYLOAD)
    clock = _recorder_clock(world, TypeError("a defect"), lose=False)
    with pytest.raises(TypeError):
        _deliver_with_clock(world, Double(world.attic, answer=None), clock)
    assert world.entries() == [_entry(work_id)]


def test_a_commit_refused_at_the_recorder_stops_the_batch(world: World) -> None:
    """Delivery classification only, as at the row: the hook rolls back the
    recorder's transaction and raises (R4)."""
    work_id = _enqueue(world, 1, PAYLOAD)
    second = _second_row(world)
    commits: list[int] = []

    def commit(connection: StoreWriteConnection) -> None:
        commits.append(1)
        if len(commits) == 2:  # the batch's, then the recorder's
            connection.rollback()
            raise StoreError("refused at commit")
        connection.commit()

    events = Events()
    transactions = _transactions(world.catalogue.store("main"), commit)
    double = Double(PostgresAttic(transactions), answer=None)
    assert _deliver(transactions, double, logger=events) == DeliveryReport(0, 0, 2)
    assert _failed("StoreError") in events.events
    assert world.entries() == [_entry(work_id), _entry(second)]
    assert double.calls == 1


def test_an_attic_storage_error_from_store_in_is_a_known_abort(world: World) -> None:
    work_id = _enqueue(world, 1, PAYLOAD)

    def fail(tx: CompoundTransaction, _: int) -> None:
        raise AtticStorageError("attic_store_failed")

    assert _deliver(world.transactions, Double(world.attic, before=fail)) == (
        DeliveryReport(0, 1, 1)
    )
    assert world.entries() == [_recorded(work_id, UNAVAILABLE)]
    assert world.payloads() == []


def test_an_equal_copy_of_another_identity_proves_nothing(world: World) -> None:
    """The guard's correlation alone: the target has no copy, another
    identity holds equal bytes under its own record, and the adapter says
    ``PayloadStored`` without writing. Nothing is deleted."""
    world.add_record(SECOND, PAYLOAD)
    assert world.attic.store(SECOND, PAYLOAD) == PayloadStored()
    work_id = _enqueue(world, 1, PAYLOAD)
    double = Double(world.attic, answer=PayloadStored(), write=False)
    assert _deliver(world.transactions, double) == DeliveryReport(0, 1, 1)
    assert world.entries() == [_recorded(work_id, UNAVAILABLE)]
    assert world.payloads() == [(str(SECOND), PAYLOAD, digest(PAYLOAD))]


def _wire_texts(sites: set[str]) -> set[str]:
    """The numbered texts the store sends for the registry's statements at
    ``sites``, read from the packaged registry, not restated."""
    from cairn.catalogue.pg_statements import load_document
    from cairn.catalogue.sql_scan import to_numbered

    return {
        to_numbered("".join(entry["text"]))[0]
        for entry in load_document()["statements"]
        if set(entry["sites"]) & sites
    }


def test_delivery_sends_its_registered_fenced_paths(
    catalogue: Catalogue, tmp_path: Any
) -> None:
    """Every product path of the PostgreSQL delivery: an early record
    refusal, a known abort the recorder records, and a delivery. Judged on
    what was sent, refused or not (``recording``), and on the producer
    sites of what ran (the statement log)."""
    from support.catalogue_scan import recording
    from support.pg_statements import Sites, logged_site, read_statement_log

    catalogue.statement_log = tmp_path / "statements"
    catalogue.statement_log.mkdir()
    world = world_for(catalogue)
    _enqueue(world, 1, PAYLOAD, EXTERNAL)
    with recording(world.catalogue.path("main")) as sent:
        # The external-custody record is refused before the adapter.
        assert _deliver(world.transactions, world.attic) == DeliveryReport(0, 1, 1)
        with world.catalogue.tamper("main") as connection:
            connection.execute("DELETE FROM evidence_outbox")
        _enqueue(world, 2, PAYLOAD)
        assert _deliver(world.transactions, Double(world.attic, answer=None)) == (
            DeliveryReport(0, 1, 1)
        )
        assert _deliver(world.transactions, world.attic) == DeliveryReport(1, 0, 0)
    texts = {text for text, _ in sent.statements}
    # The early record shares its wire text with the retry recorder, so its
    # own producer site must have run too, below.
    early = "src/cairn/evidence/delivery.py::_deliver_row.<locals>.work#3"
    own = _wire_texts(_DELIVERY_SITES | {early})
    assert own <= texts
    resolver = Sites()
    ran = {
        logged_site(record["frames"], resolver)
        for record in read_statement_log(catalogue.statement_log)
    }
    assert _DELIVERY_SITES | {early} <= ran


# --- The loop's pacing across both queues (decision 14; round 1, finding 5) ----


def _loop_decisions(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    projection: list[ProjectionReport],
) -> list[str]:
    """Runs the real loop, its evidence pass on PostgreSQL and its
    projection pass a double answering ``projection`` in turn (its last
    answer repeated), and returns what it did in order: ``evidence`` and
    ``projection`` as each pass begins, ``sleep <seconds>`` when it asks to
    wait. The wait is observed through a spy on the loop's own ``anyio``,
    scoped to ``cairn.runtime.delivery``, so the pacing is told by the
    loop's decision, not by timing. It stops at the first wait or after
    two whole passes; ten seconds is only a safety bound."""
    from cairn.evidence.delivery import deliver_evidence_outbox as real_evidence
    from cairn.projection.adapter import IndexAdapter
    from cairn.runtime import delivery as runtime_delivery
    from cairn.runtime.delivery import run_delivery_loop

    events: list[str] = []
    done = threading.Event()

    def note(event: str) -> None:
        events.append(event)
        if event.startswith("sleep") or len(events) >= 4:
            done.set()

    def evidence(*arguments: Any, **keywords: Any) -> DeliveryReport:
        note("evidence")
        return real_evidence(*arguments, **keywords)

    def projected(*arguments: object, **keywords: object) -> ProjectionReport:
        note("projection")
        calls = events.count("projection")
        return projection[min(calls, len(projection)) - 1]

    class Waits:
        """The loop's ``anyio``, its interval wait noted as a sleep."""

        def __getattr__(self, name: str) -> Any:
            return getattr(anyio, name)

        def move_on_after(self, seconds: float) -> anyio.CancelScope:
            note(f"sleep {seconds}")
            return anyio.move_on_after(seconds)

    monkeypatch.setattr(runtime_delivery, "deliver_evidence_outbox", evidence)
    monkeypatch.setattr(runtime_delivery, "deliver_projection_outbox", projected)
    monkeypatch.setattr(runtime_delivery, "anyio", Waits())

    async def exercise() -> None:
        async with anyio.create_task_group() as scope:
            scope.start_soon(
                lambda: run_delivery_loop(
                    world.transactions,
                    attic=world.attic,
                    index=cast(IndexAdapter, object()),
                    interval_seconds=30.0,
                    clock=lambda: NOW,
                )
            )
            await anyio.to_thread.run_sync(lambda: done.wait(10))
            scope.cancel_scope.cancel()

    anyio.run(exercise)
    return events


_REDRAINED = ["evidence", "projection", "evidence", "projection"]


def test_evidence_progress_redrains_with_projection_backlog(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evidence delivered one and projection has five waiting: the second
    pass follows at once, with no interval wait between them."""
    _enqueue(world, 1, PAYLOAD)
    events = _loop_decisions(world, monkeypatch, [ProjectionReport(0, 0, 5)])
    assert events[:4] == _REDRAINED
    assert world.entries() == []


def test_projection_progress_redrains_with_evidence_backlog(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Projection delivered one and evidence keeps a refused row."""
    _enqueue(world, 1, PAYLOAD, EXTERNAL)
    projection = [ProjectionReport(1, 0, 0), ProjectionReport(0, 0, 0)]
    events = _loop_decisions(world, monkeypatch, projection)
    assert events[:4] == _REDRAINED


def test_a_stalled_pass_on_both_queues_sleeps(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing delivered on either queue and work left on both: the loop
    asks for its interval, and no second pass begins before it."""
    _enqueue(world, 1, PAYLOAD, EXTERNAL)
    events = _loop_decisions(world, monkeypatch, [ProjectionReport(0, 1, 5)])
    assert events == ["evidence", "projection", "sleep 30.0"]
