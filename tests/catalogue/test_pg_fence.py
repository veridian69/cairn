"""The write fence of the PostgreSQL store (plan slice 4, PR A): every
admission proves the published ownership, in the database, under the gate.

The schedules are the plan's Task A4. "Old" is the owner whose lease ends;
"replacement" is the lease that follows it.
"""

from __future__ import annotations

import ast
import multiprocessing
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from support import pg_catalogue
from support.postgres import PostgresDatabase
from test_store_postgres import (
    AT,
    INSERT_REALM,
    INSTANCE,
    NOW,
    SELECT_REALMS,
    _registry,
)
from test_transactions import _draft

from cairn.catalogue import pg_lease, pg_migration, postgres_store
from cairn.catalogue.migration import Created, Current
from cairn.catalogue.pg_lease import Ownership, PostgresLease
from cairn.catalogue.pg_migration import (
    LEASE_KEY,
    PgLogin,
    Secret,
    initialise_instance,
)
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.store import StoreContention, StoreFenced
from cairn.catalogue.transactions import CatalogueTransactions
from cairn.catalogue.verification import VerificationError, verify_store
from cairn.runtime.lease import LeaseError

pytestmark = pytest.mark.postgres

Make = Callable[..., PostgresStore]


@pytest.fixture
def database(postgres_database: PostgresDatabase) -> PostgresDatabase:
    initialise_instance(postgres_database.owner.login(), INSTANCE, NOW)
    return postgres_database


@pytest.fixture
def lease(
    database: PostgresDatabase, postgres_leases: pg_catalogue.Leases
) -> PostgresLease:
    return postgres_leases.lease(database.app.login())


@pytest.fixture
def make(database: PostgresDatabase, lease: PostgresLease) -> Iterator[Make]:
    stores: list[PostgresStore] = []

    def build(**options: Any) -> PostgresStore:
        options.setdefault("lease", lease)
        options.setdefault("registry", _registry(database))
        store = PostgresStore(database.app.login(), **options)
        stores.append(store)
        return store

    try:
        yield build
    finally:
        for store in stores:
            store.close()


@pytest.fixture
def store(make: Make) -> PostgresStore:
    return make()


@pytest.fixture
def admin(database: PostgresDatabase) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(database.conninfo().reveal(), autocommit=True) as connection:
        yield connection


@pytest.fixture
def replacements(database: PostgresDatabase) -> Iterator[Callable[[], PostgresLease]]:
    """Further leases on the database, each a new run, released at the end."""
    made: list[PostgresLease] = []

    def build() -> PostgresLease:
        made.append(PostgresLease(database.app.login(), run_id=uuid4()))
        return made[-1]

    try:
        yield build
    finally:
        for one in made:
            one.release()


def _end(admin: psycopg.Connection[Any], lease: PostgresLease) -> None:
    """Terminates the lease's backend and waits until it is gone."""
    pid = lease.ownership.pid
    admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not admin.execute(
            "SELECT 1 FROM pg_stat_activity WHERE pid = %s", (pid,)
        ).fetchone():
            return
        time.sleep(0.01)
    raise AssertionError("the lease backend did not end")


