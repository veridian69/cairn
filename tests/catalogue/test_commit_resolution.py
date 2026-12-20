"""Commit resolution on PostgreSQL (plan slice 4, PR B, Steps 2 to 6).

A COMMIT whose answer never reaches the client, lost in each of the
relay's four ways (``support.pg_relay``), on every commit path of the
transaction layer: each gives the caller the signal pinned by
``test_transactions.LOST_COMMITS``. Then the fresh
idempotent commit's resolution under the gate: an owner that changed
meanwhile, an append that is fenced or fails, the gate held for longer
than an ordinary write waits and for longer than a resolution does, a
proof query that times out, a connection lost while the resolution is
being admitted, and the resolution's own commit lost.

Every store here has 1 s statement and lock timeouts unless a test says
otherwise: its wait bound and its write idle bound are 2 s, and a
resolution waits 3 s for the gate and its client 4 s. Once the gate is
held, a resolution's statements are bound as an ordinary write's.

The two modes whose effect is a matter of timing are observed, not
assumed. After a ``silent`` cut the lost writer's backend is seen alive,
idle in its transaction and holding the gate, with the resolver queued
behind it, until its idle bound ends it. A ``running`` commit waits in a
deferred trigger for an advisory lock the test holds, the barrier: the
client is cut, the resolver is seen queued for the gate behind that
commit, and only then is the barrier released.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from support import pg_catalogue
from support.pg_relay import MODES, Mode, Relay
from support.postgres import PostgresDatabase
from test_pg_fence import _end
from test_store_postgres import AT, INSERT_REALM, INSTANCE, NOW, _registry
from test_transactions import (
    _KEY,
    _PRINCIPAL,
    LOST_COMMITS,
    _mutate,
    _realm_draft,
    _uuid_sequence,
    check_lost_commit,
    lost_commit,
    signal,
)

from cairn.catalogue import postgres_store
from cairn.catalogue.pg_lease import PostgresLease
from cairn.catalogue.pg_migration import initialise_instance
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.store import StoreCommitUnknown, StoreContention, StoreFenced
from cairn.catalogue.transactions import (
    CatalogueTransactionError,
    CatalogueTransactions,
    Committed,
    Replayed,
)

pytestmark = pytest.mark.postgres

_TIMEOUT_MS = 1000
# A running commit's store: the barrier may hold its COMMIT this long.
_RUNNING_STATEMENT_MS = 5000
# The barrier's advisory key, distinct from the lease's and the runner's.
_BARRIER = (0x5EED, 0x0B57)
_PROOF = (
    "SELECT command_digest, mutation_id, original_event_id "
    "FROM idempotency_records WHERE principal_id = ? "
    "AND operation = ? AND idempotency_key = ?"
)
# Held past an ordinary write's wait for the gate, under a resolution's.
_PAST_ORDINARY_S = 2.0
# Whether the COMMIT took effect in each relay mode.
LOST: dict[Mode, str] = {
    "closed": "before",
    "silent": "before",
    "discarded": "after",
    "running": "after",
}
PATHS = ("fresh", "replay", "conflict", "denial", "reject", "audit", "compound")

Make = Callable[..., PostgresStore]


@pytest.fixture
def database(postgres_database: PostgresDatabase) -> PostgresDatabase:
    """An initialised catalogue with the realm ``local`` and its chain."""
    initialise_instance(postgres_database.owner.login(), INSTANCE, NOW)
    with psycopg.connect(postgres_database.conninfo().reveal()) as admin:
        admin.execute(
            "INSERT INTO cairn.realms (realm_id, created_at) VALUES ('local', %s)",
            (AT,),
        )
        admin.execute(
            "INSERT INTO cairn.audit_heads "
            "(chain_kind, chain_identity, last_sequence, last_hash) "
            "VALUES ('realm', 'local', 0, %s)",
            (bytes(32),),
        )
    return postgres_database


@pytest.fixture
def lease(
    database: PostgresDatabase, postgres_leases: pg_catalogue.Leases
) -> PostgresLease:
    return postgres_leases.lease(database.app.login())


@pytest.fixture
def admin(database: PostgresDatabase) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(database.conninfo().reveal(), autocommit=True) as connection:
        yield connection


@pytest.fixture
def relay(database: PostgresDatabase) -> Iterator[Relay]:
    login = database.app.login()
    with Relay(login.host, login.port) as relay:
        yield relay


@pytest.fixture
def make(
    database: PostgresDatabase, lease: PostgresLease, relay: Relay
) -> Iterator[Make]:
    """Stores through the relay, with the module's timeouts."""
    stores: list[PostgresStore] = []

    def build(**options: Any) -> PostgresStore:
        options.setdefault("lease", lease)
        options.setdefault("statement_timeout_ms", _TIMEOUT_MS)
        options.setdefault("lock_timeout_ms", _TIMEOUT_MS)
        stores.append(PostgresStore(relay.login(database.app.login()), **options))
        return stores[-1]

    try:
        yield build
    finally:
        for store in stores:
            store.close()