def _wait_until_blocked(admin: psycopg.Connection[Any]) -> None:
    """Until a backend of this database waits for a lock: a started thread
    is then known to be queued, which a sleep does not establish."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if admin.execute(
            "SELECT 1 FROM pg_stat_activity WHERE datname = current_database() "
            "AND wait_event_type = 'Lock'"
        ).fetchone():
            return
        time.sleep(0.01)
    raise AssertionError("no backend came to wait for a lock")


def _realms(admin: psycopg.Connection[Any]) -> list[str]:
    return sorted(
        row[0] for row in admin.execute("SELECT realm_id FROM cairn.realms").fetchall()
    )


def _add(store: PostgresStore, realm: str) -> None:
    with store.write() as connection:
        connection.execute(INSERT_REALM, (realm, AT))
        connection.commit()


def _gate_is_free(database: PostgresDatabase) -> bool:
    with psycopg.connect(database.app.conninfo().reveal()) as session:
        session.execute("SET lock_timeout = 300")
        try:
            session.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
        except psycopg.errors.LockNotAvailable:
            return False
    return True


# --- A store has an owner ------------------------------------------------------------


def test_a_store_is_built_for_a_published_lease(
    database: PostgresDatabase, replacements: Callable[[], PostgresLease]
) -> None:
    login = database.app.login()
    with pytest.raises(TypeError):
        PostgresStore(login)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        PostgresStore(login, lease=None)  # type: ignore[arg-type]
    unpublished = replacements()
    with pytest.raises(LeaseError):
        PostgresStore(login, lease=unpublished)
    unpublished.acquire()
    with pytest.raises(LeaseError):
        PostgresStore(login, lease=unpublished)
    unpublished.publish()
    PostgresStore(login, lease=unpublished).close()


def test_a_store_opens_on_a_catalogue_whose_gate_is_gone(
    database: PostgresDatabase,
    lease: PostgresLease,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opening reads the server's catalogues for the column lookup and
    nothing of Cairn's, the gate included: a store can be built on a
    damaged catalogue, for the verifier to say what is wrong with it, and
    no rule or policy of an unverified gate table runs at opening."""
    sent: list[str] = []
    real = postgres_store._send

    def recording(pgconn: Any, text: bytes, *rest: Any) -> list[Any]:
        sent.append(text.decode())
        return real(pgconn, text, *rest)

    monkeypatch.setattr(postgres_store, "_send", recording)
    with psycopg.connect(database.owner.conninfo().reveal()) as owner:
        owner.execute("DROP TABLE cairn.instance_gate")
    opened = PostgresStore(database.app.login(), lease=lease)
    try:
        assert sent and not any("instance_gate" in text for text in sent)
        with pytest.raises(VerificationError) as caught:
            verify_store(opened, INSTANCE)
        assert caught.value.code == "catalogue_schema_invalid"
    finally:
        opened.close()


def test_a_store_opens_on_a_catalogue_with_an_operator_planted_for_its_lookup(
    database: PostgresDatabase, lease: PostgresLease
) -> None:
    """The column lookup at opening compares an oid with a regtype, for
    which the server has no operator of exactly those types: one planted
    in ``cairn`` would be chosen under a path that held ``cairn``, and
    could hide the columns, so that the store failed to open and the
    verifier never got to say what was wrong. The lookup has no Cairn
    schema on its path."""
    with psycopg.connect(database.conninfo().reveal()) as admin:
        admin.execute(
            "CREATE FUNCTION cairn.never(pg_catalog.oid, pg_catalog.regtype) "
            "RETURNS boolean LANGUAGE sql AS 'SELECT false'"
        )
        admin.execute(
            "CREATE OPERATOR cairn.= (LEFTARG = pg_catalog.oid, "
            "RIGHTARG = pg_catalog.regtype, FUNCTION = cairn.never)"
        )
    opened = PostgresStore(database.app.login(), lease=lease)
    try:
        assert len(opened._utf8) == 7
        with pytest.raises(VerificationError) as caught:
            verify_store(opened, INSTANCE)
        assert caught.value.code == "catalogue_schema_invalid"
    finally:
        opened.close()


def test_an_owner_reads_and_writes(
    store: PostgresStore, admin: psycopg.Connection[Any]
) -> None:
    _add(store, "alpha")
    with store.read() as connection:
        assert connection.execute(SELECT_REALMS).fetchall() == [("alpha",)]
    with store.write() as connection:
        assert connection.still_owned()  # type: ignore[attr-defined]
        connection.execute(INSERT_REALM, ("beta", AT))
        connection.commit()
        connection.begin()
        connection.execute(INSERT_REALM, ("gamma", AT))
        connection.commit()
    assert _realms(admin) == ["alpha", "beta", "gamma"]


# --- Lease loss, in the plan's three states ------------------------------------------


def test_a_write_is_refused_once_the_lease_backend_is_gone(
    store: PostgresStore,
    lease: PostgresLease,
    admin: psycopg.Connection[Any],
    database: PostgresDatabase,
) -> None:
    """No replacement exists. Nothing but the lease tells: the gate row
    still holds this owner's epoch and run."""
    _add(store, "before")
    with store.write() as connection:
        connection.commit()
        _end(admin, lease)
        with pytest.raises(StoreFenced):
            connection.begin()
        # The refused transaction is not left open, holding the gate.
        assert _gate_is_free(database)
    for _ in range(2):
        with pytest.raises(StoreFenced), store.write():
            pytest.fail("admitted")
    assert _gate_is_free(database)
    assert _realms(admin) == ["before"]
    # A read asks for the epoch only, and nobody has published another.
    with store.read() as connection:
        assert connection.execute(SELECT_REALMS).fetchall() == [("before",)]


def test_a_write_is_refused_while_a_replacement_holds_the_lease_unpublished(
    store: PostgresStore,
    lease: PostgresLease,
    admin: psycopg.Connection[Any],
    replacements: Callable[[], PostgresLease],
) -> None:
    _end(admin, lease)
    replacements().acquire()
    with pytest.raises(StoreFenced), store.write():
        pytest.fail("admitted")
    assert _realms(admin) == []


def test_writes_and_reads_are_refused_once_a_replacement_has_published(
    store: PostgresStore,
    make: Make,
    lease: PostgresLease,
    admin: psycopg.Connection[Any],
    database: PostgresDatabase,
    replacements: Callable[[], PostgresLease],
) -> None:
    _end(admin, lease)
    replacement = replacements()
    replacement.acquire()
    replacement.publish()
    with pytest.raises(StoreFenced), store.write():
        pytest.fail("admitted")
    with pytest.raises(StoreFenced), store.read():
        pytest.fail("admitted")
    new = make(lease=replacement)
    _add(new, "theirs")
    assert _realms(admin) == ["theirs"]


def test_a_write_already_admitted_commits_and_the_replacement_waits_for_it(
    store: PostgresStore,
    lease: PostgresLease,
    admin: psycopg.Connection[Any],
    replacements: Callable[[], PostgresLease],
) -> None:
    """A worker paused between two statements of a write, while its lease
    ends and a replacement arrives: the write holds the gate, so it
    finishes, and the replacement's publication queues behind it. Its next
    write is refused."""
    replacement = replacements()
    published: list[Ownership] = []
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("first", AT))
        _end(admin, lease)
        replacement.acquire()
        thread = threading.Thread(
            target=lambda: published.append(replacement.publish())
        )
        thread.start()
        _wait_until_blocked(admin)
        assert thread.is_alive() and not published
        connection.execute(INSERT_REALM, ("second", AT))
        connection.commit()
        thread.join(10)
        assert [owned.epoch for owned in published] == [lease.ownership.epoch + 1]
        with pytest.raises(StoreFenced):
            connection.begin()
    with pytest.raises(StoreFenced), store.write():
        pytest.fail("admitted")
    assert _realms(admin) == ["first", "second"]


def test_a_writer_queued_for_the_gate_is_refused_if_its_lease_ended_meanwhile(
    make: Make,
    lease: PostgresLease,
    admin: psycopg.Connection[Any],
    database: PostgresDatabase,
) -> None:
    """The holder changes nothing in the gate row, so the epoch and the run
    stay this owner's: the lease must be read after the gate is locked."""
    store = make(lock_timeout_ms=5000, statement_timeout_ms=5000)
    outcome: list[str] = []

    def write() -> None:
        try:
            with store.write():
                outcome.append("admitted")
        except StoreFenced:
            outcome.append("fenced")

    with psycopg.connect(database.app.conninfo().reveal()) as holder:
        holder.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
        thread = threading.Thread(target=write)
        thread.start()
        _wait_until_blocked(admin)
        assert thread.is_alive()
        _end(admin, lease)
        holder.commit()
        thread.join(10)
    assert outcome == ["fenced"]


def test_waiting_for_the_gate_past_the_bound_is_contention_not_fencing(
    make: Make, database: PostgresDatabase
) -> None:
    store = make(lock_timeout_ms=300, statement_timeout_ms=5000)
    with psycopg.connect(database.app.conninfo().reveal()) as holder:
        holder.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
        with pytest.raises(StoreContention), store.write():
            pytest.fail("admitted")


# --- The same lock, another holder ---------------------------------------------------


@pytest.mark.parametrize("field", ["vxid", "started"])
def test_the_lease_under_the_same_pid_in_another_incarnation_does_not_pass(
    make: Make, lease: PostgresLease, field: str
) -> None:
    """A store that published under an identity differing from the live
    lock's in the virtual transaction or the backend's start time alone,
    as a reused backend identifier would: refused."""
    mine = lease.ownership
    number, _, local = mine.vxid.partition("/")
    other = {
        "vxid": f"{number}/{int(local) + 1}",
        "started": str(int(mine.started) + 1).zfill(20),
    }[field]
    store = make()
    store._ownership = (
        replace(mine, vxid=other) if field == "vxid" else replace(mine, started=other)
    )
    store._write_admission = store._write_admission.replace(
        getattr(mine, field).encode(), other.encode()
    )
    with pytest.raises(StoreFenced), store.write():
        pytest.fail("admitted")