@pytest.fixture
def store(make: Make) -> PostgresStore:
    return make()


@pytest.fixture
def transactions(store: PostgresStore) -> CatalogueTransactions:
    return _transactions(store)


@pytest.fixture
def replacement(database: PostgresDatabase) -> Iterator[PostgresLease]:
    """The lease of the owner that follows, not yet acquired."""
    following = PostgresLease(database.app.login(), run_id=uuid4())
    try:
        yield following
    finally:
        following.release()


def _transactions(store: PostgresStore) -> CatalogueTransactions:
    return CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: NOW + timedelta(seconds=1),
        uuid_factory=_uuid_sequence(),
    )


def _fresh(transactions: CatalogueTransactions) -> object:
    """The realm draft's mutation under the test key: the outcome, or the
    transaction layer's error."""
    try:
        return _mutate(transactions, _realm_draft(), lambda _t: "created")
    except CatalogueTransactionError as error:
        return error


def _events(database: PostgresDatabase) -> list[tuple[str, str, bytes]]:
    """The audit events, read once the gate is free: whatever a lost
    commit's backend was doing has then ended."""
    with psycopg.connect(database.conninfo().reveal()) as su:
        su.execute("SET lock_timeout = '20s'")
        su.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
        rows = su.execute(
            "SELECT outcome, reason_code, canonical_event FROM cairn.audit_events "
            "ORDER BY chain_kind, sequence"
        ).fetchall()
    return [(outcome, reason, bytes(canonical)) for outcome, reason, canonical in rows]


def _reasons(database: PostgresDatabase) -> list[tuple[str, str]]:
    return [(outcome, reason) for outcome, reason, _ in _events(database)]


def _until(condition: Callable[[], object], what: str, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"not seen within {timeout} s: {what}")
        time.sleep(0.01)


def _gate_sessions(
    admin: psycopg.Connection[Any],
) -> list[tuple[int, str, str | None, str | None]]:
    """Every other backend that holds the gate row or is queued for it,
    as the superuser sees it: its pid, state, wait event type and wait
    event. Both hold the gate table's row share lock."""
    return admin.execute(
        "SELECT a.pid, a.state, a.wait_event_type, a.wait_event "
        "FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
        "WHERE l.locktype = 'relation' AND l.granted "
        "AND l.relation = 'cairn.instance_gate'::regclass "
        "AND a.pid <> pg_backend_pid()"
    ).fetchall()


def _observe_silent(
    admin: psycopg.Connection[Any], relay: Relay, resolving: bool
) -> None:
    """After the cut, the lost writer's backend is alive, idle in its
    transaction and holding the gate, with the resolver, if the path has
    one, queued behind it; and it ends only with its idle bound, 2 s after
    it fell idle. A relay that had closed the server's side would show a
    backend gone at once."""
    _until(lambda: relay.fired_at, "the relay cutting the client")
    cut = relay.fired_at[0]
    lost: list[int] = []

    def seen() -> bool:
        sessions = _gate_sessions(admin)
        idle = [pid for pid, state, _, _ in sessions if state == "idle in transaction"]
        queued = [pid for pid, _, kind, _ in sessions if kind == "Lock"]
        lost[:] = idle
        return bool(idle) and (bool(queued) or not resolving)

    _until(seen, "the lost writer holding the gate, the resolver queued")
    _until(
        lambda: not any(pid in lost for pid, *_ in _gate_sessions(admin)),
        "the lost writer ending",
    )
    assert time.monotonic() - cut >= 1.0


class _Barrier:
    """A deferred constraint trigger on ``cairn.audit_events``: every
    commit that inserted an event, but for the resolution's own ERROR
    event, waits in it for an advisory lock that ``admin`` holds until
    ``release()``. Its lock timeout defaults to disabled."""

    def __init__(
        self, database: PostgresDatabase, admin: psycopg.Connection[Any]
    ) -> None:
        self._database = database
        self._admin = admin
        self.held = False

    def install(self, *, lock_timeout_ms: int = 0) -> None:
        with psycopg.connect(self._database.conninfo().reveal()) as su:
            su.execute(
                "CREATE FUNCTION public.barrier() RETURNS trigger "
                "LANGUAGE plpgsql SET search_path = pg_catalog "
                f"SET lock_timeout = {lock_timeout_ms} AS $$ BEGIN "
                "IF NEW.reason_code <> 'commit_ambiguous' THEN "
                f"PERFORM pg_advisory_xact_lock{_BARRIER}; END IF; "
                "RETURN NULL; END $$"
            )
            su.execute(
                "CREATE CONSTRAINT TRIGGER barrier AFTER INSERT ON cairn.audit_events "
                "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
                "EXECUTE FUNCTION public.barrier()"
            )
        self._admin.execute("SELECT pg_advisory_lock(%s, %s)", _BARRIER)
        self.held = True

    def waiting(self) -> bool:
        """Whether a commit of this database waits at the barrier."""
        return bool(
            self._admin.execute(
                "SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND wait_event = 'advisory'"
            ).fetchone()
        )

    def release(self) -> None:
        if self.held:
            self.held = False
            self._admin.execute("SELECT pg_advisory_unlock(%s, %s)", _BARRIER)


def _observe_running(
    admin: psycopg.Connection[Any],
    relay: Relay,
    barrier: _Barrier,
    resolving: bool,
    thread: threading.Thread,
) -> None:
    """The client is cut while its commit waits at the barrier; the
    resolver, if the path has one, is seen queued for the gate behind that
    commit, and a path without one has returned to its caller; only then
    is the barrier released."""
    _until(lambda: relay.fired_at, "the relay cutting the client")
    _until(barrier.waiting, "the commit waiting at the barrier")
    if resolving:
        _until(
            lambda: any(
                kind == "Lock" and event in ("transactionid", "tuple")
                for _, _, kind, event in _gate_sessions(admin)
            ),
            "the resolver queued for the gate",
        )
    else:
        thread.join(10)
        assert not thread.is_alive()
    assert barrier.waiting(), "the commit finished before the barrier opened"
    barrier.release()