def test_a_lease_key_held_by_a_session_that_is_not_the_lease_does_not_pass(
    store: PostgresStore,
    lease: PostgresLease,
    admin: psycopg.Connection[Any],
    database: PostgresDatabase,
) -> None:
    """The lease ends and something else takes the key, publishing
    nothing: the gate row still names the old owner, whose store is
    refused all the same."""
    _end(admin, lease)
    with psycopg.connect(database.app.conninfo().reveal()) as squatter:
        assert squatter.execute(
            "SELECT pg_try_advisory_xact_lock(%s, %s)", LEASE_KEY
        ).fetchone() == (True,)
        with pytest.raises(StoreFenced), store.write():
            pytest.fail("admitted")


# --- still_owned ---------------------------------------------------------------------


def test_still_owned_samples_the_lease_now_under_the_gate_already_held(
    make: Make,
    lease: PostgresLease,
    admin: psycopg.Connection[Any],
    database: PostgresDatabase,
) -> None:
    """With one pooled connection, and without taking the gate again: the
    transaction that asks already holds it."""
    store = make(max_connections=1)
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("held", AT))
        assert connection.still_owned()  # type: ignore[attr-defined]
        assert not _gate_is_free(database)
        _end(admin, lease)
        assert not connection.still_owned()  # type: ignore[attr-defined]
        # It decides nothing itself: the caller rolls back.
        connection.rollback()
    assert _realms(admin) == []


def test_still_owned_reads_the_backend_status_afresh() -> None:
    """A transaction keeps the copy of the backends' status it first read,
    and the admission has read it: the resample drops that copy first."""
    cleared, held = pg_lease._RESAMPLE.split("; ")
    assert cleared == "SELECT pg_catalog.pg_stat_clear_snapshot()"
    assert held.startswith("SELECT EXISTS (") and "pg_stat_get_activity(" in held


# --- Mutations of the fence ----------------------------------------------------------