def _refuse_ambiguous(database: PostgresDatabase, at: str) -> None:
    """The ERROR event ``commit_ambiguous`` is refused: at its insert, or
    at the commit of the transaction that inserted it."""
    timing = (
        "CREATE TRIGGER refuse BEFORE INSERT"
        if at == "statement"
        else "CREATE CONSTRAINT TRIGGER refuse AFTER INSERT"
    )
    deferred = "" if at == "statement" else "DEFERRABLE INITIALLY DEFERRED "
    with psycopg.connect(database.conninfo().reveal()) as su:
        su.execute(
            "CREATE FUNCTION public.refuse() RETURNS trigger LANGUAGE plpgsql "
            "SET search_path = pg_catalog AS $$ BEGIN "
            "IF NEW.reason_code = 'commit_ambiguous' THEN "
            "RAISE EXCEPTION 'append_refused'; END IF; RETURN NEW; END $$"
        )
        su.execute(
            f"{timing} ON cairn.audit_events {deferred}"
            "FOR EACH ROW EXECUTE FUNCTION public.refuse()"
        )


class _Holder:
    """A session that takes the gate row when asked and holds it, on a
    thread of its own, until ``release()`` or for ``seconds``."""

    def __init__(self, database: PostgresDatabase, seconds: float | None) -> None:
        self._conninfo = database.conninfo().reveal()
        self._seconds = seconds
        self._held = threading.Event()
        self._released = threading.Event()
        self._thread: threading.Thread | None = None
        self.taken_at = self.freed_at = 0.0

    def take(self) -> None:
        self._thread = threading.Thread(target=self._hold, daemon=True)
        self._thread.start()
        assert self._held.wait(10), "the gate was not taken"

    def _hold(self) -> None:
        with psycopg.connect(self._conninfo) as su:
            su.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
            self.taken_at = time.monotonic()
            self._held.set()
            self._released.wait(self._seconds)
            self.freed_at = time.monotonic()
            su.rollback()

    def release(self) -> None:
        self._released.set()
        if self._thread is not None:
            self._thread.join(10)


def _take_over(
    admin: psycopg.Connection[Any], lease: PostgresLease, replacement: PostgresLease
) -> Callable[[], None]:
    def take_over() -> None:
        _end(admin, lease)
        replacement.acquire()
        replacement.publish()

    return take_over


# --- The bound -------------------------------------------------------------------


def test_a_resolution_waits_for_the_gate_longer_than_a_lost_writer_holds_it(
    make: Make,
) -> None:
    """One bound, the write idle bound plus a margin, sets the lock and
    the statement timeout; the client waits a margin longer."""
    store = make()
    assert store._wait == 2.0
    admission = store._resolve_admission.decode()
    assert "SET LOCAL idle_in_transaction_session_timeout = 2000" in admission
    assert "SET LOCAL lock_timeout = 3000" in admission
    assert "SET LOCAL statement_timeout = 3000" in admission
    assert store._resolve_wait == 4.0
    # Set back once the fence holds the gate, for the client too.
    assert admission.endswith(
        "SET LOCAL statement_timeout = 1000; SET LOCAL lock_timeout = 1000"
    )
    with store.resolve() as connection:
        assert connection.owned
        assert connection._wait == store._wait  # type: ignore[attr-defined]
    offline = make(write_idle_timeout_ms=10_000)
    assert "SET LOCAL lock_timeout = 11000" in offline._resolve_admission.decode()