def test_each_part_of_the_fence_is_what_refuses(
    make: Make,
    lease: PostgresLease,
    admin: psycopg.Connection[Any],
    database: PostgresDatabase,
    replacements: Callable[[], PostgresLease],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the lease's answer ignored, a store whose lease is gone is
    admitted; with the gate's comparison ignored, a store is admitted on a
    gate that names another owner. Each is refused by the real fence."""
    old = make()
    _end(admin, lease)
    with pytest.raises(StoreFenced), old.write():
        pytest.fail("admitted")
    with monkeypatch.context() as patched:
        patched.setattr(
            postgres_store,
            "owned",
            lambda ownership, results: pg_lease.same_gate(ownership, results[0]),
        )
        with old.write():
            pass
    # A replacement publishes, and the old store is handed its lease's
    # identity, so that only the gate row tells them apart.
    replacement = replacements()
    replacement.acquire()
    theirs = replacement.publish()
    forged = make(lease=replacement)
    forged._ownership = replace(theirs, epoch=theirs.epoch - 1, run_id=str(uuid4()))
    with pytest.raises(StoreFenced), forged.write():
        pytest.fail("admitted")
    with monkeypatch.context() as patched:
        patched.setattr(postgres_store, "same_gate", lambda ownership, gate: True)
        patched.setattr(
            postgres_store,
            "owned",
            lambda ownership, results: results[1].get_value(0, 0) == b"t",
        )
        with forged.write():
            pass
        with forged.read():
            pass
    with pytest.raises(StoreFenced), forged.read():
        pytest.fail("admitted")


# --- Writers in separate processes ---------------------------------------------------

_WRITERS = 4
_ROUNDS = 250


def _write_rounds(
    keywords: dict[str, Any], owned: tuple[Any, ...], worker: int, rounds: int
) -> None:
    """One writer process: its own store and its own process-local gate,
    so only the gate row serialises it against the others. It is handed
    the parent's published ownership, since a second process cannot hold
    the lease."""
    import itertools
    from uuid import UUID

    login = PgLogin(
        host=keywords["host"],
        port=keywords["port"],
        dbname=keywords["dbname"],
        user=keywords["user"],
        password=Secret(keywords["password"]),
        parameters=tuple(keywords["parameters"]),
    )
    lease = PostgresLease(login, run_id=uuid4())
    lease._ownership = Ownership(*owned)
    store = PostgresStore(login, lease=lease, max_connections=1)
    counter = itertools.count(1)
    transactions = CatalogueTransactions(
        store,
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=lambda: UUID(f"{worker:08x}-0000-4000-8000-{next(counter):012x}"),
    )
    try:
        for index in range(rounds):
            transactions.append_audit(_draft(f"w{worker}_{index}"))
    finally:
        store.close()


def test_writers_in_separate_processes_are_serialised_by_the_gate_row(
    database: PostgresDatabase,
    lease: PostgresLease,
    make: Make,
    admin: psycopg.Connection[Any],
) -> None:
    """A thousand appends to one audit chain from four processes that
    share no lock but the gate row; the chain then verifies, which it
    would not with one sequence number or one previous hash used twice."""
    login = database.app.login()
    keywords = {
        "host": login.host,
        "port": login.port,
        "dbname": login.dbname,
        "user": login.user,
        "password": login.password.reveal(),
        "parameters": list(login.parameters),
    }
    mine = lease.ownership
    owned = (mine.pid, mine.vxid, mine.started, mine.epoch, mine.run_id)
    context = multiprocessing.get_context("spawn")
    workers = [
        context.Process(target=_write_rounds, args=(keywords, owned, n, _ROUNDS))
        for n in range(1, _WRITERS + 1)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(120)
    assert [worker.exitcode for worker in workers] == [0] * _WRITERS
    total = _WRITERS * _ROUNDS
    assert admin.execute(
        "SELECT count(*), count(DISTINCT sequence), max(sequence) "
        "FROM cairn.audit_events WHERE chain_kind = 'instance'"
    ).fetchone() == (total, total, total)
    assert verify_store(make(), INSTANCE).event_count == total


# --- The migration runner is an owner too (Task A3 Step 6) ---------------------------


def _migration_code(action: Callable[[], object]) -> str:
    with pytest.raises(pg_migration.PgMigrationError) as caught:
        action()
    return caught.value.code


def test_the_runner_is_refused_while_another_process_owns_the_database(
    database: PostgresDatabase,
    lease: PostgresLease,
    admin: psycopg.Connection[Any],
) -> None:
    """A server or a verifier holds the lease: the runner neither applies,
    checks nor initialises, and does not wait."""
    owner = database.owner.login()
    before = admin.execute("SELECT count(*) FROM cairn.audit_heads").fetchone()
    started = time.monotonic()
    assert (
        _migration_code(lambda: pg_migration.apply_baseline(owner, lambda: NOW))
        == "catalogue_in_use"
    )
    assert (
        _migration_code(lambda: initialise_instance(owner, INSTANCE, NOW))
        == "catalogue_in_use"
    )
    assert time.monotonic() - started < 3
    assert admin.execute("SELECT count(*) FROM cairn.audit_heads").fetchone() == before
    lease.release()
    assert pg_migration.apply_baseline(owner, lambda: NOW) == Current(1)


def test_no_lease_is_taken_while_the_runner_works(
    database: PostgresDatabase,
    replacements: Callable[[], PostgresLease],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner holds the lease for its whole transaction, and on a
    catalogue that exists the gate with it."""
    seen: list[object] = []

    def paused(connection: Any) -> None:
        with pytest.raises(LeaseError) as refused:
            replacements().acquire()
        seen.append(refused.value.code)
        seen.append(_gate_is_free(database))

    monkeypatch.setattr(pg_migration, "_before_commit", paused)
    pg_migration.apply_baseline(database.owner.login(), lambda: NOW)
    assert seen == ["already_locked", False]
    monkeypatch.undo()
    replacements().acquire()


@pytest.mark.parametrize(
    "postgres_empty_database", [pg_catalogue.ARRANGEMENTS[0]], indirect=True
)
def test_the_runner_holds_the_lease_while_it_creates_a_catalogue(
    postgres_empty_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty database has no gate to lock; the lease alone covers the
    creation, through the commit."""
    seen: list[str] = []
    app = postgres_empty_database.app.login()

    def paused(connection: Any) -> None:
        late = PostgresLease(app, run_id=uuid4())
        with pytest.raises(LeaseError) as refused:
            late.acquire()
        seen.append(refused.value.code)

    monkeypatch.setattr(pg_migration, "_before_commit", paused)
    created = pg_migration.apply_baseline(
        postgres_empty_database.owner.login(), lambda: NOW
    )
    assert created == Created(1)
    assert seen == ["already_locked"]


def test_the_runner_waits_for_a_write_admitted_before_its_owner_lost_the_lease(
    database: PostgresDatabase,
    store: PostgresStore,
    lease: PostgresLease,
    admin: psycopg.Connection[Any],
) -> None:
    """A rebuild, or any write, is inside its transaction when its lease
    backend ends. The runner can take the lease then, and must not work
    beside that write: it queues at the gate until the write is over."""
    finished: list[object] = []
    owner = database.owner.login()
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("mid", AT))
        _end(admin, lease)
        thread = threading.Thread(
            target=lambda: finished.append(
                pg_migration.apply_baseline(owner, lambda: NOW)
            )
        )
        thread.start()
        _wait_until_blocked(admin)
        assert thread.is_alive() and not finished
        connection.commit()
    thread.join(10)
    assert finished == [Current(1)]
    assert _realms(admin) == ["mid"]


def test_the_runner_gives_up_on_a_gate_held_past_its_bound(
    database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg_migration, "LOCK_TIMEOUT", "300ms")
    with psycopg.connect(database.app.conninfo().reveal()) as holder:
        holder.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
        assert (
            _migration_code(
                lambda: pg_migration.apply_baseline(database.owner.login(), lambda: NOW)
            )
            == "catalogue_in_use"
        )


# --- No write path beside the fenced one (Task A4) ---------------------------------

_SRC = Path(pg_lease.__file__).resolve().parents[1]

# Every place in src/cairn that opens a PostgreSQL connection, and what it
# may do with it. A write to the catalogue goes through the store's pool,
# whose every write admission ends with the fence; nothing else here
# writes Cairn's rows but the lease's publication and the runner, each of
# which holds the lease itself.
POSTGRES_CONNECTIONS = {
    ("catalogue/postgres_store.py", "PostgresStore.__init__", "pool"): (
        "the store's pool: every transaction on it passes _admit"
    ),
    ("catalogue/postgres_store.py", "PostgresStore._resolve_utf8", "connect"): (
        "the column lookup at opening: a read transaction that reads the "
        "server's catalogues and nothing of Cairn's"
    ),
    ("catalogue/pg_lease.py", "PostgresLease._connect", "connect"): (
        "the lease's own session, read only, and the publication, which "
        "writes the gate row alone and only while it holds the lease"
    ),
    ("catalogue/pg_migration.py", "connect", "connect"): (
        "the runner and apply_privileges, as cairn_owner: the runner takes "
        "the lease and the gate itself; provisioning uses it for preflight "
        "and owned database DDL, never for Cairn row writes"
    ),
    ("catalogue/postgres_verifier.py", "_connect", "connect"): (
        "the verifier's engine connection, in a READ ONLY transaction"
    ),
    ("catalogue/pg_startup.py", "_connect", "connect"): (
        "the store's pre-publication preflight, as cairn_app, in one READ "
        "ONLY transaction that reads the server's catalogues and the "
        "definition digest, before anything is published"
    ),
    ("operations/pg_backup.py", "_create_backup", "connect"): (
        "the backup role's read-only snapshot, held until pg_dump exits"
    ),
    ("operations/pg_restore.py", "_control", "connect"): (
        "read-only restore and move preflight and outcome checks on the dedicated target"
    ),
    ("operations/pg_restore.py", "_write_owner_transaction", "connect"): (
        "restore-only transactions as the owner on the dedicated target: "
        "grants and gate seed prove the held lease; activation takes the lease "
        "and locks the verified gate before inserting the receipt"
    ),
    ("operations/move.py", "_write_move_transaction", "connect"): (
        "the move's private owner writer on the dedicated target: baseline, "
        "load and grants prove the held lease; activation holds the lease and "
        "locks the verified gate before inserting the receipt; closed, never "
        "rolled back over the wire, when a phase fails before COMMIT"
    ),
}

# Every place that opens a write transaction on the seam, a resolution's
# included, or begins a further one on a write connection. On PostgreSQL
# each goes through _admit.
SEAM_WRITES = {
    ("catalogue/extraction_cache.py", "ExtractionCacheStore._write", "write"),
    ("catalogue/postgres_verifier.py", "_admitted", "write"),
    ("catalogue/sqlite_verifier.py", "open_verification_connection", "write"),
    ("catalogue/transactions.py", "CatalogueTransactions.append_audit", "write"),
    ("catalogue/transactions.py", "CatalogueTransactions.mutate_idempotent", "write"),
    ("catalogue/transactions.py", "CatalogueTransactions.execute_compound", "write"),
    (
        "catalogue/transactions.py",
        "CatalogueTransactions._resolve_commit_ambiguity",
        "resolve",
    ),
    (
        "catalogue/transactions.py",
        "CatalogueTransactions._append_in_transaction",
        "begin",
    ),
}
# A call of the same shape that is not the seam's.
NOT_THE_SEAM = {
    # Path.resolve() on the secrets directory, a filesystem call.
    ("catalogue/pg_secrets.py", "check_directory", "resolve"),
    ("projection/graphiti.py", "GraphitiIndex._contain_tasks", "begin"),
}
# The server's handle (runtime/ownership.py, ServingStore): each forwards a
# block of the bound store, opened only once the handle's own block is
# entered while bound and not closed, and opens no transaction of its own.
PASS_THROUGH = {
    ("runtime/ownership.py", "_forward_write", "write"),
    ("runtime/ownership.py", "_forward_resolve", "resolve"),
}

# Every construction of a store or a lease in src/cairn (plan slice 4, PR D,
# Steps 2 and 3). The server's lifespan and the offline commands take
# theirs from the store factory. Any other construction needs a reason.
CONSTRUCTED = ("SqliteStore", "DataDirectoryLease", "PostgresStore", "PostgresLease")
CONSTRUCTIONS = {
    ("legacy_sqlite/schema13.py", "_open_reader", "SqliteStore"): (
        "verification of the private SQLite scratch copy, under the caller's "
        "source lease, with no store opened on the source"
    ),
    ("operations/move.py", "_take_source_lease", "DataDirectoryLease"): (
        "the move's offline source lease, held before making the private copy "
        "through receipt handling"
    ),
    ("operations/pg_restore.py", "_owner_lease", "PostgresLease"): (
        "the restore and move owner tenures on a dedicated target, with no store opened"
    ),
    ("runtime/ownership.py", "Owner._acquire_sqlite", "DataDirectoryLease"): (
        "the factory's SQLite lease, before its store, as before"
    ),
    ("runtime/ownership.py", "Owner._acquire_sqlite", "SqliteStore"): (
        "the factory's SQLite store, built once the lease is held"
    ),
    ("runtime/ownership.py", "Owner._acquire_postgres", "PostgresLease"): (
        "the factory's PostgreSQL lease, one per generation, with a fresh "
        "run identifier, held to the application role"
    ),
    ("runtime/ownership.py", "Owner._acquire_postgres", "PostgresStore"): (
        "the factory's PostgreSQL store, built after the preflight and the "
        "publication, for the published lease"
    ),
}


def _enclosing(tree: ast.Module) -> dict[int, str]:
    """The qualified name of the innermost function or class of each node."""
    names: dict[int, str] = {}

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}.{child.name}" if prefix else child.name
                for inner in ast.walk(child):
                    names[id(inner)] = name
                walk(child, name)
            else:
                walk(child, prefix)

    walk(tree, "")
    return names


Site = tuple[str, str, str]


def _calls(
    sources: dict[str, str] | None = None,
) -> tuple[Counter[Site], Counter[Site]]:
    """Every connection opening and every zero-argument ``write()``,
    ``resolve()`` or ``begin()`` call in ``sources`` (src/cairn by
    default), counted: a second call in a function already listed is a new
    site."""
    if sources is None:
        sources = {
            path.relative_to(_SRC).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted(_SRC.rglob("*.py"))
        }
    connections: Counter[Site] = Counter()
    writes: Counter[Site] = Counter()
    for relative, source in sources.items():
        tree = ast.parse(source)
        names = _enclosing(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            where = names.get(id(node), "<module>")
            function = node.func
            if isinstance(function, ast.Name) and function.id in {
                "ConnectionPool",
                "AsyncConnectionPool",
            }:
                connections[(relative, where, "pool")] += 1
            if not isinstance(function, ast.Attribute):
                continue
            if function.attr == "connect":
                receiver = function.value
                restore_connection = (
                    isinstance(receiver, ast.Name)
                    and receiver.id == "_RestoreConnection"
                ) or (
                    isinstance(receiver, ast.Attribute)
                    and receiver.attr == "_RestoreConnection"
                )
                if "psycopg" in ast.unparse(receiver) or restore_connection:
                    connections[(relative, where, "connect")] += 1
            if (
                function.attr in {"write", "begin", "resolve"}
                and not node.args
                and not node.keywords
            ):
                writes[(relative, where, function.attr)] += 1
    return connections, writes


def test_every_postgres_connection_and_every_seam_write_is_a_reviewed_one() -> None:
    """A module that opened a connection of its own, or a new opening of a
    write transaction, appears here and is reviewed against the fence
    before it is listed. That nothing else imports a driver at all is the
    statement registry's test of its adapter modules."""
    connections, writes = _calls()
    # Each listed site exactly once.
    assert connections == Counter(list(POSTGRES_CONNECTIONS))
    assert all(POSTGRES_CONNECTIONS.values())
    assert writes == Counter(SEAM_WRITES | NOT_THE_SEAM | PASS_THROUGH)
    # The store's own two go through the one admission function.
    store_source = Path(postgres_store.__file__).read_text(encoding="utf-8")
    assert store_source.count("def _admit(") == 1
    assert store_source.count("._admit(") == 3  # the lookup, a block, begin()


@pytest.mark.parametrize(
    ("path", "anchor", "addition", "kind", "count"),
    [
        (
            "catalogue/postgres_verifier.py",
            "    block = target.write()\n",
            "    target.write()\n",
            "writes",
            1,
        ),
        (
            "catalogue/pg_migration.py",
            "    try:\n        return psycopg.connect(**login.keywords(), autocommit=True)\n",
            "    psycopg.connect(**login.keywords())\n",
            "connections",
            1,
        ),
        (
            "operations/move.py",
            "    raw = pg_restore._RestoreConnection.connect(\n",
            "    pg_restore._RestoreConnection.connect()\n",
            "connections",
            1,
        ),
        (
            "operations/move.py",
            "    raw = pg_restore._RestoreConnection.connect(\n",
            "    Other_RestoreConnection.connect()\n",
            "connections",
            0,
        ),
    ],
)
def test_a_second_call_in_a_function_already_listed_is_noticed(
    path: str, anchor: str, addition: str, kind: str, count: int
) -> None:
    """The lists are of sites, not of functions: another connection or
    another write opened where one is already reviewed changes the count."""
    source = (_SRC / path).read_text(encoding="utf-8")
    assert source.count(anchor) == 1
    reviewed = _calls({path: source})
    changed = _calls({path: source.replace(anchor, addition + anchor)})
    index = 0 if kind == "connections" else 1
    assert sum(changed[index].values()) == sum(reviewed[index].values()) + count
    assert (changed[index] != reviewed[index]) == bool(count)
    assert changed[1 - index] == reviewed[1 - index]


def _constructions(sources: dict[str, str] | None = None) -> Counter[Site]:
    """Every call that constructs one of ``CONSTRUCTED`` in ``sources``
    (src/cairn by default), by name or as a module's attribute, counted per
    site."""
    if sources is None:
        sources = {
            path.relative_to(_SRC).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted(_SRC.rglob("*.py"))
        }
    found: Counter[Site] = Counter()
    for relative, source in sources.items():
        tree = ast.parse(source)
        names = _enclosing(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            called = (
                function.id
                if isinstance(function, ast.Name)
                else function.attr
                if isinstance(function, ast.Attribute)
                else None
            )
            if called in CONSTRUCTED:
                found[(relative, names.get(id(node), "<module>"), called)] += 1
    return found


def test_every_store_and_lease_construction_is_a_reviewed_one() -> None:
    """A store or a lease built anywhere but the factory bypasses its order
    and its unwinding; the few that remain are listed with the reason."""
    assert _constructions() == Counter(list(CONSTRUCTIONS))
    assert all(CONSTRUCTIONS.values())


@pytest.mark.parametrize(
    "addition",
    [
        "    SqliteStore(config.paths.data)\n",
        "    lease.DataDirectoryLease(config.paths.data, config.instance_id)\n",
    ],
)
def test_a_construction_outside_the_list_is_noticed(addition: str) -> None:
    path = "bootstrap/procedures.py"
    source = (_SRC / path).read_text(encoding="utf-8")
    anchor = "    owner = open_owner(config)\n"
    assert source.count(anchor) == 2
    reviewed = _constructions({path: source})
    changed = _constructions({path: source.replace(anchor, addition + anchor, 1)})
    assert sum(changed.values()) == sum(reviewed.values()) + 1