def test_a_resolution_of_a_former_owner_reads_and_persists_nothing(
    database: PostgresDatabase,
    make: Make,
    admin: psycopg.Connection[Any],
    lease: PostgresLease,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store refuses the write itself, whatever its caller does, and
    before anything is sent: a rolled-back INSERT would still have drawn
    what a rollback does not return, a sequence value for one."""
    store = make(registry=_registry(database))
    assert isinstance(_fresh(_transactions(store)), Committed)
    _end(admin, lease)
    with store.resolve() as connection:
        assert not connection.owned
        row = connection.execute(
            _PROOF, (str(_PRINCIPAL), "realm-bootstrap", str(_KEY))
        ).fetchone()
        assert row is not None and row[0] == bytes.fromhex("11" * 32)
        sent: list[bytes] = []
        real = postgres_store._send

        def recording(pgconn: Any, text: bytes, *rest: Any) -> list[Any]:
            sent.append(text)
            return real(pgconn, text, *rest)

        monkeypatch.setattr(postgres_store, "_send", recording)
        with pytest.raises(StoreFenced):
            connection.execute(INSERT_REALM, ("fenced", AT))
        with pytest.raises(StoreFenced):
            connection.executemany(INSERT_REALM, [("fenced", AT)])
        assert sent == []
        # Still usable for the proof, and still unable to commit.
        assert (
            connection.execute(
                _PROOF, (str(_PRINCIPAL), "realm-bootstrap", str(_KEY))
            ).fetchone()
            == row
        )
        with pytest.raises(StoreFenced):
            connection.commit()
    assert admin.execute("SELECT realm_id FROM cairn.realms").fetchall() == [("local",)]


def test_a_connection_lost_at_commit_is_closed_and_its_rollback_sends_nothing(
    database: PostgresDatabase,
    make: Make,
    relay: Relay,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = make(registry=_registry(database))
    sent: list[bytes] = []
    real = postgres_store._send

    def recording(pgconn: Any, text: bytes, *rest: Any) -> list[Any]:
        sent.append(text)
        return real(pgconn, text, *rest)

    relay.arm("closed")
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("lost", AT))
        with pytest.raises(StoreCommitUnknown):
            connection.commit()
        monkeypatch.setattr(postgres_store, "_send", recording)
        connection.rollback()
    assert sent == []


# --- Every path, every way of losing the COMMIT --------------------------------------


# The paths that resolve, and so queue for the gate after the loss.
RESOLVING = frozenset({"fresh", "replay", "conflict"})


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("path", PATHS)
def test_each_commit_path_gives_its_signal_when_the_commit_is_lost(
    database: PostgresDatabase,
    make: Make,
    admin: psycopg.Connection[Any],
    relay: Relay,
    path: str,
    mode: Mode,
) -> None:
    """The fresh commit with its answer discarded, or cut while it ran, is
    proved; cut before it reached the server it is not, and its ERROR
    event is appended with today's fields. Paths that cannot prove a
    commit return the pinned unknown-outcome signal."""
    store = (
        make(statement_timeout_ms=_RUNNING_STATEMENT_MS)
        if mode == "running"
        else make()
    )
    transactions = _transactions(store)
    barrier = _Barrier(database, admin)

    def arm() -> None:
        if mode == "running":
            barrier.install()
        relay.arm(mode)

    box: list[object] = []
    thread = threading.Thread(
        target=lambda: box.append(lost_commit(path, transactions, arm)), daemon=True
    )
    thread.start()
    try:
        if mode == "silent":
            _observe_silent(admin, relay, path in RESOLVING)
        elif mode == "running":
            _observe_running(admin, relay, barrier, path in RESOLVING, thread)
    finally:
        barrier.release()
        thread.join(20)

    assert not thread.is_alive() and len(box) == 1
    assert relay.fired == [mode]
    check_lost_commit(path, LOST[mode], box[0], _events(database))


@pytest.mark.parametrize("mode", ["closed", "silent"])
def test_a_replay_whose_commit_never_reached_the_server_is_not_acknowledged(
    database: PostgresDatabase,
    store: PostgresStore,
    transactions: CatalogueTransactions,
    relay: Relay,
    mode: Mode,
) -> None:
    """Its replay event is not stored, so the caller is not told it
    replayed; a retry with the same key then replays."""
    first = _mutate(transactions, _realm_draft(), lambda _t: "created")
    assert isinstance(first, Committed)
    relay.arm(mode)

    reached = _fresh(transactions)

    assert signal(reached) == "commit_outcome_unknown"
    assert _reasons(database) == [
        ("allow", "realm_created"),
        ("error", "commit_ambiguous"),
    ]
    retried = _mutate(_transactions(store), _realm_draft(), lambda _t: "created")
    assert isinstance(retried, Replayed)
    assert retried.mutation_receipt == first.mutation_receipt


# --- The fresh commit's resolution ------------------------------------------------------


def test_a_commit_proved_after_a_replacement_took_ownership_is_still_a_success(
    database: PostgresDatabase,
    store: PostgresStore,
    transactions: CatalogueTransactions,
    relay: Relay,
    admin: psycopg.Connection[Any],
    lease: PostgresLease,
    replacement: PostgresLease,
) -> None:
    """The commit took effect; before the client learns that its answer
    is lost, its lease ends and a replacement publishes. The row is read
    under the gate all the same and the caller gets its success, nothing
    is appended, and the process's next write is refused by the fence."""
    relay.arm("discarded", on_fire=_take_over(admin, lease, replacement))

    reached = _fresh(transactions)

    assert isinstance(reached, Committed)
    assert _reasons(database) == [("allow", "realm_created")]
    with pytest.raises(StoreFenced), store.write():
        pytest.fail("admitted")
    with pytest.raises(StoreFenced):
        transactions.append_audit(_realm_draft())


def test_an_unresolved_commit_of_a_replaced_owner_appends_nothing(
    database: PostgresDatabase,
    transactions: CatalogueTransactions,
    relay: Relay,
    admin: psycopg.Connection[Any],
    lease: PostgresLease,
    replacement: PostgresLease,
) -> None:
    """The fenced append: the commit never reached the server and the
    owner changed before the resolution took the gate. The caller is told
    the outcome is unknown, and the former owner writes nothing."""
    relay.arm("closed", on_fire=_take_over(admin, lease, replacement))

    reached = _fresh(transactions)

    assert signal(reached) == "commit_outcome_unknown"
    assert _reasons(database) == []


@pytest.mark.parametrize("at", ["statement", "commit"])
def test_an_unresolved_commit_whose_append_fails_is_still_unknown(
    database: PostgresDatabase,
    transactions: CatalogueTransactions,
    relay: Relay,
    at: str,
) -> None:
    _refuse_ambiguous(database, at)
    relay.arm("closed")

    reached = _fresh(transactions)

    assert signal(reached) == "commit_outcome_unknown"
    assert _reasons(database) == []


def test_a_connection_lost_rolling_back_the_resolution_is_still_unknown(
    database: PostgresDatabase,
    transactions: CatalogueTransactions,
    relay: Relay,
) -> None:
    _refuse_ambiguous(database, "statement")
    relay.arm("closed")
    relay.arm("closed", text="ROLLBACK")

    reached = _fresh(transactions)

    assert relay.fired == ["closed", "closed"]
    assert signal(reached) == "commit_outcome_unknown"
    assert _reasons(database) == []


def test_a_postgres_lock_timeout_at_commit_is_typed_contention(
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    transactions: CatalogueTransactions,
) -> None:
    barrier = _Barrier(database, admin)
    barrier.install(lock_timeout_ms=100)
    try:
        with pytest.raises(StoreContention) as caught:
            _fresh(transactions)
    finally:
        barrier.release()

    assert vars(caught.value)["sqlstate"] == "55P03"
    assert _reasons(database) == []


def test_a_postgres_lock_timeout_in_a_write_is_typed_contention(
    admin: psycopg.Connection[Any],
    make: Make,
    database: PostgresDatabase,
) -> None:
    store = make(registry=_registry(database), lock_timeout_ms=100)
    with admin.transaction():
        admin.execute("LOCK TABLE cairn.realms IN ACCESS EXCLUSIVE MODE")
        with store.write() as connection:
            with pytest.raises(StoreContention) as caught:
                connection.execute(INSERT_REALM, ("blocked", AT))

    assert vars(caught.value)["sqlstate"] == "55P03"
    assert admin.execute("SELECT realm_id FROM cairn.realms").fetchall() == [("local",)]


def test_a_commit_is_proved_on_a_pool_of_one_with_the_gate_held_past_a_writes_wait(
    database: PostgresDatabase, make: Make, relay: Relay
) -> None:
    """The failed connection is back with the pool, and discarded, before
    the resolution asks for one; the resolution then waits for the gate
    longer than an ordinary write would."""
    store = make(max_connections=1, pool_timeout=5.0)
    holder = _Holder(database, _PAST_ORDINARY_S)
    relay.arm("discarded", on_fire=holder.take)
    try:
        reached = _fresh(_transactions(store))
    finally:
        holder.release()

    assert isinstance(reached, Committed)
    assert holder.freed_at - holder.taken_at >= _PAST_ORDINARY_S
    assert _reasons(database) == [("allow", "realm_created")]


def test_the_gate_held_past_a_resolutions_wait_is_contention(
    database: PostgresDatabase,
    store: PostgresStore,
    transactions: CatalogueTransactions,
    relay: Relay,
) -> None:
    """A retry with the same key is safe, so not getting the gate stays
    what it was before the seam: contention, raised by the resolution's
    admission, and nothing is appended."""
    holder = _Holder(database, None)
    relay.arm("closed", on_fire=holder.take)
    started = time.monotonic()
    try:
        with pytest.raises(StoreContention):
            _fresh(transactions)
        waited = time.monotonic() - started
    finally:
        holder.release()

    assert 3.0 <= waited < store._resolve_wait + 1.0
    assert _reasons(database) == []


def test_a_running_commit_outliving_resolution_is_contention_then_replays(
    admin: psycopg.Connection[Any],
    database: PostgresDatabase,
    relay: Relay,
    transactions: CatalogueTransactions,
) -> None:
    barrier = _Barrier(database, admin)
    barrier.install()
    relay.arm("running")
    try:
        with pytest.raises(StoreContention):
            _fresh(transactions)
        assert relay.fired == ["running"]
        assert barrier.waiting(), "the original COMMIT must still be running"
        assert admin.execute("SELECT 1 FROM cairn.audit_events").fetchall() == []
    finally:
        barrier.release()

    # Wait for the first transaction to release the gate before retrying.
    assert _reasons(database) == [("allow", "realm_created")]

    def unexpected_mutation(_transaction: object) -> str:
        pytest.fail("retry performed the mutation again")

    retried = _mutate(transactions, _realm_draft(), unexpected_mutation)
    assert isinstance(retried, Replayed)
    assert retried.value == "created"
    assert admin.execute(
        "SELECT idempotency_key, mutation_id FROM cairn.idempotency_records"
    ).fetchall() == [(str(_KEY), str(retried.mutation_receipt.mutation_id))]
    assert _reasons(database) == [
        ("allow", "realm_created"),
        ("allow", "idempotent_replay"),
    ]


def test_a_proof_query_that_times_out_leaves_the_outcome_unknown(
    database: PostgresDatabase,
    transactions: CatalogueTransactions,
    relay: Relay,
) -> None:
    """Once admitted, the resolution's failures are all unknown, contention
    included: a lock on the idempotency table keeps the proof query waiting
    past its timeout, which is an ordinary write's once the gate is held,
    not the resolution's wait for the gate."""
    locked = threading.Event()
    release = threading.Event()

    def lock() -> None:
        with psycopg.connect(database.conninfo().reveal()) as su:
            su.execute("LOCK TABLE cairn.idempotency_records IN ACCESS EXCLUSIVE MODE")
            locked.set()
            release.wait(20)

    thread = threading.Thread(target=lock, daemon=True)

    taken: list[float] = []

    def take() -> None:
        thread.start()
        assert locked.wait(10)
        taken.append(time.monotonic())

    relay.arm("closed", on_fire=take)
    try:
        reached = _fresh(transactions)
        waited = time.monotonic() - taken[0]
    finally:
        release.set()
        thread.join(10)

    assert signal(reached) == "commit_outcome_unknown"
    # The ordinary 1 s lock timeout, not the client's 2 s wait nor the
    # resolution's 3 s bound.
    assert waited < 1.8
    assert _reasons(database) == []


def test_a_connection_lost_while_the_resolution_is_admitted_is_unknown(
    database: PostgresDatabase,
    store: PostgresStore,
    transactions: CatalogueTransactions,
    relay: Relay,
) -> None:
    """Not contention, and before the resolution's block is entered: the
    resolver maps it outside the block."""
    relay.arm("closed")
    relay.arm("closed", text=store._resolve_admission)

    reached = _fresh(transactions)

    assert relay.fired == ["closed", "closed"]
    assert signal(reached) == "commit_outcome_unknown"
    assert _reasons(database) == []


def test_no_connection_available_to_the_resolution_is_unknown(
    admin: psycopg.Connection[Any],
    database: PostgresDatabase,
    make: Make,
    relay: Relay,
) -> None:
    store = make(max_connections=1, pool_timeout=1.0)
    with store.read():
        pass
    # Keep the single pooled connection usable for the first write, but
    # refuse any replacement after the relay cuts its COMMIT.
    alter = sql.SQL("ALTER DATABASE {} CONNECTION LIMIT {}")
    name = sql.Identifier(database.app.login().dbname)
    admin.execute(alter.format(name, sql.Literal(0)))
    try:
        relay.arm("closed")
        reached = _fresh(_transactions(store))
    finally:
        admin.execute(alter.format(name, sql.Literal(-1)))

    assert relay.fired == ["closed"]
    assert store._pool.get_stats()["requests_errors"] == 1
    assert signal(reached) == "commit_outcome_unknown"
    assert _reasons(database) == []


def test_a_row_the_next_owner_wrote_under_the_same_key_proves_nothing(
    database: PostgresDatabase,
    transactions: CatalogueTransactions,
    relay: Relay,
    admin: psycopg.Connection[Any],
    lease: PostgresLease,
    replacement: PostgresLease,
) -> None:
    """The old COMMIT never reached the server. A replacement takes
    ownership and commits the same key and command digest, with its own
    mutation and event. The old attempt finds that row under the gate and
    is told the outcome is unknown, not that it succeeded."""
    theirs: list[object] = []

    def take_over_and_commit() -> None:
        _take_over(admin, lease, replacement)()
        other = PostgresStore(database.app.login(), lease=replacement)
        try:
            theirs.append(
                _mutate(
                    CatalogueTransactions(
                        other,
                        writer_gate=threading.Lock(),
                        clock=lambda: NOW + timedelta(seconds=2),
                        uuid_factory=uuid4,
                    ),
                    _realm_draft(),
                    lambda _t: "created",
                )
            )
        finally:
            other.close()

    relay.arm("closed", on_fire=take_over_and_commit)

    reached = _fresh(transactions)

    assert isinstance(theirs[0], Committed)
    assert signal(reached) == "commit_outcome_unknown"
    assert _reasons(database) == [("allow", "realm_created")]


@pytest.mark.parametrize("second", ["closed", "discarded"])
def test_an_ambiguity_event_whose_own_commit_is_lost_is_still_unknown(
    database: PostgresDatabase,
    transactions: CatalogueTransactions,
    relay: Relay,
    second: Mode,
) -> None:
    """The resolution's own COMMIT is lost too, before the server or after
    it committed: the caller gets ``commit_outcome_unknown``, not the
    store's exception."""
    relay.arm("closed")
    relay.arm(second)

    reached = _fresh(transactions)

    assert relay.fired == ["closed", second]
    assert signal(reached) == "commit_outcome_unknown"
    assert _reasons(database) == (
        [] if second == "closed" else [("error", "commit_ambiguous")]
    )


def test_lost_commits_names_every_path_in_both_ways() -> None:
    assert {(path, LOST[mode]) for path in PATHS for mode in MODES} == set(LOST_COMMITS)
