"""The PostgreSQL store behind the catalogue seam (plan slice 3, PR C:
Task C2, Task C3 Steps 4 to 6 as amended by the registry addendum, the
addendum's run-time acceptance tests, and the gate race PR A requires).

Every store connects as ``cairn_app``.
Statements a test needs beyond the packaged registry are registered
through the tool (``support.pg_statements.build_document``), under the
same policy, on the test's own clone. "Nothing was sent" is shown by the
store's seam into libpq, ``postgres_store._send``.
"""

from __future__ import annotations

import _thread
import ast
import os
import secrets
import socket
import stat
import statistics
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import psycopg
import pytest
import test_pg_checks as checks
from psycopg import pq
from psycopg_pool import PoolTimeout
from support import pg_catalogue
from support import pg_statements as tool
from support.postgres import PostgresDatabase
from support.tamper import connect as pg_connect
from test_pg_triggers import _operation

from cairn.catalogue import postgres_store
from cairn.catalogue.pg_lease import STORE_STATEMENTS, PostgresLease
from cairn.catalogue.pg_migration import PgLogin, Secret, initialise_instance
from cairn.catalogue.pg_statements import (
    MAX_VALUES,
    StatementRefused,
    StatementRegistry,
    load_document,
    packaged_registry,
    postgres_octets,
)
from cairn.catalogue.postgres_store import OWN_STATEMENTS, PostgresStore
from cairn.catalogue.sql_scan import normalise, to_numbered
from cairn.catalogue.store import (
    StoreCommitUnknown,
    StoreConnection,
    StoreConstraintViolation,
    StoreContention,
    StoreError,
    StoreFenced,
    StoreImmutableViolation,
    StoreUnavailable,
    Utf8Text,
)
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import CatalogueTransactionError, _GuardedTransaction

PG = pytest.mark.postgres
MODULE = Path(postgres_store.__file__)
INSTANCE = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)
AT = canonical_timestamp(NOW)
DOCUMENT = load_document()

INSERT_REALM = "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)"
SELECT_REALMS = "SELECT realm_id FROM realms"
INSERT_PREPARATION = "INSERT INTO memory_session_preparations VALUES (?, ?, ?, ?, ?)"
INSERT_ABANDONMENT = "INSERT INTO memory_session_abandonments VALUES (?, ?, ?, ?)"
UPDATE_HEAD = (
    "UPDATE audit_heads SET last_sequence = ?, last_hash = ? WHERE chain_kind = ? "
    "AND chain_identity = ? AND last_sequence = ? AND last_hash = ?"
)
SELECT_HEAD = (
    "SELECT chain_kind, chain_identity, last_sequence, last_hash FROM audit_heads"
)
FACT_IN_LIST = "SELECT 1 FROM projection_outbox WHERE fact_id IN ({}) LIMIT 1"
INSERT_OUTBOX = (
    "INSERT INTO projection_outbox (work_id, kind, fact_id, mutation_id, "
    "created_at, attempts) VALUES (?, 'fact-rebuild', ?, NULL, ?, 0)"
)
INSERT_PRINCIPAL = (
    "INSERT INTO principals (principal_id, kind, label, created_at) VALUES (?, ?, ?, ?)"
)
INSERT_CREDENTIAL = (
    "INSERT INTO credentials (credential_id, principal_id, verifier, created_at, "
    "expires_at) VALUES (?, ?, ?, ?, NULL)"
)
INSERT_OPERATION = "INSERT INTO memory_session_operations VALUES (?, ?, ?, ?, ?, ?)"

# The statements these tests send beyond the packaged registry.
EXISTS = "SELECT EXISTS (SELECT 1 FROM realms WHERE realm_id = ?)"
COMPARISON = "SELECT realm_id = ? FROM realms"
DELETE_MIGRATION = "DELETE FROM schema_migrations WHERE version = ?"
SELECT_VERSION = "SELECT version FROM schema_migrations"
SELECT_SEQUENCE = "SELECT sequence FROM projection_outbox WHERE work_id = ?"
READS = {
    "plain": "SELECT reason FROM memory_session_abandonments",
    "join": (
        "SELECT a.reason FROM memory_session_abandonments a "
        "JOIN memory_sessions s ON s.session_id = a.session_id"
    ),
    # The policy refuses a sub-select in FROM ("range_table_entry"), so the
    # aliases are a table's and a column's.
    "alias": "SELECT a.reason AS why FROM memory_session_abandonments AS a",
    "star": "SELECT * FROM memory_session_abandonments",
}
PREPARATIONS = "SELECT * FROM memory_session_preparations"
RETURNING = INSERT_ABANDONMENT + " RETURNING reason"
OCTETS_REASON = (
    "SELECT cairn.octets(reason), octet_length(reason) "
    "FROM memory_session_abandonments WHERE turn_id = ?"
)
OCTETS_REALM = "SELECT cairn.octets(realm_id), octet_length(realm_id) FROM realms"
# Ordered by a key: the test's corrupt row takes the greatest mutation id.
ORDERED_REASONS = "SELECT reason FROM memory_session_abandonments ORDER BY mutation_id"
TEST_SHAPES = (
    ORDERED_REASONS,
    SELECT_HEAD,
    EXISTS,
    COMPARISON,
    DELETE_MIGRATION,
    SELECT_VERSION,
    SELECT_SEQUENCE,
    *READS.values(),
    PREPARATIONS,
    RETURNING,
    OCTETS_REASON,
    OCTETS_REALM,
)
# Offered to the tool and refused by its policy: Cairn issues no CTE.
CTE = "WITH a AS (SELECT reason FROM memory_session_abandonments) SELECT reason FROM a"

_REGISTRY: list[StatementRegistry] = []


def _registry(database: PostgresDatabase) -> StatementRegistry:
    """The packaged registry and the test shapes, extended once per process
    through the tool, on a clone of the template, under the same policy."""
    if not _REGISTRY:
        with pg_connect(database.conninfo()) as admin:
            _REGISTRY.append(
                tool.extended_registry(
                    admin, TEST_SHAPES, "tests/catalogue/test_store_postgres.py"
                )
            )
    return _REGISTRY[0]


# --- Fixtures ------------------------------------------------------------------


@dataclass
class Sent:
    text: str
    oids: tuple[int, ...] | None
    results: list[Any]


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Sent]:
    """Everything every store sends, through the seam into libpq."""
    log: list[Sent] = []
    real = postgres_store._libpq

    def recording(
        pgconn: Any,
        text: bytes,
        values: Sequence[bytes | None] | None,
        oids: Sequence[int] | None,
        wait: float,
    ) -> list[Any]:
        results = real(pgconn, text, values, oids, wait)
        log.append(Sent(text.decode(), None if oids is None else tuple(oids), results))
        return results

    monkeypatch.setattr(postgres_store, "_send", recording)
    return log


def _admin(database: PostgresDatabase) -> psycopg.Connection[Any]:
    return pg_connect(database.conninfo(), autocommit=True)


@pytest.fixture
def instance(postgres_database: PostgresDatabase) -> PostgresDatabase:
    """A clone with catalogue_metadata and the instance audit head."""
    initialise_instance(postgres_database.owner.login(), INSTANCE, NOW)
    return postgres_database


@pytest.fixture
def world(postgres_database: PostgresDatabase) -> PostgresDatabase:
    """A clone holding the differential tests' world: a session whose
    PREPARE_TURN and ABANDON_TURN are begun only, TURN prepared."""
    with pg_connect(postgres_database.conninfo()) as admin:
        pg_catalogue.without_recorded_baseline(admin)
        checks.PostgresSide(admin).write(checks._world())
        admin.commit()
    return postgres_database


Make = Callable[..., PostgresStore]


def _maker(database: PostgresDatabase, leases: pg_catalogue.Leases) -> Iterator[Make]:
    """Stores on ``database`` that share its one ownership lease, taken
    when the first is made."""
    stores: list[PostgresStore] = []

    def make(**options: Any) -> PostgresStore:
        options.setdefault("registry", _registry(database))
        options.setdefault("lease", leases.lease(database.app.login()))
        store = PostgresStore(database.app.login(), **options)
        stores.append(store)
        return store

    try:
        yield make
    finally:
        for store in stores:
            store.close()


@pytest.fixture
def make_store(
    instance: PostgresDatabase, postgres_leases: pg_catalogue.Leases
) -> Iterator[Make]:
    yield from _maker(instance, postgres_leases)


@pytest.fixture
def lease(
    instance: PostgresDatabase, postgres_leases: pg_catalogue.Leases
) -> PostgresLease:
    """The instance's ownership lease, on a direct connection: the one the
    ``make_store`` stores share, for a store a test builds itself."""
    return postgres_leases.lease(instance.app.login())


@pytest.fixture
def store(make_store: Make) -> PostgresStore:
    return make_store()


@pytest.fixture
def world_store(
    world: PostgresDatabase, postgres_leases: pg_catalogue.Leases
) -> Iterator[Make]:
    yield from _maker(world, postgres_leases)


def _add_realm(store: PostgresStore, realm: str) -> None:
    with store.write() as connection:
        connection.execute(INSERT_REALM, (realm, AT))
        connection.commit()


def _realms(connection: StoreConnection) -> list[str]:
    return sorted(row[0] for row in connection.execute(SELECT_REALMS).fetchall())


def _columns(database: PostgresDatabase, table: str) -> list[str]:
    with _admin(database) as admin:
        return [
            row[0]
            for row in admin.execute(
                "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass "
                "AND attnum > 0 AND NOT attisdropped ORDER BY attnum",
                (f"cairn.{table}",),
            )
        ]


def _values(database: PostgresDatabase, table: str, row: dict[str, Any]) -> list[Any]:
    """``row`` in the table's column order, caller text as ``Utf8Text`` in
    the seven utf8_bytes_columns."""
    return [
        Utf8Text(row[c])
        if isinstance(row[c], str) and (table, c) in pg_catalogue.UTF8_BYTES_COLUMNS
        else row[c]
        for c in _columns(database, table)
    ]


def _operations(database: PostgresDatabase, *names: str) -> list[str]:
    """Committed idempotency and operation rows for one mutation per name."""
    mutations, rows = [], []
    for name in names:
        mutation, held = _operation(name)
        mutations.append(mutation)
        rows += held
    with pg_connect(database.conninfo()) as admin:
        checks.PostgresSide(admin).write(rows)
        admin.commit()
    return mutations


def _abandonment(turn: str, mutation: str, reason: str = "why") -> dict[str, Any]:
    return checks._defaults()["memory_session_abandonments"] | {
        "turn_id": turn,
        "mutation_id": mutation,
        "reason": reason,
    }


def _preparation(turn: str, mutation: str) -> dict[str, Any]:
    return checks._defaults()["memory_session_preparations"] | {
        "turn_id": turn,
        "mutation_id": mutation,
    }


def _status(connection: Any) -> Any:
    return connection._pgconn.transaction_status


def _cause_state(error: BaseException) -> str | None:
    """The SQLSTATE the store's exception carries; it keeps no cause."""
    return getattr(error, "sqlstate", None)


# --- Store transactions ---------------------------------------------


@PG
def test_read_sees_one_snapshot_whatever_commits_meanwhile(
    store: PostgresStore,
) -> None:
    """The read transaction retains its REPEATABLE READ snapshot."""
    _add_realm(store, "alpha")
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]
        _add_realm(store, "beta")
        assert _realms(connection) == ["alpha"]
    with store.read() as connection:
        assert _realms(connection) == ["alpha", "beta"]


@PG
def test_read_cannot_write(store: PostgresStore) -> None:
    """The read-only transaction refuses a write with SQLSTATE 25006."""
    with store.read() as connection, pytest.raises(StoreError) as caught:
        connection.execute(INSERT_REALM, ("alpha", AT))
    assert _cause_state(caught.value) == "25006"
    with store.read() as connection:
        assert _realms(connection) == []


@PG
def test_uncommitted_write_is_rolled_back_on_exit(store: PostgresStore) -> None:
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("alpha", AT))
    with store.read() as connection:
        assert _realms(connection) == []


@PG
def test_execute_reports_affected_rows(store: PostgresStore) -> None:
    """Mirrors test_execute_reports_affected_rows. The policy refuses a
    multi-row VALUES (addendum round 2, answer 2), so the two rows go by
    executemany; an UPDATE reports its own count."""
    with store.write() as connection:
        result = connection.executemany(INSERT_REALM, [("alpha", AT), ("beta", AT)])
        assert result.rowcount == 2
        head = connection.execute(SELECT_HEAD).fetchone()
        updated = connection.execute(UPDATE_HEAD, (head[2], head[3], *head))
        assert updated.rowcount == 1
        connection.commit()


@PG
def test_constraint_failure_is_the_seam_exception(store: PostgresStore) -> None:
    """Mirrors test_constraint_failure_is_the_seam_exception_and_the_driver_one.
    No handler above the seam catches psycopg's classes, so the exception
    is the seam's alone; it is named by the constraint."""
    _add_realm(store, "alpha")
    with store.write() as connection, pytest.raises(StoreConstraintViolation) as caught:
        connection.execute(INSERT_REALM, ("alpha", AT))
    assert not isinstance(caught.value, StoreImmutableViolation)
    assert not isinstance(caught.value, psycopg.Error)
    assert _cause_state(caught.value) == "23505"
    assert caught.value.name == "realms_pkey"
    assert "realms_pkey" in str(caught.value)


@PG
def test_immutability_trigger_is_typed_with_its_code(
    instance: PostgresDatabase, store: PostgresStore
) -> None:
    """The application role holds no DELETE on
    schema_migrations, so this clone grants it to reach the trigger."""
    with _admin(instance) as admin:
        admin.execute("GRANT DELETE ON cairn.schema_migrations TO cairn_app")
    with store.read() as connection:
        version = connection.execute(SELECT_VERSION).fetchone()[0]
    with store.write() as connection, pytest.raises(StoreImmutableViolation) as caught:
        connection.execute(DELETE_MIGRATION, (version,))
    assert caught.value.code.startswith("immutable_")
    assert caught.value.name == caught.value.code
    assert _cause_state(caught.value) == "23Q01"


@PG
def test_second_writer_times_out_as_contention(make_store: Make) -> None:
    """Timing out on the write gate returns SQLSTATE 55P03."""
    holder, waiter = make_store(), make_store(lock_timeout_ms=100)
    with holder.write():
        with pytest.raises(StoreContention) as caught, waiter.write():
            pass
        assert _cause_state(caught.value) == "55P03"


@PG
def test_utf8_text_binds_as_its_utf8_octets(
    world: PostgresDatabase, world_store: Make, sent: list[Sent]
) -> None:
    """Mirrors test_utf8_text_binds_as_the_string_it_is: on PostgreSQL
    ``Utf8Text`` is refused at a text position and bound as bytes at a
    bytea one, and reads back as ``str``."""
    store = world_store()
    with store.write() as connection:
        before = len(sent)
        with pytest.raises(StatementRefused) as refused:
            connection.execute(INSERT_REALM, (Utf8Text("alpha"), AT))
        assert refused.value.code == "statement_value_type"
        assert len(sent) == before
        (mutation,) = _operations(world, "session-abandon")
        row = _abandonment(checks.REFS["ABANDON_TURN"], mutation, "é\x00")
        connection.execute(
            INSERT_ABANDONMENT, _values(world, "memory_session_abandonments", row)
        )
        connection.commit()
    with store.read() as connection:
        reasons = [r[0] for r in connection.execute(READS["plain"]).fetchall()]
    assert "é\x00" in reasons
    assert all(type(r) is str for r in reasons)


_CONTROL = [
    "COMMIT",
    "commit",
    "  ROLLBACK",
    "END",
    "BEGIN",
    "SAVEPOINT s",
    "RELEASE s",
]


@PG
@pytest.mark.parametrize("statement", _CONTROL)
def test_a_reader_cannot_end_its_own_snapshot(
    store: PostgresStore, sent: list[Sent], statement: str
) -> None:
    _add_realm(store, "alpha")
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]
        before = len(sent)
        with pytest.raises(StoreError):
            connection.execute(statement)
        assert len(sent) == before
        _add_realm(store, "beta")
        assert _realms(connection) == ["alpha"]


@PG
@pytest.mark.parametrize(
    "statement",
    ["/* hidden */ COMMIT", "-- hidden\nCOMMIT", "/* x */ BEGIN", "/**/end"],
)
def test_a_comment_does_not_hide_transaction_control(
    store: PostgresStore, sent: list[Sent], statement: str
) -> None:
    _add_realm(store, "alpha")
    with store.read() as connection:
        before = len(sent)
        with pytest.raises(StoreError):
            connection.execute(statement)
        assert len(sent) == before
        _add_realm(store, "beta")
        assert _realms(connection) == ["alpha"]


@PG
def test_a_writer_cannot_commit_behind_a_comment(store: PostgresStore) -> None:
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("alpha", AT))
        with pytest.raises(StoreError):
            connection.execute("/* note */ COMMIT")
        connection.rollback()
    with store.read() as connection:
        assert _realms(connection) == []


@PG
def test_a_fetch_failure_is_a_store_error(
    world: PostgresDatabase, world_store: Make
) -> None:
    """Mirrors test_a_fetch_failure_without_a_result_code_is_a_store_error,
    and Task C3 Step 5's last case: invalid UTF-8 a superuser placed in a
    utf8_bytes column raises StoreError at the fetch, not at execute."""
    (mutation,) = _operations(world, "session-abandon")
    with _admin(world) as admin:
        admin.execute(
            "INSERT INTO cairn.memory_session_abandonments VALUES (%s, %s, %s, %s)",
            (checks.SESSION, checks.REFS["ABANDON_TURN"], b"\xff\xfe", mutation),
        )
    store = world_store()
    with store.read() as connection:
        result = connection.execute(READS["plain"])
        with pytest.raises(StoreError):
            result.fetchall()


@PG
def test_a_writer_cannot_send_transaction_control_as_sql(
    store: PostgresStore, sent: list[Sent]
) -> None:
    with store.write() as connection:
        before = len(sent)
        with pytest.raises(StoreError):
            connection.execute("COMMIT")
        with pytest.raises(StoreError):
            connection.executemany("ROLLBACK", [()])
        assert len(sent) == before
        assert _status(connection) == psycopg.pq.TransactionStatus.INTRANS


def _fake(
    state: str | None,
    message: str,
    constraint: str | None = None,
    severity: str | None = "ERROR",
) -> psycopg.Error:
    diag = SimpleNamespace(
        message_primary=message,
        constraint_name=constraint,
        table_name=None,
        column_name=None,
        severity_nonlocalized=severity,
    )
    return cast(psycopg.Error, SimpleNamespace(sqlstate=state, diag=diag))


@pytest.mark.parametrize(
    "message",
    ["projection_outbox_identity_frozen", "evidence_outbox_identity_frozen"],
)
def test_frozen_identity_triggers_are_immutable_violations(message: str) -> None:
    raised = postgres_store.translated(_fake("23Q01", message))
    assert isinstance(raised, StoreImmutableViolation)
    assert raised.code == message


@pytest.mark.parametrize(
    "message", ["session_not_started", "workload_grant_requires_expiry"]
)
def test_other_trigger_refusals_are_constraint_violations(message: str) -> None:
    raised = postgres_store.translated(_fake("23Q01", message))
    assert isinstance(raised, StoreConstraintViolation)
    assert not isinstance(raised, StoreImmutableViolation)
    assert raised.name == message


@pytest.mark.parametrize("state", ["55P03", "57014"])
def test_a_busy_statement_in_a_write_is_contention_where_it_happens(
    state: str,
) -> None:
    raised = postgres_store.translated(_fake(state, "timeout"), writing=True)
    assert isinstance(raised, StoreContention)
    assert not isinstance(raised, StoreError)


@pytest.mark.parametrize("state", ["55P03", "57014"])
def test_a_busy_read_stays_a_general_store_error(state: str) -> None:
    raised = postgres_store.translated(_fake(state, "timeout"))
    assert type(raised) is StoreError


@pytest.mark.parametrize("writing", [False, True])
@pytest.mark.parametrize(
    "state", ["08000", "08001", "08003", "08004", "08006", "57P01", "57P02", "57P03"]
)
def test_a_lost_or_stopping_server_is_unavailable(state: str, writing: bool) -> None:
    """A connection exception or a server shutting down is the store being
    unreachable, which heals, not a damaged store: the retryable type,
    still a ``StoreError`` for every caller that catches that, with the
    same closed text and none of the server's message."""
    raised = postgres_store.translated(
        _fake(state, "terminating connection due to administrator command"),
        writing=writing,
    )
    assert isinstance(raised, StoreUnavailable)
    assert isinstance(raised, StoreError)
    assert str(raised) == f"{state} store_statement_failed"
    assert vars(raised)["sqlstate"] == state


@pytest.mark.parametrize(
    ("state", "severity"),
    [
        ("08006", "FATAL"),
        ("08007", "ERROR"),
        ("57P01", "FATAL"),
        ("57P01", "ERROR"),
        ("57P02", "FATAL"),
        ("58030", "ERROR"),
        ("XX000", "ERROR"),
        # A class that can refuse a COMMIT, but the backend ended with it.
        ("57014", "FATAL"),
        ("53200", "FATAL"),
        ("40001", "PANIC"),
        # libpq's own error result, with no message from the server.
        (None, None),
    ],
)
def test_a_lost_server_in_a_commits_result_is_commit_unknown(
    state: str | None, severity: str | None
) -> None:
    """At COMMIT it is not known that nothing was committed. Neither the
    retryable type nor the general failure says so: a caller takes both to
    mean that nothing was."""
    raised = postgres_store.translated(
        _fake(state, "x", severity=severity), writing=True, committing=True
    )
    assert type(raised) is StoreCommitUnknown
    assert str(raised) == "store_commit_unknown"


@pytest.mark.parametrize(
    ("state", "kind"),
    [
        ("23503", StoreConstraintViolation),
        ("23Q01", StoreConstraintViolation),
        ("40001", StoreError),
        ("40P01", StoreError),
        ("53100", StoreError),
        ("55P03", StoreContention),
        ("57014", StoreContention),
    ],
)
def test_a_refused_commit_keeps_its_type(state: str, kind: type[Exception]) -> None:
    raised = postgres_store.translated(_fake(state, "x"), writing=True, committing=True)
    assert type(raised) is kind


def _answers_commit(
    monkeypatch: pytest.MonkeyPatch, state: str, *, landed: bool
) -> None:
    """The next COMMIT takes effect or not, and is answered by a real server
    error result with ``state``, on a connection that stays open."""
    real = postgres_store._libpq
    left = [state]

    def answer(pgconn: Any, text: bytes, *rest: Any) -> list[Any]:
        if text != b"COMMIT" or not left:
            return real(pgconn, text, *rest)
        real(pgconn, b"COMMIT" if landed else b"ROLLBACK", *rest)
        raising = f"DO $$BEGIN RAISE SQLSTATE '{left.pop()}'; END$$"
        return real(pgconn, raising.encode(), *rest)

    monkeypatch.setattr(postgres_store, "_send", answer)


@PG
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not-landed"])
@pytest.mark.parametrize("state", ["57P01", "08006", "08007"])
def test_a_lost_server_answering_on_an_open_connection_is_commit_unknown(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch, state: str, landed: bool
) -> None:
    """libpq can still call the connection open when it gives the result.
    The connection is closed all the same: the pool never lends it again."""
    _answers_commit(monkeypatch, state, landed=landed)
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("alpha", AT))
        pgconn = connection._pgconn  # type: ignore[attr-defined]
        with pytest.raises(StoreCommitUnknown):
            connection.commit()
        assert pgconn.status == pq.ConnStatus.BAD
        # Nothing to send, and nothing raised over the outcome.
        connection.rollback()
    with store.read() as connection:
        assert connection._pgconn is not pgconn  # type: ignore[attr-defined]
        assert _realms(connection) == (["alpha"] if landed else [])


@PG
def test_an_error_after_a_confirmed_commit_is_commit_unknown(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server gives the COMMIT tag and then an ERROR of a class that
    refuses a COMMIT when it comes alone. The write is stored, so the error
    must not say that nothing was committed."""
    real = postgres_store._libpq
    tags: list[tuple[Any, Any]] = []

    def answer(pgconn: Any, text: bytes, *rest: Any) -> list[Any]:
        if text != b"COMMIT":
            return real(pgconn, text, *rest)
        raising = b"COMMIT; DO $$BEGIN RAISE SQLSTATE '53200'; END$$"
        results = real(pgconn, raising, *rest)
        tags.extend((result.status, result.command_status) for result in results)
        assert pgconn.status == pq.ConnStatus.OK
        return results

    monkeypatch.setattr(postgres_store, "_send", answer)
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("alpha", AT))
        pgconn = connection._pgconn  # type: ignore[attr-defined]
        with pytest.raises(StoreCommitUnknown):
            connection.commit()
        assert pgconn.status == pq.ConnStatus.BAD
    assert tags[0] == (pq.ExecStatus.COMMAND_OK, b"COMMIT")
    assert [status for status, _ in tags[1:]] == [pq.ExecStatus.FATAL_ERROR]
    with store.read() as reader:
        assert _realms(reader) == ["alpha"]


@PG
def test_a_backend_ended_during_its_commit_is_commit_unknown(
    instance: PostgresDatabase, store: PostgresStore
) -> None:
    """A real 57P01, given by the server to a COMMIT that is running."""
    with _admin(instance) as admin:
        admin.execute(
            "CREATE FUNCTION cairn.ends_backend() RETURNS trigger LANGUAGE plpgsql AS "
            "$$BEGIN PERFORM pg_terminate_backend(pg_backend_pid()); "
            "PERFORM pg_sleep(5); RETURN NULL; END$$"
        )
        admin.execute(
            "CREATE CONSTRAINT TRIGGER ends AFTER INSERT ON cairn.realms "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION cairn.ends_backend()"
        )
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("alpha", AT))
        with pytest.raises(StoreCommitUnknown):
            connection.commit()
    with store.read() as connection:
        assert _realms(connection) == []


@PG
@pytest.mark.parametrize("tag", [b"ROLLBACK", b"", None])
def test_a_commit_not_answered_as_one(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch, tag: bytes | None
) -> None:
    """The server's own ROLLBACK says that nothing was committed. No
    result, or another tag, says nothing."""
    real = postgres_store._libpq

    def answer(pgconn: Any, text: bytes, *rest: Any) -> list[Any]:
        results = real(pgconn, text, *rest)
        if text != b"COMMIT":
            return results
        if tag is None:
            return []
        return [SimpleNamespace(status=pq.ExecStatus.COMMAND_OK, command_status=tag)]

    monkeypatch.setattr(postgres_store, "_send", answer)
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("alpha", AT))
        with pytest.raises(Exception) as caught:
            connection.commit()
    expected = StoreError if tag == b"ROLLBACK" else StoreCommitUnknown
    assert type(caught.value) is expected


@pytest.mark.parametrize(
    "state",
    # 08007 is a transaction whose outcome is unknown; 08P01 a protocol
    # violation, which retrying does not heal.
    ["08007", "08P01", "XX000", "XX001", "XX002", "57P04", "22021", "42501", "25P03"],
)
def test_other_server_errors_stay_general_store_errors(state: str) -> None:
    for writing in (False, True):
        raised = postgres_store.translated(_fake(state, "x"), writing=writing)
        assert type(raised) is StoreError


def test_a_transport_failure_is_unavailable_except_at_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: object) -> list[Any]:
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(postgres_store, "_send", broken)
    pgconn = SimpleNamespace(finish=lambda: None)
    with pytest.raises(StoreUnavailable) as lost:
        postgres_store._exchange(pgconn, b"SELECT 1", None, None, 1.0)
    assert lost.value.args == ("store_connection_lost",)
    with pytest.raises(StoreCommitUnknown):
        postgres_store._exchange(pgconn, b"COMMIT", None, None, 1.0, committing=True)


def test_no_connection_from_the_pool_is_unavailable() -> None:
    class Exhausted:
        def getconn(self, timeout: float) -> Any:
            raise PoolTimeout("couldn't get a connection after 0.10 sec")

    store = object.__new__(PostgresStore)
    vars(store).update(_pool=Exhausted(), _pool_timeout=0.1)
    with pytest.raises(StoreUnavailable) as raised:
        store._checkout()
    assert raised.value.args == ("store_no_connection",)


@PG
def test_a_writer_cannot_run_a_statement_after_its_own_rollback(
    store: PostgresStore,
) -> None:
    with store.write() as connection:
        connection.rollback()
        with pytest.raises(StoreError):
            connection.execute(INSERT_REALM, ("alpha", AT))
        connection.begin()
        connection.execute(INSERT_REALM, ("alpha", AT))
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]


# --- attempt(): the savepoint (Task C4 Step 1) -------------------------------------


@PG
def test_an_attempt_undoes_only_its_own_rows_on_a_violation(
    store: PostgresStore, sent: list[Sent]
) -> None:
    """The statement after the failed attempt
    succeeds: no 25P02, and no recorded failure refuses it."""
    _add_realm(store, "alpha")
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("before", AT))
        with pytest.raises(StoreConstraintViolation), connection.attempt():
            connection.execute(INSERT_REALM, ("inside", AT))
            connection.execute(INSERT_REALM, ("alpha", AT))
        connection.execute(INSERT_REALM, ("after", AT))
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["after", "alpha", "before"]
    own = [entry.text for entry in sent if entry.oids is None]
    assert own.count("SAVEPOINT cairn_attempt") == 1
    assert own.count("ROLLBACK TO SAVEPOINT cairn_attempt") == 1
    assert own.count("RELEASE SAVEPOINT cairn_attempt") == 1


@PG
def test_a_successful_attempt_keeps_its_rows(store: PostgresStore) -> None:
    with store.write() as connection:
        with connection.attempt():
            connection.execute(INSERT_REALM, ("inside", AT))
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["inside"]


@PG
def test_another_error_inside_an_attempt_propagates(store: PostgresStore) -> None:
    """cairn_app holds no DELETE on schema_migrations: 42501, a general
    failure. It propagates, and the transaction stays failed, as it would
    without the savepoint."""
    with store.read() as connection:
        version = connection.execute(SELECT_VERSION).fetchone()[0]
    with store.write() as connection:
        with pytest.raises(StoreError) as caught, connection.attempt():
            connection.execute(INSERT_REALM, ("inside", AT))
            connection.execute(DELETE_MIGRATION, (version,))
        assert not isinstance(caught.value, StoreConstraintViolation)
        assert _cause_state(caught.value) == "42501"
        with pytest.raises(StoreError, match="an earlier statement failed"):
            connection.execute(INSERT_REALM, ("after", AT))
    with store.write() as connection:
        with pytest.raises(RuntimeError), connection.attempt():
            raise RuntimeError("not the store's")
        connection.execute(INSERT_REALM, ("after", AT))
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["after"]


@PG
def test_attempts_do_not_nest(store: PostgresStore) -> None:
    with store.write() as connection, connection.attempt():
        with pytest.raises(StoreError, match="do not nest"), connection.attempt():
            pass


@PG
def test_an_attempt_after_a_failure_is_refused(store: PostgresStore) -> None:
    _add_realm(store, "alpha")
    with store.write() as connection:
        with pytest.raises(StoreConstraintViolation):
            connection.execute(INSERT_REALM, ("alpha", AT))
        with pytest.raises(StoreError, match="an earlier statement failed"):
            connection.attempt().__enter__()


# --- The statement log (addendum point 11, round 1 answer 5) ----------------------

FAKE_PRODUCERS = (
    "from cairn.authority.gate import fetch_from\n"
    "\n"
    "\n"
    "def one(connection):\n"
    "    return fetch_from(connection)(SQL, ())\n"
    "\n"
    "\n"
    "def two(connection):\n"
    "    return fetch_from(connection)(SQL, ())\n"
)


def _fake_module(name: str, source: str) -> dict[str, Any]:
    """Functions whose frames are under src/cairn, as a producer's are."""
    namespace: dict[str, Any] = {}
    filename = str(MODULE.parents[1] / f"{name}.py")
    exec(compile(source, filename, "exec"), namespace)  # noqa: S102
    return namespace


@PG
def test_two_producers_through_one_forwarder_are_logged_as_two_sites(
    make_store: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "log"
    log.mkdir()
    store = make_store(statement_log=log)
    code = _fake_module("fake_pg_producers", FAKE_PRODUCERS)
    code["SQL"] = SELECT_REALMS
    with store.read() as connection:
        code["one"](connection)
        code["two"](connection)
        # The test's own statement: no producer.
        connection.execute(SELECT_REALMS)
    records = [r for r in tool.read_statement_log(log) if r["text"] == SELECT_REALMS]
    assert len(records) == 3
    assert {r["method"] for r in records} == {"execute"}
    assert all(r["shape"] == [SELECT_REALMS] for r in records)
    # The forwarder is recorded and passed over; the tool resolves the
    # producer's line against the module's source.
    root = tmp_path / "root"
    (root / "src" / "cairn").mkdir(parents=True)
    (root / "src" / "cairn" / "fake_pg_producers.py").write_text(FAKE_PRODUCERS)
    sites = tool.Sites(root)
    assert records[0]["frames"][0][::2] == [
        "src/cairn/authority/gate.py",
        "fetch_from.<locals>.fetch",
    ]
    assert [tool.logged_site(r["frames"], sites) for r in records] == [
        "src/cairn/fake_pg_producers.py::one#1",
        "src/cairn/fake_pg_producers.py::two#1",
        None,
    ]


@PG
def test_a_failed_statement_is_not_logged(
    make_store: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = make_store(statement_log=tmp_path)
    _add_realm(store, "alpha")
    with store.write() as connection:
        with pytest.raises(StoreConstraintViolation):
            connection.execute(INSERT_REALM, ("alpha", AT))
    inserts = [
        r for r in tool.read_statement_log(tmp_path) if r["shape"] == [INSERT_REALM]
    ]
    assert len(inserts) == 1
    assert (
        inserts[0]["text"]
        == "INSERT INTO realms (realm_id, created_at) VALUES ($1, $2)"
    )


@PG
def test_the_log_is_not_written_when_unset(
    make_store: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    store = make_store()
    _add_realm(store, "alpha")
    with store.read() as connection:
        assert type(connection) is postgres_store._Connection
        assert _realms(connection) == ["alpha"]
    with store.write() as connection:
        assert type(connection) is postgres_store._WriteConnection
    assert store._log is None
    assert list(tmp_path.iterdir()) == []


# --- Task C2 ---------------------------------------------------------------------


@PG
def test_opening_with_a_wrong_password_is_a_store_error(
    instance: PostgresDatabase,
    lease: PostgresLease,
) -> None:
    good = instance.app.login()
    bad = PgLogin(
        host=good.host,
        port=good.port,
        dbname=good.dbname,
        user=good.user,
        password=Secret("not-the-password"),
        parameters=good.parameters,
    )
    with pytest.raises(StoreError) as caught:
        PostgresStore(bad, lease=lease)
    assert "not-the-password" not in str(caught.value)
    assert str(caught.value).startswith("store_open_failed")


@PG
@pytest.mark.parametrize("entry", ["write", "begin"])
def test_admission_begins_read_committed_and_ends_with_the_fence(
    store: PostgresStore, sent: list[Sent], entry: str
) -> None:
    with store.write() as connection:
        if entry == "begin":
            connection.commit()
            sent.clear()
            connection.begin()
        (admission,) = [s for s in sent if s.text.startswith("BEGIN")]
        statements = admission.text.split("; ")
        assert statements[0] == "BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE"
        # The gate row locked first, and only then the lease.
        assert statements[-2] == (
            "SELECT epoch, run_id FROM cairn.instance_gate FOR UPDATE"
        )
        assert statements[-1].startswith(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_locks l "
        )
        gate, held = admission.results[-2:]
        assert gate.ntuples == 1
        assert (held.ntuples, held.get_value(0, 0)) == (1, b"t")


@PG
@pytest.mark.parametrize("entry", ["write", "begin"])
def test_a_missing_gate_row_refuses_the_write(
    instance: PostgresDatabase, store: PostgresStore, entry: str
) -> None:
    """None is refused; more than one cannot be made, since ``singleton``
    is the key and is checked to be 1."""
    with store.write() as connection:
        connection.commit()
        with _admin(instance) as admin, admin.transaction():
            admin.execute("SET LOCAL session_replication_role = replica")
            admin.execute("DELETE FROM cairn.instance_gate")
        if entry == "begin":
            with pytest.raises(StoreFenced):
                connection.begin()
    with pytest.raises(StoreFenced), store.write():
        pass
    with pytest.raises(StoreFenced), store.read():
        pass


@PG
def test_read_isolation_is_repeatable_read_read_only(
    store: PostgresStore, sent: list[Sent]
) -> None:
    with store.read():
        pass
    (admission,) = [s for s in sent if s.text.startswith("BEGIN")]
    assert admission.text.split("; ")[0] == (
        "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"
    )
    assert "FOR UPDATE" not in admission.text


@PG
@pytest.mark.parametrize(
    ("options", "state"),
    [
        ({"lock_timeout_ms": 100}, "55P03"),
        ({"lock_timeout_ms": 10_000, "statement_timeout_ms": 100}, "57014"),
    ],
)
def test_contention_at_write_and_at_begin_after_a_commit(
    make_store: Make, options: dict[str, int], state: str
) -> None:
    holder, waiter = make_store(), make_store(**options)
    with holder.write():
        with pytest.raises(StoreContention) as at_write, waiter.write():
            pass
    assert _cause_state(at_write.value) == state
    with waiter.write() as connection:
        connection.execute(INSERT_REALM, ("alpha", AT))
        connection.commit()
        with holder.write():
            started = time.monotonic()
            with pytest.raises(StoreContention) as at_begin:
                connection.begin()
            assert time.monotonic() - started >= 0.09
    assert _cause_state(at_begin.value) == state


@PG
def test_a_statement_that_ends_the_transaction_is_a_store_error(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second D13 layer. No registered statement can end the
    transaction, so the seam ends it behind the store's back."""
    real = postgres_store._libpq

    def ending(
        pgconn: Any, text: bytes, values: Any, oids: Any, wait: float
    ) -> list[Any]:
        results = real(pgconn, text, values, oids, wait)
        if oids is not None:
            pgconn.exec_(b"COMMIT")
        return results

    for opening in (store.read, store.write):
        monkeypatch.setattr(postgres_store, "_send", real)
        with opening() as connection:
            monkeypatch.setattr(postgres_store, "_send", ending)
            with pytest.raises(StoreError, match="ended the store's transaction"):
                connection.execute(SELECT_REALMS)
            with pytest.raises(StoreError, match="earlier statement failed"):
                connection.execute(SELECT_REALMS)


@PG
def test_the_error_map(
    world: PostgresDatabase, world_store: Make, sent: list[Sent]
) -> None:
    store = world_store()
    principal = checks._uuid(0xB001)
    cases: list[tuple[str, Sequence[object], type[Exception], str, str]] = [
        (
            INSERT_REALM,
            (checks.REALM, AT),
            StoreConstraintViolation,
            "23505",
            "realms_pkey",
        ),
        (
            INSERT_REALM,
            ("gamma", None),
            StoreConstraintViolation,
            "23502",
            "realms.created_at",
        ),
        (INSERT_REALM, ("gamma", "not a time"), StoreConstraintViolation, "23514", ""),
        (
            INSERT_CREDENTIAL,
            (checks._uuid(0xB002), principal, b"v" * 32, AT),
            StoreConstraintViolation,
            "23503",
            "",
        ),
        (
            INSERT_ABANDONMENT,
            _values(
                world,
                "memory_session_abandonments",
                _abandonment(checks.TURN, checks._uuid(0xB003)),
            ),
            StoreConstraintViolation,
            "23Q01",
            "",
        ),
        (INSERT_REALM, ("nul\x00", AT), StoreError, "22021", ""),
    ]
    guards = {
        t["message"]
        for t in pg_catalogue.manifest()["triggers"]
        if t["class"] == "insert_guard"
    }
    for sql, values, kind, state, name in cases:
        with store.write() as connection:
            with pytest.raises(kind) as caught:
                connection.execute(sql, values)
            assert _cause_state(caught.value) == state, (sql, caught.value)
            if kind is StoreError:
                assert type(caught.value) is StoreError
                continue
            violation = cast(StoreConstraintViolation, caught.value)
            assert not isinstance(violation, StoreImmutableViolation)
            if state == "23Q01":
                assert violation.name in guards
            elif name:
                assert violation.name == name
            else:
                assert violation.__cause__ is None
                assert violation.name
                assert violation.name in str(violation)
            # The failed transaction: the next statement names the
            # failure, and nothing is sent for it.
            before = len(sent)
            with pytest.raises(StoreError) as after:
                connection.execute(SELECT_REALMS)
            assert len(sent) == before
            assert "25P02" not in str(after.value)
            assert violation.name in str(after.value)


@PG
def test_a_deferred_key_fails_at_commit(world_store: Make) -> None:
    store = world_store()
    principal, mutation = checks._uuid(0xB101), checks._uuid(0xB102)
    with store.write() as connection:
        connection.execute(INSERT_PRINCIPAL, (principal, "human", "deferred", AT))
        connection.execute(
            INSERT_OPERATION,
            (
                mutation,
                principal,
                "session-prepare",
                checks._uuid(0xB103),
                bytes(32),
                AT,
            ),
        )
        with pytest.raises(StoreConstraintViolation) as caught:
            connection.commit()
    assert _cause_state(caught.value) == "23503"
    assert caught.value.__cause__ is None
    assert caught.value.name.endswith("_fkey")


@PG
def test_a_connection_lost_at_commit_is_commit_unknown(
    instance: PostgresDatabase, store: PostgresStore
) -> None:
    """Task C2 Step 3."""
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("alpha", AT))
        pid = connection._pgconn.backend_pid  # type: ignore[attr-defined]
        with _admin(instance) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        with pytest.raises(StoreCommitUnknown):
            connection.commit()
    # The pool replaced the lost connection.
    with store.read() as connection:
        assert _realms(connection) == []


@PG
def test_a_connection_lost_at_a_statement_is_a_store_error(
    instance: PostgresDatabase, store: PostgresStore
) -> None:
    with store.write() as connection:
        pid = connection._pgconn.backend_pid  # type: ignore[attr-defined]
        with _admin(instance) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        with pytest.raises(StoreError):
            connection.execute(SELECT_REALMS).fetchall()


@PG
def test_a_failed_transaction_is_rolled_back_on_exit(store: PostgresStore) -> None:
    _add_realm(store, "alpha")
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("beta", AT))
        with pytest.raises(StoreConstraintViolation):
            connection.execute(INSERT_REALM, ("alpha", AT))
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]


@PG
def test_boolean_result_values_are_integers(store: PostgresStore) -> None:
    _add_realm(store, "alpha")
    with store.read() as connection:
        found = connection.execute(EXISTS, ("alpha",)).fetchone()[0]
        missing = connection.execute(EXISTS, ("omega",)).fetchone()[0]
        compared = connection.execute(COMPARISON, ("alpha",)).fetchone()[0]
        result = connection.execute(SELECT_REALMS)
        description = result.description
    assert (found, missing, compared) == (1, 0, 1)
    assert all(type(v) is int for v in (found, missing, compared))
    assert result.rowcount == -1
    assert description is not None and description[0][0] == "realm_id"


def _read_back(sent: list[Sent]) -> tuple[str, ...]:
    admission = [s for s in sent if s.text.startswith("BEGIN")][-1]
    back = admission.results[postgres_store._READ_BACK_INDEX]
    return tuple(back.get_value(0, i).decode() for i in range(back.nfields))


EXPECTED_BACK = (
    # pgvector's schema last: public in the test template.
    "{pg_catalog,cairn,cairn_index,public}",
    "pg_catalog, cairn, cairn_index, public, pg_temp",
    "on",
    "UTF8",
    "on",
    "origin",
    # The default timeouts' wait bound, 5 s plus the 1 s margin.
    "6s",
)
# A read transaction's idle bound is the read idle bound: ten minutes.
EXPECTED_READ_BACK = (*EXPECTED_BACK[:-1], "10min")


# --- A read on another session's snapshot --------------------------------------


@PG
def test_a_read_given_a_snapshot_sees_what_its_exporter_sees(
    instance: PostgresDatabase, store: PostgresStore, sent: list[Sent]
) -> None:
    """Another session exports its snapshot; a realm is committed after;
    a read that adopts the snapshot does not see the realm, an ordinary
    read does. The adopting admission is the ordinary one with one
    statement more, right after BEGIN, and its settings are read back."""
    _add_realm(store, "before")
    with _admin(instance) as exporter:
        exporter.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = exporter.execute("SELECT pg_catalog.pg_export_snapshot()").fetchone()
        assert row is not None
        snapshot = str(row[0])
        _add_realm(store, "after")
        with store.read(snapshot=snapshot) as connection:
            assert _realms(connection) == ["before"]
        adopting = [s.text for s in sent if s.text.startswith("BEGIN")][-1]
        with store.read() as connection:
            assert _realms(connection) == ["after", "before"]
        ordinary = [s.text for s in sent if s.text.startswith("BEGIN")][-1]
        exporter.execute("ROLLBACK")
    begin = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; "
    assert adopting == ordinary.replace(
        begin, f"{begin}SET TRANSACTION SNAPSHOT '{snapshot}'; ", 1
    )
    assert adopting != ordinary


@PG
@pytest.mark.parametrize(
    "snapshot",
    [
        "",
        "x",
        "00000003-0000001B-1'; DROP TABLE cairn.realms; --",
        "00000003-0000001B-1 ",
        "00000003-0000001b-1",
        "00000003-0000001B",
        b"00000003-0000001B-1",
        7,
    ],
)
def test_a_malformed_snapshot_identifier_is_refused_and_nothing_is_sent(
    store: PostgresStore, sent: list[Sent], snapshot: Any
) -> None:
    with pytest.raises(ValueError, match="not a snapshot identifier"):
        store.read(snapshot=snapshot)
    assert sent == []


@PG
def test_a_snapshot_the_server_does_not_hold_fails_the_admission(
    store: PostgresStore,
) -> None:
    """Well formed and unknown: the server refuses it, the block is never
    entered, and the connection goes back usable."""
    _add_realm(store, "alpha")
    with pytest.raises(StoreError), store.read(snapshot="00000000-00000000-1"):
        raise AssertionError("entered")
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]


@PG
def test_a_role_default_does_not_reach_the_transaction(
    instance: PostgresDatabase, make_store: Make, sent: list[Sent]
) -> None:
    with _admin(instance) as admin:
        admin.execute(
            f'ALTER ROLE cairn_app IN DATABASE "{instance.dbname}" '
            "SET synchronous_commit = off"
        )
        admin.execute(
            f'ALTER ROLE cairn_app IN DATABASE "{instance.dbname}" '
            "SET search_path = public, pg_catalog"
        )
    with pg_connect(instance.app.conninfo()) as raw:
        assert raw.execute("SHOW synchronous_commit").fetchone() == ("off",)
    store = make_store()
    for opening, expected in (
        (store.read, EXPECTED_READ_BACK),
        (store.write, EXPECTED_BACK),
    ):
        sent.clear()
        with opening():
            pass
        assert _read_back(sent) == expected


@PG
def test_no_transaction_of_the_store_compiles_its_plans(
    instance: PostgresDatabase, make_store: Make, sent: list[Sent]
) -> None:
    """On a database whose sessions compile every plan, whatever its cost,
    the store's do not, in any kind of transaction it begins. Another
    session of the same role compiles as before, also while the store's
    transaction is open."""
    explain = "EXPLAIN (ANALYZE) SELECT count(*) FROM cairn.realms"
    with _admin(instance) as admin:
        for setting in ("jit = on", "jit_above_cost = 0"):
            admin.execute(f'ALTER DATABASE "{instance.dbname}" SET {setting}')

    def store_plan(connection: Any) -> str:
        (result,) = postgres_store._own(connection._pgconn, explain, 5)
        return "\n".join(
            result.get_value(row, 0).decode() for row in range(result.ntuples)
        )

    def other_plan(raw: psycopg.Connection[Any]) -> str:
        return "\n".join(row[0] for row in raw.execute(explain).fetchall())

    store = make_store()
    with pg_connect(instance.app.conninfo(), autocommit=True) as other:
        assert "JIT:" in other_plan(other)
        for opening in (store.read, store.write, store.resolve):
            with opening() as connection:
                plan = store_plan(connection)
                assert "Aggregate" in plan and "JIT:" not in plan
                assert "JIT:" in other_plan(other)
        exporter = _admin(instance)
        with exporter:
            exporter.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            row = exporter.execute("SELECT pg_catalog.pg_export_snapshot()").fetchone()
            assert row is not None
            with store.read(snapshot=str(row[0])) as connection:
                assert "JIT:" not in store_plan(connection)
        assert store.owned_now()
        assert other.execute("SHOW jit").fetchone() == ("on",)
    # The lookups at opening and owned_now() too: every BEGIN carries it.
    begun = [s.text for s in sent if s.text.startswith("BEGIN")]
    assert len(begun) == 6
    assert all("; SET LOCAL jit = off; " in text for text in begun)
    # The setting ended with the transaction, so a pooler's next client
    # does not inherit it.
    with store._pool.connection() as raw:
        assert raw.execute("SHOW jit").fetchone() == ("on",)


@PG
def test_a_session_setting_on_a_pooled_connection_does_not_reach_it(
    make_store: Make, sent: list[Sent], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = make_store(max_connections=1)
    recording = postgres_store._send

    def setting_first(
        pgconn: Any, text: bytes, values: Any, oids: Any, wait: float
    ) -> list[Any]:
        if text.startswith(b"BEGIN"):
            pgconn.exec_(b"SET synchronous_commit = off")
            pgconn.exec_(b"SET work_mem = '7MB'")
        return recording(pgconn, text, values, oids, wait)

    monkeypatch.setattr(postgres_store, "_send", setting_first)
    with store.write():
        pass
    assert _read_back(sent) == EXPECTED_BACK
    # RESET ALL went with the connection back to the pool.
    assert sent[-1].text == "RESET ALL"
    monkeypatch.setattr(postgres_store, "_send", recording)
    with store._pool.connection() as raw:
        assert raw.execute("SHOW synchronous_commit").fetchone() == ("on",)
        assert raw.execute("SHOW work_mem").fetchone() != ("7MB",)


@PG
@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"synchronous_commit = on", b"synchronous_commit = off"),
        (b"client_encoding = 'UTF8'", b"client_encoding = 'LATIN1'"),
        (
            b"search_path = pg_catalog, cairn, cairn_index, public, pg_temp",
            b"search_path = cairn, pg_catalog, cairn_index, public, pg_temp",
        ),
        # The write bound, 6000, and the read bound, 600000, both.
        (
            b"idle_in_transaction_session_timeout = 6",
            b"idle_in_transaction_session_timeout = 7",
        ),
    ],
)
def test_a_read_back_that_differs_is_a_store_error(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch, old: bytes, new: bytes
) -> None:
    real = postgres_store._libpq

    def rewriting(
        pgconn: Any, text: bytes, values: Any, oids: Any, wait: float
    ) -> list[Any]:
        return real(pgconn, text.replace(old, new), values, oids, wait)

    monkeypatch.setattr(postgres_store, "_send", rewriting)
    for opening in (store.read, store.write):
        with pytest.raises(StoreError, match="settings differ"), opening():
            pass


# --- Task C3: bytes on real tables -------------------------------------------------

_WRONG: dict[str, list[object]] = {
    "text": [b"x", 1, True, Utf8Text("x"), 1.5],
    "bytea": ["x", 1, True, 1.5],
    "bigint": ["1", b"1", True, 1.5],
}


@PG
def test_each_wrong_pairing_is_refused_before_sending(
    store: PostgresStore, sent: list[Sent]
) -> None:
    """INSERT (text), UPDATE (assigned and compared bigint, bytea and
    text) and a compared text parameter: each wrong Python type is refused,
    nothing is sent, the transaction stays open and no row changes."""
    with store.read() as connection:
        head = connection.execute(SELECT_HEAD).fetchone()
    right_update = (head[2], head[3], *head)
    calls = [
        (INSERT_REALM, ("alpha", AT), ["text", "text"]),
        (
            UPDATE_HEAD,
            right_update,
            ["bigint", "bytea", "text", "text", "bigint", "bytea"],
        ),
        ("SELECT 1 FROM realms WHERE realm_id = ?", ("alpha",), ["text"]),
    ]
    with store.write() as connection:
        for sql, right, kinds in calls:
            for index, kind in enumerate(kinds):
                for wrong in _WRONG[kind]:
                    values = list(right)
                    values[index] = wrong
                    before = len(sent)
                    with pytest.raises(StatementRefused) as refused:
                        connection.execute(sql, values)
                    assert refused.value.code == "statement_value_type"
                    assert len(sent) == before
            assert _status(connection) == psycopg.pq.TransactionStatus.INTRANS
        assert _realms(connection) == []
        assert connection.execute(SELECT_HEAD).fetchone() == head
        # Each right pairing round-trips.
        connection.execute(INSERT_REALM, ("alpha", AT))
        assert connection.execute(UPDATE_HEAD, right_update).rowcount == 1
        assert connection.execute(
            "SELECT 1 FROM realms WHERE realm_id = ?", ("alpha",)
        ).fetchall() == [(1,)]
        assert connection.execute(SELECT_HEAD).fetchone() == head


@PG
def test_a_plain_str_for_a_utf8_column_is_refused(
    world: PostgresDatabase, world_store: Make, sent: list[Sent]
) -> None:
    store = world_store()
    (mutation,) = _operations(world, "session-abandon")
    row = _abandonment(checks.REFS["ABANDON_TURN"], mutation)
    values = [
        str(v) if isinstance(v, Utf8Text) else v
        for v in _values(world, "memory_session_abandonments", row)
    ]
    with store.write() as connection:
        before = len(sent)
        with pytest.raises(StatementRefused) as refused:
            connection.execute(INSERT_ABANDONMENT, values)
        assert refused.value.code == "statement_value_type"
        assert len(sent) == before


@PG
def test_what_the_server_alone_does_with_a_mismatched_type(
    instance: PostgresDatabase,
) -> None:
    """Task C3 Step 4's record, with the store's check out of the way: the
    seam's libpq call with the wrong OID. On the pinned server a bytea
    parameter assigned to a text column becomes its hex text, which only
    the column's CHECK refuses here; a text
    parameter assigned to a bytea column is refused (42804)."""
    with pg_connect(instance.app.conninfo(), autocommit=True) as raw:
        pgconn = raw.pgconn
        postgres_store._libpq(pgconn, b"BEGIN", None, None, 5.0)
        (stored,) = postgres_store._libpq(
            pgconn,
            b"INSERT INTO cairn.principals (principal_id, kind, label, created_at) "
            b"VALUES ($1, 'human', $2, $3) RETURNING label",
            [checks._uuid(0xD001).encode(), b"ab", AT.encode()],
            [25, 17, 25],
            5.0,
        )
        # Converted to its hex text without an error; only the column's
        # CHECK stands between it and the table.
        assert stored.error_field(psycopg.pq.DiagnosticField.SQLSTATE) == b"23514"
        detail = stored.error_field(psycopg.pq.DiagnosticField.MESSAGE_DETAIL)
        assert b"human, \\x6162," in detail
        postgres_store._libpq(pgconn, b"ROLLBACK", None, None, 5.0)
        postgres_store._libpq(pgconn, b"BEGIN", None, None, 5.0)
        (refused,) = postgres_store._libpq(
            pgconn,
            b"UPDATE cairn.audit_heads SET last_hash = $1",
            [b"x"],
            [25],
            5.0,
        )
        assert refused.error_field(psycopg.pq.DiagnosticField.SQLSTATE) == b"42804"
        postgres_store._libpq(pgconn, b"ROLLBACK", None, None, 5.0)


# --- Task C3 Step 5: reads ----------------------------------------------------------


@PG
def test_utf8_columns_read_as_str_and_blobs_as_bytes(
    world: PostgresDatabase, world_store: Make
) -> None:
    store = world_store()
    prepare, abandon = _operations(world, "session-prepare", "session-abandon")
    reason = "naïve\x00reason"
    with store.write() as connection:
        returned = connection.execute(
            RETURNING,
            _values(
                world,
                "memory_session_abandonments",
                _abandonment(checks.REFS["ABANDON_TURN"], abandon, reason),
            ),
        ).fetchall()
        connection.execute(
            INSERT_PREPARATION,
            _values(
                world,
                "memory_session_preparations",
                _preparation(checks.REFS["PREPARE_TURN"], prepare),
            ),
        )
        connection.commit()
    assert returned == [(reason,)]
    columns = _columns(world, "memory_session_abandonments")
    with store.read() as connection:
        for name, sql in READS.items():
            rows = connection.execute(sql).fetchall()
            values = [
                r[columns.index("reason")] if name == "star" else r[0] for r in rows
            ]
            assert reason in values, name
            assert all(type(v) is str for v in values), name
        payloads = connection.execute(PREPARATIONS).fetchall()
        octets = connection.execute(
            OCTETS_REASON, (checks.REFS["ABANDON_TURN"],)
        ).fetchone()
        realm = connection.execute(OCTETS_REALM).fetchone()
    assert payloads and all(type(row[2]) is bytes for row in payloads)
    assert octets == (reason.encode(), len(reason.encode()))
    assert realm == (checks.REALM.encode(), len(checks.REALM))


@PG
def test_a_cte_is_refused_by_the_policy(instance: PostgresDatabase) -> None:
    """Task C3 Step 5 names a CTE; the addendum's policy refuses every CTE
    (round 1, answer 1), so no CTE read can be registered or sent."""
    with pg_connect(instance.conninfo()) as admin:
        _, refused = tool.build_document(admin, {normalise(CTE)[0]: {"test"}})
    assert list(refused) == [normalise(CTE)[0]]


# --- The addendum's run-time acceptance tests -----------------------------------------

_AUTHORISER = (
    "BEGIN",
    "COMMIT",
    "END",
    "ROLLBACK",
    "SAVEPOINT s",
    "RELEASE s",
    "ROLLBACK TO s",
)
_REFUSED = (
    *_AUTHORISER,
    *(f"/* hidden */ {word}" for word in _AUTHORISER),
    "SET synchronous_commit = off",
    "RESET ALL",
    "DO $$ BEGIN END $$",
    "CALL p()",
    "LOCK cairn.realms",
    "COPY cairn.realms TO STDOUT",
    "LISTEN x",
    "PREPARE p AS SELECT 1",
    "EXECUTE p",
    "UPDATE pg_settings SET setting = 'off' WHERE name = 'synchronous_commit'",
    "SELECT set_config('synchronous_commit', 'off', false)",
    "SELECT pg_terminate_backend(pg_backend_pid())",
    SELECT_REALMS.replace("realms", "realmz"),
    f"{SELECT_REALMS}; {SELECT_REALMS}",
)


@PG
def test_unregistered_statements_send_nothing_and_change_nothing(
    store: PostgresStore, sent: list[Sent]
) -> None:
    _add_realm(store, "alpha")
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("beta", AT))
        for sql in _REFUSED:
            before = len(sent)
            with pytest.raises(StatementRefused) as refused:
                connection.execute(sql)
            assert refused.value.code == "statement_not_registered", sql
            with pytest.raises(StatementRefused):
                connection.executemany(sql, [()])
            assert len(sent) == before, sql
            assert _status(connection) == psycopg.pq.TransactionStatus.INTRANS
        assert _realms(connection) == ["alpha", "beta"]
        connection.commit()
    with store.read():
        pass
    assert _read_back(sent) == EXPECTED_READ_BACK


@PG
def test_the_identity_insert_is_accepted_and_allocates(world_store: Make) -> None:
    store = world_store()
    work = [checks._uuid(0xC001), checks._uuid(0xC002)]
    with store.write() as connection:
        for work_id in work:
            connection.execute(INSERT_OUTBOX, (work_id, checks.REFS["FACT"], AT))
        sequences = [
            connection.execute(SELECT_SEQUENCE, (w,)).fetchone()[0] for w in work
        ]
        connection.commit()
    assert all(type(s) is int for s in sequences)
    assert sequences[1] > sequences[0]


@PG
def test_the_wire_carries_the_registered_type_vector(
    store: PostgresStore, sent: list[Sent]
) -> None:
    registry = _registry_of(store)
    with store.write() as connection:
        head = connection.execute(SELECT_HEAD).fetchone()
        sent.clear()
        connection.execute(UPDATE_HEAD, (head[2], head[3], *head))
        connection.executemany(INSERT_REALM, [("alpha", AT), ("beta", AT)])
        connection.rollback()
    update = registry.bind(UPDATE_HEAD, (head[2], head[3], *head))
    insert = registry.bind(INSERT_REALM, ("alpha", AT))
    typed = [s for s in sent if s.oids is not None]
    assert [s.oids for s in typed] == [
        update.type_oids,
        insert.type_oids,
        insert.type_oids,
    ]
    assert update.type_oids == (20, 17, 25, 25, 20, 17)
    assert typed[0].text.startswith("UPDATE audit_heads SET last_sequence = $1")


def _registry_of(store: PostgresStore) -> StatementRegistry:
    return store._registry


@PG
def test_a_batch_whose_last_row_is_wrong_sends_nothing(
    store: PostgresStore, sent: list[Sent]
) -> None:
    with store.write() as connection:
        before = len(sent)
        with pytest.raises(StatementRefused):
            connection.executemany(
                INSERT_REALM, [("alpha", AT), ("beta", AT), ("gamma", 1)]
            )
        assert len(sent) == before
        assert _realms(connection) == []


@PG
def test_the_value_cap_applies_before_send(
    store: PostgresStore, sent: list[Sent]
) -> None:
    with store.read() as connection:
        values = [checks._uuid(n) for n in range(MAX_VALUES)]
        sql = FACT_IN_LIST.format(", ".join("?" * MAX_VALUES))
        assert connection.execute(sql, values).fetchall() == []
        before = len(sent)
        with pytest.raises(StatementRefused) as refused:
            connection.execute(
                FACT_IN_LIST.format(", ".join("?" * (MAX_VALUES + 1))),
                [*values, "x"],
            )
        assert refused.value.code == "statement_too_many_values"
        assert len(sent) == before


# --- The gate race (PR A's requirement of PR C) --------------------------------------


def _waiting_on_a_lock(database: PostgresDatabase) -> bool:
    with _admin(database) as admin:
        row = admin.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND wait_event_type = 'Lock'"
        ).fetchone()
    return row is not None and row[0] > 0


@PG
def test_the_gate_serialises_the_insert_guards(
    world: PostgresDatabase, world_store: Make
) -> None:
    """Two writers insert a preparation and an abandonment for one turn.
    Without the gate, at READ COMMITTED, both commit; through the stores
    the second waits at the gate and its insert guard then sees the first
    and refuses it."""
    mutations = _operations(
        world,
        "session-prepare",
        "session-abandon",
        "session-prepare",
        "session-abandon",
    )
    ungated, gated = checks.REFS["PREPARE_TURN"], checks.REFS["ABANDON_TURN"]

    def raw_values(table: str, row: dict[str, Any]) -> list[Any]:
        return [
            v.encode() if isinstance(v, Utf8Text) else v
            for v in _values(world, table, row)
        ]

    conninfo = world.app.conninfo()
    with pg_connect(conninfo) as one, pg_connect(conninfo) as two:
        for raw in (one, two):
            raw.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
            raw.execute(
                "SET LOCAL search_path = pg_catalog, cairn, cairn_index, pg_temp"
            )
        one.execute(
            INSERT_PREPARATION.replace("?", "%s"),
            raw_values(
                "memory_session_preparations", _preparation(ungated, mutations[0])
            ),
        )
        two.execute(
            INSERT_ABANDONMENT.replace("?", "%s"),
            raw_values(
                "memory_session_abandonments", _abandonment(ungated, mutations[1])
            ),
        )
        one.commit()
        two.commit()

    first, second = world_store(), world_store()
    outcome: list[BaseException | None] = []

    def abandon() -> None:
        try:
            with second.write() as connection:
                connection.execute(
                    INSERT_ABANDONMENT,
                    _values(
                        world,
                        "memory_session_abandonments",
                        _abandonment(gated, mutations[3]),
                    ),
                )
                connection.commit()
        except BaseException as error:
            outcome.append(error)
        else:
            outcome.append(None)

    with first.write() as connection:
        connection.execute(
            INSERT_PREPARATION,
            _values(
                world, "memory_session_preparations", _preparation(gated, mutations[2])
            ),
        )
        waiter = threading.Thread(target=abandon)
        waiter.start()
        deadline = time.monotonic() + 4
        while not _waiting_on_a_lock(world):
            assert time.monotonic() < deadline, (
                f"the second writer never waited: {outcome}"
            )
            time.sleep(0.02)
        connection.commit()
    waiter.join(10)
    (error,) = outcome
    assert isinstance(error, StoreConstraintViolation), error
    assert _cause_state(error) == "23Q01"
    with _admin(world) as admin:
        held = admin.execute(
            "SELECT (SELECT count(*) FROM cairn.memory_session_preparations "
            "WHERE turn_id = %s), (SELECT count(*) FROM "
            "cairn.memory_session_abandonments WHERE turn_id = %s), "
            "(SELECT count(*) FROM cairn.memory_session_preparations WHERE turn_id = %s), "
            "(SELECT count(*) FROM cairn.memory_session_abandonments WHERE turn_id = %s)",
            (ungated, ungated, gated, gated),
        ).fetchone()
    assert held == (1, 1, 1, 0)


# --- Review round 1: a handle's lifetime ---------------------------------------


@PG
def test_a_handle_is_dead_once_its_block_ends(
    make_store: Make, sent: list[Sent]
) -> None:
    """With one pooled connection, every handle kept past its block, and an
    attempt made or entered inside it, is refused and sends nothing, while
    the next caller's transaction on the same backend is unaffected."""
    store = make_store(max_connections=1)
    with store.write() as stale:
        pid = stale._pgconn.backend_pid  # type: ignore[attr-defined]
        made = stale.attempt()
        entered = stale.attempt()
        entered.__enter__()
    with store.read() as stale_read:
        result = stale_read.execute(SELECT_REALMS)
    with store.write() as theirs:
        assert theirs._pgconn.backend_pid == pid  # type: ignore[attr-defined]
        theirs.execute(INSERT_REALM, ("theirs", AT))
        before = len(sent)
        calls: list[Callable[[], object]] = [
            lambda: stale.execute(INSERT_REALM, ("stale", AT)),
            lambda: stale.executemany(INSERT_REALM, [("stale", AT)]),
            stale.commit,
            stale.rollback,
            stale.begin,
            lambda: stale.attempt().__enter__(),
            made.__enter__,
            lambda: entered.__exit__(None, None, None),
            lambda: stale_read.execute(SELECT_REALMS),
        ]
        for call in calls:
            with pytest.raises(StoreError, match="store_connection_finished"):
                call()
        assert len(sent) == before
        assert _status(theirs) == psycopg.pq.TransactionStatus.INTRANS
        assert _realms(theirs) == ["theirs"]
        theirs.commit()
    # A result is held in memory; reading it touches no connection.
    assert result.fetchall() == []
    with store.read() as connection:
        assert _realms(connection) == ["theirs"]


def _on_another_thread(call: Callable[[], object]) -> BaseException | None:
    outcome: list[BaseException] = []

    def run() -> None:
        try:
            call()
        except BaseException as error:
            outcome.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(10)
    assert not thread.is_alive()
    return outcome[0] if outcome else None


@PG
def test_a_live_handle_refuses_every_other_thread(
    make_store: Make, sent: list[Sent]
) -> None:
    """Each SQL and transaction method of a live handle, entering and
    leaving an attempt, and the block's exit are refused on another thread
    and send nothing; the owner's transaction goes on. A refused exit of an
    attempt leaves it entered, so the transaction can only be rolled back."""
    store = make_store(max_connections=1)
    block = store.write()
    connection = block.__enter__()
    connection.execute(INSERT_REALM, ("mine", AT))
    entered = connection.attempt()
    entered.__enter__()
    connection.execute(INSERT_REALM, ("inside", AT))
    calls: list[Callable[[], object]] = [
        lambda: connection.execute(INSERT_REALM, ("other", AT)),
        lambda: connection.executemany(INSERT_REALM, [("other", AT)]),
        connection.commit,
        connection.rollback,
        connection.begin,
        lambda: connection.attempt().__enter__(),
        lambda: block.__exit__(None, None, None),
    ]
    before = len(sent)
    refused = [str(_on_another_thread(call)) for call in calls]
    assert refused == ["store_connection_wrong_thread"] * len(calls)
    assert len(sent) == before
    entered.__exit__(None, None, None)
    assert _realms(connection) == ["inside", "mine"]
    connection.commit()
    connection.begin()
    connection.execute(INSERT_REALM, ("later", AT))
    spent = connection.attempt()
    spent.__enter__()
    before = len(sent)
    error = _on_another_thread(lambda: spent.__exit__(None, None, None))
    assert str(error) == "store_connection_wrong_thread"
    assert len(sent) == before
    with pytest.raises(StoreError, match="inside an attempt"):
        connection.commit()
    block.__exit__(None, None, None)
    with store.read() as reader:
        assert _realms(reader) == ["inside", "mine"]
    assert connection.octets("reason") == postgres_octets("reason")


@PG
def test_a_call_started_on_another_thread_cannot_reach_the_next_caller(
    make_store: Make, sent: list[Sent], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Thread B takes the handle and calls commit() while A is in the
    block; were it not refused at once, it would hold just before sending.
    A leaves the block, the next caller opens a transaction on the same
    backend, B resumes: B is refused and the next caller's transaction is
    intact."""
    store = make_store(max_connections=1)
    recording = postgres_store._send
    ready, reached, resume = threading.Event(), threading.Event(), threading.Event()
    others: list[int] = []

    def pausing(
        pgconn: Any, text: bytes, values: Any, oids: Any, wait: float
    ) -> list[Any]:
        if threading.get_ident() in others:
            reached.set()
            resume.wait(10)
        return recording(pgconn, text, values, oids, wait)

    monkeypatch.setattr(postgres_store, "_send", pausing)
    outcome: list[BaseException] = []
    with store.write() as stale:
        pid = stale._pgconn.backend_pid  # type: ignore[attr-defined]
        stale.execute(INSERT_REALM, ("mine", AT))

        def late_commit() -> None:
            others.append(threading.get_ident())
            ready.set()
            try:
                stale.commit()
            except BaseException as error:
                outcome.append(error)

        thread = threading.Thread(target=late_commit)
        thread.start()
        assert ready.wait(10)
        reached.wait(1)
    with store.write() as theirs:
        assert theirs._pgconn.backend_pid == pid  # type: ignore[attr-defined]
        theirs.execute(INSERT_REALM, ("theirs", AT))
        before = len(sent)
        resume.set()
        thread.join(10)
        assert not thread.is_alive()
        assert [str(error) for error in outcome] == ["store_connection_wrong_thread"]
        assert len(sent) == before
        assert _status(theirs) == psycopg.pq.TransactionStatus.INTRANS
        assert _realms(theirs) == ["theirs"]
        theirs.commit()
    with store.read() as connection:
        assert _realms(connection) == ["theirs"]


# --- Review round 3: ownership is secured before anything is borrowed ----------


def _settled(store: PostgresStore) -> int:
    """The pool's idle connections once every connection it counts is idle in
    it. ``pool_size`` counts a connection from the moment the pool starts to
    open it, in the background, and ``pool_available`` only once it is open,
    so the two agree only when nothing is borrowed and nothing is opening."""
    deadline = time.monotonic() + 10
    while True:
        stats = store._pool.get_stats()
        if stats["pool_available"] == stats["pool_size"] and not stats.get(
            "requests_waiting"
        ):
            return stats["pool_available"]
        assert time.monotonic() < deadline, stats
        time.sleep(0.001)


class _Ledger:
    """Records each checkout and checkin with the thread making it, and
    holds the first checkout, before it borrows, until released."""

    def __init__(self, store: PostgresStore, monkeypatch: pytest.MonkeyPatch) -> None:
        self.held, self.release = threading.Event(), threading.Event()
        self.out: list[tuple[threading.Thread, Any]] = []
        self.back: list[tuple[threading.Thread, Any]] = []
        checkout, checkin = store._checkout, store._checkin
        first = [True]
        lock = threading.Lock()

        def holding() -> Any:
            with lock:
                hold, first[0] = first[0], False
            if hold:
                self.held.set()
                assert self.release.wait(10)
            raw = checkout()
            self.out.append((threading.current_thread(), raw))
            return raw

        def recording(raw: Any) -> None:
            self.back.append((threading.current_thread(), raw))
            checkin(raw)

        monkeypatch.setattr(store, "_checkout", holding)
        monkeypatch.setattr(store, "_checkin", recording)


@PG
def test_a_second_entry_of_one_block_borrows_nothing(
    make_store: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first entry is held at checkout; a second entry of the same block
    object, on another thread, is refused at once and borrows nothing; the
    first then enters, its handle works, and the pool is as it was."""
    store = make_store(max_connections=2)
    with store.read():
        pass
    start = _settled(store)
    ledger = _Ledger(store, monkeypatch)
    block = store.write()
    realms: list[list[str]] = []

    def enter() -> None:
        with block as connection:
            connection.execute(INSERT_REALM, ("won", AT))
            realms.append(_realms(connection))
            connection.commit()

    first = threading.Thread(target=enter)
    first.start()
    try:
        assert ledger.held.wait(10)
        error = _on_another_thread(block.__enter__)
        assert isinstance(error, StoreError)
        assert str(error) == "a block is entered once"
        assert ledger.out == []
    finally:
        ledger.release.set()
        first.join(10)
    assert not first.is_alive()
    assert realms == [["won"]]
    assert [thread for thread, _ in ledger.out] == [first]
    assert ledger.back == ledger.out
    assert _settled(store) == start
    with store.read() as reader:
        assert _realms(reader) == ["won"]


@PG
def test_a_failed_admission_releases_only_its_own_borrow(
    make_store: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first entry of a shared block is held at checkout while another
    block is live and a second entry of the shared one is refused; the first
    then fails admission. It checks in only what it borrowed, the other
    block's handle and transaction are untouched, and the pool is as it
    was."""
    store = make_store(max_connections=3)
    with store.read(), store.read():
        pass
    start = _settled(store)
    real = postgres_store._libpq
    failing: list[threading.Thread] = []

    def rewriting(
        pgconn: Any, text: bytes, values: Any, oids: Any, wait: float
    ) -> list[Any]:
        if threading.current_thread() in failing:
            text = text.replace(b"synchronous_commit = on", b"synchronous_commit = off")
        return real(pgconn, text, values, oids, wait)

    monkeypatch.setattr(postgres_store, "_send", rewriting)
    with store.write() as other:
        other.execute(INSERT_REALM, ("other", AT))
        ledger = _Ledger(store, monkeypatch)
        # A read: the other block holds the gate.
        block = store.read()
        outcome: list[BaseException] = []

        def enter() -> None:
            try:
                block.__enter__()
            except BaseException as error:
                outcome.append(error)

        first = threading.Thread(target=enter)
        failing.append(first)
        first.start()
        try:
            assert ledger.held.wait(10)
            refused = _on_another_thread(block.__enter__)
            assert str(refused) == "a block is entered once"
        finally:
            ledger.release.set()
            first.join(10)
        assert not first.is_alive()
        assert [type(error) for error in outcome] == [StoreError]
        assert "settings differ" in str(outcome[0])
        assert [thread for thread, _ in ledger.out] == [first]
        assert ledger.back == ledger.out
        assert _status(other) == psycopg.pq.TransactionStatus.INTRANS
        assert _realms(other) == ["other"]
        other.commit()
        block.__exit__(None, None, None)
    assert _settled(store) == start


@PG
def test_a_later_thread_given_the_owners_number_is_refused(
    make_store: Make, sent: list[Sent]
) -> None:
    """The owner enters a block and ends while the block lives on; threads
    are started until one is given the owner's number by the interpreter.
    That thread is refused the handle and the exit, and sends nothing."""
    store = make_store(max_connections=2)
    block = store.read()
    held: list[Any] = []
    number: list[int] = []

    def own() -> None:
        held.append(block.__enter__())
        number.append(threading.get_ident())

    owner = threading.Thread(target=own)
    owner.start()
    owner.join(10)
    assert not owner.is_alive()
    (connection,) = held
    outcome: list[str | None] = []
    before = len(sent)

    def successor() -> None:
        if threading.get_ident() != number[0]:
            return
        calls: list[Callable[[], object]] = [
            lambda: connection.execute(SELECT_REALMS),
            lambda: block.__exit__(None, None, None),
        ]
        for call in calls:
            try:
                call()
                outcome.append(None)
            except StoreError as error:
                outcome.append(str(error))

    try:
        for _ in range(200):
            thread = threading.Thread(target=successor)
            thread.start()
            thread.join(10)
            if outcome:
                break
        assert outcome == ["store_connection_wrong_thread"] * 2
        assert len(sent) == before
    finally:
        cast(Any, block)._raw.close()


def _low_level(target: Callable[[], None]) -> None:
    """Runs ``target`` on a thread started by ``_thread``, not ``threading``,
    and waits until that thread has gone."""
    baseline = _thread._count()
    done = threading.Event()

    def run() -> None:
        try:
            target()
        finally:
            done.set()

    _thread.start_new_thread(run, ())
    assert done.wait(10)
    deadline = time.monotonic() + 10
    while _thread._count() > baseline:
        assert time.monotonic() < deadline
        time.sleep(0.001)


@PG
def test_a_later_low_level_thread_given_the_owners_thread_object_is_refused(
    make_store: Make, sent: list[Sent]
) -> None:
    """The owner, started by ``_thread``, enters a block and ends while the
    block lives on; successors are started the same way until one is given
    the owner's ``threading.current_thread()`` object, a recycled dummy
    thread. Every successor is refused the handle and the exit and sends
    nothing. The shared object was observed on Python 3.12.3, 3.12.13 and
    3.12.14, at the first successor; on 3.13.14 and 3.14 it was not, in 200
    successors, and the test then proves only the refusals."""
    store = make_store(max_connections=2)
    block = store.read()
    held: list[Any] = []
    owner: list[threading.Thread] = []

    def own() -> None:
        held.append(block.__enter__())
        owner.append(threading.current_thread())

    _low_level(own)
    (connection,) = held
    outcome: list[str | None] = []
    shared: list[bool] = []
    before = len(sent)

    def successor() -> None:
        shared.append(threading.current_thread() is owner[0])
        calls: list[Callable[[], object]] = [
            lambda: connection.execute(SELECT_REALMS),
            lambda: block.__exit__(None, None, None),
        ]
        for call in calls:
            try:
                call()
                outcome.append(None)
            except StoreError as error:
                outcome.append(str(error))

    try:
        for _ in range(200):
            _low_level(successor)
            if shared[-1]:
                break
        assert outcome == ["store_connection_wrong_thread"] * 2 * len(shared)
        assert len(sent) == before
    finally:
        cast(Any, block)._raw.close()


# --- Review round 1: admission refuses a session with the guards off ----------


def _role_default(database: PostgresDatabase, setting: str) -> None:
    with _admin(database) as admin:
        admin.execute(
            f'ALTER ROLE cairn_app IN DATABASE "{database.dbname}" SET {setting}'
        )


def _reset_role_defaults(database: PostgresDatabase) -> None:
    with _admin(database) as admin:
        admin.execute(f'ALTER ROLE cairn_app IN DATABASE "{database.dbname}" RESET ALL')


def _end_backends(database: PostgresDatabase, pids: set[int]) -> int:
    """Terminates exactly the cairn_app backends ``pids`` and counts them."""
    with _admin(database) as admin:
        row = admin.execute(
            "SELECT count(*) FILTER (WHERE pg_terminate_backend(pid, 5000)) "
            "FROM pg_stat_activity "
            "WHERE usename = 'cairn_app' AND datname = current_database() "
            "AND pid = ANY(%s)",
            (sorted(pids),),
        ).fetchone()
    assert row is not None
    return int(row[0])


def _end_app_sessions(database: PostgresDatabase) -> int:
    with _admin(database) as admin:
        row = admin.execute(
            "SELECT count(*) FILTER (WHERE pg_terminate_backend(pid, 5000)) "
            "FROM pg_stat_activity "
            "WHERE usename = 'cairn_app' AND datname = current_database() "
            # Not the ownership lease's session, which holds an advisory lock.
            "AND pid NOT IN (SELECT pid FROM pg_locks WHERE locktype = 'advisory')"
        ).fetchone()
    assert row is not None
    return int(row[0])


@PG
def test_a_replica_session_is_refused_before_any_statement(
    instance: PostgresDatabase, make_store: Make, sent: list[Sent]
) -> None:
    """``session_replication_role = replica`` as a role default skips
    triggers and foreign keys: read() and write() refuse it at admission,
    and the store does not open under it."""
    store = make_store()
    try:
        _role_default(instance, "session_replication_role = replica")
        # Each ended pooled connection fails its next caller once.
        for _ in range(_end_app_sessions(instance)):
            with (
                pytest.raises(StoreError, match="57P01|store_connection_lost"),
                store.read(),
            ):
                pass
        for opening in (store.read, store.write):
            sent.clear()
            with (
                pytest.raises(StoreError, match="session_replication_role"),
                opening(),
            ):
                pytest.fail("admitted")
            assert all(entry.oids is None for entry in sent)
        with pytest.raises(StoreError, match="session_replication_role"):
            make_store()
    finally:
        _reset_role_defaults(instance)


@PG
def test_begin_refuses_a_replica_session(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session's replication role is fixed when it starts, so a pooled
    connection that passed write() cannot turn replica before begin();
    the seam answers the read-back as such a session would."""
    real = postgres_store._libpq

    def replica(
        pgconn: Any, text: bytes, values: Any, oids: Any, wait: float
    ) -> list[Any]:
        text = text.replace(
            b"pg_catalog.current_setting('session_replication_role')",
            b"'replica'::pg_catalog.text",
        )
        return real(pgconn, text, values, oids, wait)

    with store.write() as connection:
        connection.commit()
        monkeypatch.setattr(postgres_store, "_send", replica)
        with pytest.raises(StoreError, match="session_replication_role"):
            connection.begin()
        with pytest.raises(StoreError):
            connection.execute(SELECT_REALMS)


@PG
@pytest.mark.parametrize(
    ("fault", "refusal"),
    [
        ("settings", "settings differ"),
        ("cut short", "the admission batch was cut short"),
    ],
)
def test_a_refused_begin_frees_the_gate_at_once(
    make_store: Make, monkeypatch: pytest.MonkeyPatch, fault: str, refusal: str
) -> None:
    """The refused transaction has locked the gate row by then. A caller that
    catches the refusal may stay in its block, so the gate must not wait for
    the block's end; and the connection can begin again."""
    store, other = make_store(), make_store(lock_timeout_ms=200)
    real = postgres_store._libpq

    def refused(
        pgconn: Any, text: bytes, values: Any, oids: Any, wait: float
    ) -> list[Any]:
        if not text.startswith(b"BEGIN"):
            return real(pgconn, text, values, oids, wait)
        if fault == "settings":
            text = text.replace(b"synchronous_commit = on", b"synchronous_commit = off")
            return real(pgconn, text, values, oids, wait)
        return real(pgconn, text, values, oids, wait)[:-1]

    with store.write() as connection:
        connection.commit()
        with monkeypatch.context() as patched:
            patched.setattr(postgres_store, "_send", refused)
            with pytest.raises(StoreError, match=refusal):
                connection.begin()
        with other.write() as elsewhere:
            elsewhere.execute(INSERT_REALM, ("elsewhere", AT))
            elsewhere.commit()
        with pytest.raises(StoreError, match=refusal):
            connection.execute(SELECT_REALMS)
        connection.rollback()
        connection.begin()
        assert _realms(connection) == ["elsewhere"]


@PG
def test_role_defaults_do_not_make_a_write_read_only_or_strings_nonstandard(
    instance: PostgresDatabase, make_store: Make, sent: list[Sent]
) -> None:
    try:
        _role_default(instance, "default_transaction_read_only = on")
        _role_default(instance, "standard_conforming_strings = off")
        with pg_connect(instance.app.conninfo()) as raw:
            assert raw.execute("SHOW default_transaction_read_only").fetchone() == (
                "on",
            )
            assert raw.execute("SHOW standard_conforming_strings").fetchone() == (
                "off",
            )
        store = make_store()
        for opening, expected in (
            (store.read, EXPECTED_READ_BACK),
            (store.write, EXPECTED_BACK),
        ):
            sent.clear()
            with opening():
                pass
            assert _read_back(sent) == expected
        with store.write() as connection:
            connection.execute(INSERT_REALM, ("alpha", AT))
            connection.commit()
            connection.begin()
            connection.execute(INSERT_REALM, ("beta", AT))
            connection.commit()
        with store.read() as connection:
            assert _realms(connection) == ["alpha", "beta"]
    finally:
        _reset_role_defaults(instance)


# --- Review round 1: no value in an exception ---------------------------------


def _reachable(error: BaseException) -> list[object]:
    """Everything reachable from an exception object: its arguments, its
    attributes, its notes and its chain, through containers and objects."""
    seen: set[int] = set()
    found: list[object] = []
    stack: list[object] = [error]
    while stack:
        item = stack.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        found.append(item)
        if isinstance(item, BaseException):
            stack += [*item.args, *vars(item).values()]
            stack += [*getattr(item, "__notes__", ()), item.__cause__]
            stack.append(item.__context__)
        elif isinstance(item, dict):
            stack += [*item.keys(), *item.values()]
        elif isinstance(item, (list, tuple, set, frozenset)):
            stack += list(item)
        elif hasattr(item, "__dict__") and not isinstance(item, type):
            stack += list(vars(item).values())
    return found


def _holds(item: object, marker: str) -> bool:
    if isinstance(item, (bytes, bytearray, memoryview)):
        return marker.encode() in bytes(item)
    return marker in (item if isinstance(item, str) else repr(item))


@PG
def test_no_value_reaches_an_exception_or_its_chain(
    world: PostgresDatabase, world_store: Make, postgres_leases: pg_catalogue.Leases
) -> None:
    """A duplicate key, a CHECK, a NOT NULL, a trigger refusal, an
    invalid-UTF-8 fetch and a failed open: the exception has no cause and
    no context, nothing reachable from it holds the marker, nor does its
    formatted chain; the SQLSTATE is ``sqlstate``, the constraint
    ``name``."""
    store = world_store()
    marker = secrets.token_hex(8)
    with store.write() as connection:
        connection.execute(INSERT_REALM, (f"dup-{marker}", AT))
        connection.commit()
    row = _abandonment(checks.TURN, checks._uuid(0xB003), f"why-{marker}")
    cases: list[tuple[str, Sequence[object], str, str | None]] = [
        (INSERT_REALM, (f"dup-{marker}", AT), "23505", "realms_pkey"),
        (INSERT_REALM, (f"chk-{marker}", f"time-{marker}"), "23514", None),
        (INSERT_REALM, (f"nn-{marker}", None), "23502", "realms.created_at"),
        (
            INSERT_ABANDONMENT,
            _values(world, "memory_session_abandonments", row),
            "23Q01",
            None,
        ),
    ]
    raised: list[BaseException] = []
    for sql, values, state, name in cases:
        with store.write() as connection:
            with pytest.raises(StoreConstraintViolation) as caught:
                connection.execute(sql, values)
        assert getattr(caught.value, "sqlstate", None) == state
        assert caught.value.name
        if name is not None:
            assert caught.value.name == name
        raised.append(caught.value)
    (mutation,) = _operations(world, "session-abandon")
    with _admin(world) as admin:
        admin.execute(
            "INSERT INTO cairn.memory_session_abandonments VALUES (%s, %s, %s, %s)",
            (
                checks.SESSION,
                checks.REFS["ABANDON_TURN"],
                marker.encode() + b"\xff",
                mutation,
            ),
        )
    with store.read() as connection:
        result = connection.execute(READS["plain"])
        with pytest.raises(StoreError) as fetched:
            result.fetchall()
    raised.append(fetched.value)
    login = world.app.login()
    with pytest.raises(StoreError, match="store_open_failed") as opened:
        PostgresStore(
            PgLogin(
                host=login.host,
                port=login.port,
                dbname=login.dbname,
                user=login.user,
                password=Secret(f"pw-{marker}"),
                parameters=login.parameters,
            ),
            lease=postgres_leases.lease(login),
            registry=_registry(world),
        )
    raised.append(opened.value)
    assert [(e.__cause__, e.__context__) for e in raised] == [(None, None)] * 6
    held = [[x for x in _reachable(e) if _holds(x, marker)] for e in raised]
    assert held == [[]] * len(raised)
    leaks = ["".join(traceback.format_exception(e)).count(marker) for e in raised]
    assert leaks == [0] * len(raised)


# --- Review round 1: one reading of the text ------------------------------------


@PG
def test_the_wire_and_the_log_carry_the_registered_rendering(
    make_store: Make, sent: list[Sent], tmp_path: Path
) -> None:
    """What is sent, and logged, is the registered shape rendered for the
    call's list length, whatever the caller wrote that the scanner folds;
    a text the scanner refuses is never sent."""
    store = make_store(statement_log=tmp_path)
    canonical = FACT_IN_LIST.format("?, ?, ?")
    found = store._registry.lookup(canonical)
    assert found is not None
    statement, lengths = found
    assert lengths == (3,)
    facts = tuple(checks._uuid(0xE001 + i) for i in range(3))
    # Each is admitted: the canonical text, ASCII spacing the scanner
    # folds, and another list length.
    variants = (("?, ?, ?", 3), ("?,?,?", 3), ("?  ,?,  ?", 3), ("?, ?", 2))
    sent_texts = []
    with store.read() as connection:
        for inner, length in variants:
            before = len(sent)
            connection.execute(FACT_IN_LIST.format(inner), facts[:length])
            (wire,) = [entry for entry in sent[before:] if entry.oids is not None]
            assert wire.text == to_numbered(statement.shape.render([length]))[0]
            sent_texts.append(wire.text)
        before = len(sent)
        with pytest.raises(StatementRefused):
            connection.execute("SELECT 'unterminated FROM realms")
        assert len(sent) == before
    assert len(set(sent_texts)) == 2
    logged = [
        record["text"]
        for record in tool.read_statement_log(tmp_path)
        if record["shape"] == list(statement.shape.segments)
    ]
    assert logged == sent_texts


# --- Review round 1: attempt() lifetimes ------------------------------------------


@PG
def test_another_exception_inside_an_attempt_releases_its_savepoint(
    store: PostgresStore, sent: list[Sent]
) -> None:
    with store.write() as connection:
        for realm in ("alpha", "beta"):
            with pytest.raises(RuntimeError), connection.attempt():
                connection.execute(INSERT_REALM, (realm, AT))
                raise RuntimeError("not the store's")
        own = [entry.text for entry in sent if entry.oids is None]
        assert own.count("SAVEPOINT cairn_attempt") == 2
        assert own.count("RELEASE SAVEPOINT cairn_attempt") == 2
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["alpha", "beta"]


@PG
@pytest.mark.parametrize("control", ["commit", "rollback", "begin"])
def test_transaction_control_is_refused_inside_an_attempt(
    store: PostgresStore, sent: list[Sent], control: str
) -> None:
    with store.write() as connection:
        with connection.attempt():
            connection.execute(INSERT_REALM, ("inside", AT))
            before = len(sent)
            with pytest.raises(StoreError, match="inside an attempt"):
                getattr(connection, control)()
            assert len(sent) == before
        assert _status(connection) == psycopg.pq.TransactionStatus.INTRANS
    with store.read() as connection:
        assert _realms(connection) == []


@PG
def test_a_guarded_attempt_checks_its_authority_when_entered(
    store: PostgresStore, sent: list[Sent]
) -> None:
    with store.write() as connection:
        guard = _GuardedTransaction(connection)
        attempt = guard.attempt()
        guard.expire()
        before = len(sent)
        with pytest.raises(CatalogueTransactionError, match="transaction_expired"):
            attempt.__enter__()
        assert len(sent) == before


# --- Review round 1: fetching row by row --------------------------------------------


@PG
def test_a_valid_row_before_a_corrupt_one_is_returned(
    world: PostgresDatabase, world_store: Make
) -> None:
    """Ordered so the corrupt row is last: the valid rows come first, in
    order, row by row, and the failure is at the corrupt one, by
    ``fetchone()`` and by ``fetchall()`` for the remaining rows."""
    store = world_store()
    with store.read() as connection:
        valid = connection.execute(ORDERED_REASONS).fetchall()
    assert valid
    # The greatest canonical version 4 UUID: the corrupt row sorts last.
    mutation = "ffffffff-ffff-4fff-bfff-ffffffffffff"
    name, key = "session-abandon", checks._uuid(0xE0FF)
    with pg_connect(world.conninfo()) as admin:
        checks.PostgresSide(admin).write(
            [
                ("idempotency_records", checks._idempotency_row(name, key, mutation)),
                (
                    "memory_session_operations",
                    checks._operation_row(name, key, mutation),
                ),
            ]
        )
        admin.commit()
    with _admin(world) as admin:
        held = admin.execute(
            "SELECT mutation_id FROM cairn.memory_session_abandonments"
        ).fetchall()
        assert held and all(other < mutation for (other,) in held)
        admin.execute(
            "INSERT INTO cairn.memory_session_abandonments VALUES (%s, %s, %s, %s)",
            (checks.SESSION, checks.REFS["ABANDON_TURN"], b"\xff\xfe", mutation),
        )
    with store.read() as connection:
        result = connection.execute(ORDERED_REASONS)
        assert [result.fetchone() for _ in valid] == valid
        with pytest.raises(StoreError, match="store_value_unreadable"):
            result.fetchone()
        remaining = connection.execute(ORDERED_REASONS)
        assert [remaining.fetchone() for _ in valid] == valid
        with pytest.raises(StoreError, match="store_value_unreadable"):
            remaining.fetchall()
        with pytest.raises(StoreError, match="store_value_unreadable"):
            connection.execute(ORDERED_REASONS).fetchall()


# --- Review round 1: the statement log ------------------------------------------------


def _logged_methods(directory: Path) -> list[str]:
    return [
        record["method"]
        for record in tool.read_statement_log(directory)
        if record["shape"] == [INSERT_REALM]
    ]


@PG
def test_the_log_records_each_successful_wire_execution(
    make_store: Make, tmp_path: Path
) -> None:
    store = make_store(statement_log=tmp_path)
    _add_realm(store, "dup")
    with store.write() as connection:
        assert connection.executemany(INSERT_REALM, []).rowcount == 0
        assert _logged_methods(tmp_path) == ["execute"]
        with pytest.raises(StoreConstraintViolation):
            connection.executemany(INSERT_REALM, [("a", AT), ("dup", AT), ("b", AT)])
    assert _logged_methods(tmp_path) == ["execute", "executemany"]


@PG
def test_the_log_is_opened_once_without_following_a_link(
    make_store: Make, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    target.write_text("kept\n")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / f"pg-statements-{os.getpid()}.jsonl").symlink_to(target)
    with pytest.raises(StoreError, match="statement log"):
        make_store(statement_log=linked)
    assert target.read_text() == "kept\n"
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    with pytest.raises(StoreError, match="statement log"):
        make_store(statement_log=blocker)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    store = make_store(statement_log=fresh)
    (path,) = fresh.iterdir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    _add_realm(store, "alpha")
    assert _logged_methods(fresh) == ["execute"]


@PG
def test_a_failed_log_write_fails_the_statement_and_the_commit(
    instance: PostgresDatabase, make_store: Make, tmp_path: Path
) -> None:
    store = make_store(statement_log=tmp_path)
    assert store._log is not None
    descriptor = store._log._descriptor
    assert descriptor is not None
    read_only = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(read_only, descriptor)
    finally:
        os.close(read_only)
    with store.write() as connection:
        with pytest.raises(StoreError, match="store_log_failed"):
            connection.execute(INSERT_REALM, ("alpha", AT))
        with pytest.raises(StoreError, match="earlier statement failed"):
            connection.commit()
    with _admin(instance) as admin:
        assert admin.execute("SELECT realm_id FROM cairn.realms").fetchall() == []


def _open_under(directory: Path) -> list[str]:
    """This process's descriptors open on a file under ``directory``."""
    found = []
    for name in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{name}")
        except OSError:
            continue
        if target.startswith(str(directory)):
            found.append(target)
    return found


@PG
def test_a_failed_construction_leaves_no_log_descriptor_open(
    make_store: Make, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="max_size"):
        make_store(statement_log=tmp_path, max_connections=0)
    assert (tmp_path / f"pg-statements-{os.getpid()}.jsonl").exists()
    assert _open_under(tmp_path) == []


@PG
def test_an_append_racing_a_close_writes_nothing_after_it(
    make_store: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that has the log object and is about to write when the
    store closes: its append raises and writes nothing, not even to a file
    that has taken the closed descriptor's number."""
    store = make_store(statement_log=tmp_path)
    log = store._log
    assert log is not None
    path = tmp_path / f"pg-statements-{os.getpid()}.jsonl"
    framing, closed = threading.Event(), threading.Event()
    frames = postgres_store._frames

    def held(frame: Any) -> list[list[object]]:
        framing.set()
        closed.wait(10)
        return frames(frame)

    monkeypatch.setattr(postgres_store, "_frames", held)
    outcome: list[BaseException] = []

    def append() -> None:
        try:
            log.append("execute", (INSERT_REALM,), b"late", None)
        except BaseException as error:
            outcome.append(error)

    thread = threading.Thread(target=append)
    thread.start()
    assert framing.wait(10)
    store.close()
    reused = tmp_path / "reused"
    descriptor = os.open(reused, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        closed.set()
        thread.join(10)
    finally:
        os.close(descriptor)
    assert not thread.is_alive()
    assert [str(error) for error in outcome] == ["store_log_failed"]
    assert reused.read_bytes() == b""
    assert path.read_bytes() == b""


# --- Review round 1: the transport ----------------------------------------------------


class _Proxy:
    """A TCP relay to the server that can stop forwarding either way: held,
    it reads and keeps what arrives, as a black hole does."""

    def __init__(self, host: str, port: int) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._target = (host, port)
        self.hold_up = threading.Event()
        self.hold_down = threading.Event()
        self._closed = threading.Event()
        self._sockets: list[socket.socket] = [self._listener]
        self._threads: list[threading.Thread] = []
        self._start(self._accept)

    def _start(self, target: Callable[..., None], *args: Any) -> None:
        thread = threading.Thread(target=target, args=args, daemon=True)
        self._threads.append(thread)
        thread.start()

    def _accept(self) -> None:
        while not self._closed.is_set():
            try:
                client, _ = self._listener.accept()
                upstream = socket.create_connection(self._target)
            except OSError:
                return
            self._sockets += [client, upstream]
            self._start(self._pump, client, upstream, self.hold_up)
            self._start(self._pump, upstream, client, self.hold_down)

    def _pump(
        self, source: socket.socket, sink: socket.socket, hold: threading.Event
    ) -> None:
        try:
            while data := source.recv(65536):
                while hold.is_set() and not self._closed.is_set():
                    time.sleep(0.02)
                if self._closed.is_set():
                    return
                sink.sendall(data)
        except OSError:
            return

    def close(self) -> None:
        self._closed.set()
        for held in self._sockets:
            try:
                held.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            held.close()
        for thread in self._threads:
            thread.join(5)
        assert not any(thread.is_alive() for thread in self._threads)


def _through(login: PgLogin, proxy: _Proxy) -> PgLogin:
    return PgLogin(
        host="127.0.0.1",
        port=proxy.port,
        dbname=login.dbname,
        user=login.user,
        password=login.password,
        parameters=tuple(p for p in login.parameters if p[0] != "hostaddr"),
    )


# The store's wait bound under 1 s timeouts is 2 s; this allows for a
# loaded machine.
_RELEASED_WITHIN_S = 3.5


@PG
def test_a_black_holed_server_releases_the_caller(
    instance: PostgresDatabase, lease: PostgresLease
) -> None:
    login = instance.app.login()
    proxy = _Proxy(login.host, login.port)
    store: PostgresStore | None = None
    try:
        store = PostgresStore(
            _through(login, proxy),
            lease=lease,
            registry=_registry(instance),
            statement_timeout_ms=1000,
            lock_timeout_ms=1000,
            pool_timeout=1.0,
        )
        with store.write() as connection:
            connection.execute(INSERT_REALM, ("alpha", AT))
            proxy.hold_up.set()
            proxy.hold_down.set()
            started = time.monotonic()
            with pytest.raises(StoreError, match="store_connection_lost"):
                connection.execute(SELECT_REALMS)
            assert time.monotonic() - started < _RELEASED_WITHIN_S
        proxy.hold_up.clear()
        proxy.hold_down.clear()
        with store.write() as connection:
            connection.execute(INSERT_REALM, ("beta", AT))
            proxy.hold_up.set()
            proxy.hold_down.set()
            started = time.monotonic()
            with pytest.raises(StoreCommitUnknown):
                connection.commit()
            assert time.monotonic() - started < _RELEASED_WITHIN_S
        # No pooled connection is left; one cannot be made: the pool's
        # timeout bounds the checkout.
        started = time.monotonic()
        with pytest.raises(StoreError), store.read():
            pass
        assert time.monotonic() - started < _RELEASED_WITHIN_S
    finally:
        proxy.close()
        if store is not None:
            store.close()


@PG
def test_a_server_gone_away_is_unavailable_within_the_wait_bound_by_default(
    instance: PostgresDatabase, lease: PostgresLease
) -> None:
    """Found on the v2.0.1 release candidate, PostgreSQL stopped under a
    serving process: with no pooled connection left and none to be made,
    a caller waited out the pool's own 30 seconds. Built as a server
    builds it, with no pool timeout given, the store's checkout is
    bounded by its wait bound, and what it raises is the retryable
    ``StoreUnavailable``."""
    login = instance.app.login()
    proxy = _Proxy(login.host, login.port)
    store: PostgresStore | None = None
    try:
        store = PostgresStore(
            _through(login, proxy),
            lease=lease,
            registry=_registry(instance),
            # One connection, so that the first loss leaves none: under load a
            # larger pool may have opened a second.
            max_connections=1,
            statement_timeout_ms=1000,
            lock_timeout_ms=1000,
        )
        assert store._pool_timeout == store._wait
        with store.read():
            pass
        proxy.hold_up.set()
        proxy.hold_down.set()
        # The pooled connection is lost at admission; then there is none.
        for code in ("store_connection_lost", "store_no_connection"):
            started = time.monotonic()
            with pytest.raises(StoreUnavailable) as raised, store.read():
                pass
            assert raised.value.args == (code,)
            assert time.monotonic() - started < _RELEASED_WITHIN_S
    finally:
        proxy.close()
        if store is not None:
            store.close()


@PG
def test_reachable_answers_within_its_bound_and_recovers(
    instance: PostgresDatabase, lease: PostgresLease
) -> None:
    """The readiness probe: True on a pooled connection, which it reuses;
    False within about its bound while the server does not answer, never
    raising; True again once it does."""
    login = instance.app.login()
    proxy = _Proxy(login.host, login.port)
    store: PostgresStore | None = None
    try:
        store = PostgresStore(
            _through(login, proxy),
            lease=lease,
            registry=_registry(instance),
            # One connection, so that reuse shows as the same backend. A larger
            # pool opens a second when the first read arrives before its first
            # connection is ready, and then lends the two in turn.
            max_connections=1,
            statement_timeout_ms=1000,
            lock_timeout_ms=1000,
        )
        with store.read() as connection:
            pid = cast(Any, connection)._pgconn.backend_pid
        assert store.reachable(1.0)
        with store.read() as connection:
            assert cast(Any, connection)._pgconn.backend_pid == pid
        proxy.hold_up.set()
        proxy.hold_down.set()
        for _ in range(2):
            started = time.monotonic()
            assert not store.reachable(1.0)
            assert time.monotonic() - started < 1.5
        proxy.hold_up.clear()
        proxy.hold_down.clear()
        deadline = time.monotonic() + 30
        while not store.reachable(1.0):
            assert time.monotonic() < deadline
        store.close()
        assert not store.reachable(1.0)
    finally:
        proxy.close()
        if store is not None:
            store.close()


@PG
def test_a_reply_lost_after_the_commit_is_commit_unknown_and_committed(
    instance: PostgresDatabase,
    lease: PostgresLease,
) -> None:
    login = instance.app.login()
    proxy = _Proxy(login.host, login.port)
    store: PostgresStore | None = None
    try:
        store = PostgresStore(
            _through(login, proxy),
            lease=lease,
            registry=_registry(instance),
            statement_timeout_ms=1000,
            lock_timeout_ms=1000,
        )
        with store.write() as connection:
            connection.execute(INSERT_REALM, ("kept", AT))
            proxy.hold_down.set()
            started = time.monotonic()
            with pytest.raises(StoreCommitUnknown):
                connection.commit()
            assert time.monotonic() - started < _RELEASED_WITHIN_S
    finally:
        proxy.close()
        if store is not None:
            store.close()
    with _admin(instance) as admin:
        assert admin.execute("SELECT realm_id FROM cairn.realms").fetchall() == [
            ("kept",)
        ]


@PG
def test_each_ended_pooled_connection_fails_one_caller_then_callers_succeed(
    instance: PostgresDatabase, make_store: Make
) -> None:
    """No probe on checkout: with N pooled connections ended, at most N
    callers fail, each with a closed ``StoreError`` at admission, and each
    failed connection is discarded, so the caller after them succeeds, as
    do the next ones; none waits past the store's bound."""
    store = make_store(max_connections=4)
    _add_realm(store, "alpha")
    blocks = [store.read() for _ in range(4)]
    for block in blocks:
        block.__enter__()
    # The pooled connections only: the store's lookup connection, closed
    # before the pool opened, may still be listed on the server.
    pids = {cast(Any, block)._raw.pgconn.backend_pid for block in blocks}
    assert len(pids) == 4
    for block in blocks:
        block.__exit__(None, None, None)
    ended = _end_backends(instance, pids)
    assert ended == 4
    failures: list[str] = []
    succeeded = False
    for _ in range(ended + 1):
        started = time.monotonic()
        try:
            with store.read() as connection:
                assert _realms(connection) == ["alpha"]
            succeeded = True
        except StoreError as error:
            # Retryable: the next caller does get a connection.
            assert isinstance(error, StoreUnavailable)
            failures.append(str(error))
        assert time.monotonic() - started < store._wait
        if succeeded:
            break
    assert succeeded
    # At least one: nothing probes a connection before it is handed out.
    assert 1 <= len(failures) <= ended
    assert set(failures) <= {"57P01 store_statement_failed", "store_connection_lost"}
    for _ in range(6):
        with store.read() as connection:
            assert _realms(connection) == ["alpha"]


@PG
def test_a_write_whose_backend_ends_before_commit_is_unavailable(
    instance: PostgresDatabase, make_store: Make
) -> None:
    """A backend ended inside a write transaction, before its COMMIT, as
    a stopping server ends it: the next statement is ``StoreUnavailable``,
    retryable, and nothing was committed. A backend ended while pooled
    fails the next write at admission the same way."""
    store = make_store(max_connections=1)
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("lost", AT))
        pid = cast(Any, connection)._raw.pgconn.backend_pid
        assert _end_backends(instance, {pid}) == 1
        with pytest.raises(StoreUnavailable):
            connection.execute(INSERT_REALM, ("also-lost", AT))
    with store.read() as connection:
        pid = cast(Any, connection)._raw.pgconn.backend_pid
    assert _end_backends(instance, {pid}) == 1
    with pytest.raises(StoreUnavailable), store.write() as connection:
        pytest.fail("admitted")
    _add_realm(store, "kept")
    with _admin(instance) as admin:
        assert admin.execute("SELECT realm_id FROM cairn.realms").fetchall() == [
            ("kept",)
        ]


@PG
@pytest.mark.parametrize("prefix", [b"INSERT INTO realms", b"COMMIT"])
def test_a_client_gone_behind_a_partition_frees_the_gate_within_the_bound(
    instance: PostgresDatabase,
    lease: PostgresLease,
    make_store: Make,
    monkeypatch: pytest.MonkeyPatch,
    prefix: bytes,
) -> None:
    """The client gives up at a statement or at COMMIT behind a partition;
    its backend, idle in its transaction, holds the gate until the idle
    timeout, the store's wait bound, ends it, the bound running from the
    moment the backend becomes idle in the transaction, not from the
    transaction's start: a direct writer is admitted within that bound plus
    a margin of the client giving up."""
    login = instance.app.login()
    proxy = _Proxy(login.host, login.port)
    direct = make_store(lock_timeout_ms=200, statement_timeout_ms=1000)
    real = postgres_store._libpq

    def partitioning(
        pgconn: Any, text: bytes, values: Any, oids: Any, wait: float
    ) -> list[Any]:
        if text.startswith(prefix):
            proxy.hold_up.set()
            proxy.hold_down.set()
        return real(pgconn, text, values, oids, wait)

    store: PostgresStore | None = None
    try:
        store = PostgresStore(
            _through(login, proxy),
            lease=lease,
            registry=_registry(instance),
            statement_timeout_ms=1000,
            lock_timeout_ms=1000,
        )
        assert store._wait == 2.0
        monkeypatch.setattr(postgres_store, "_send", partitioning)
        with (
            pytest.raises((StoreError, StoreCommitUnknown)),
            store.write() as connection,
        ):
            connection.execute(INSERT_REALM, ("lost", AT))
            connection.commit()
        gave_up = time.monotonic()
        monkeypatch.setattr(postgres_store, "_send", real)
        while True:
            try:
                with direct.write() as connection:
                    connection.execute(INSERT_REALM, ("direct", AT))
                    connection.commit()
                break
            except StoreContention:
                assert time.monotonic() - gave_up < 10
        assert time.monotonic() - gave_up < store._wait + 1.5
    finally:
        if store is not None:
            store.close()
        proxy.close()
    with _admin(instance) as admin:
        assert admin.execute("SELECT realm_id FROM cairn.realms").fetchall() == [
            ("direct",)
        ]


@PG
@pytest.mark.parametrize(
    ("statement_ms", "shown"), [(1234, "2234ms"), (59_000, "1min"), (3_599_000, "1h")]
)
def test_the_idle_timeout_is_the_wait_bound_as_the_server_shows_it(
    make_store: Make, sent: list[Sent], statement_ms: int, shown: str
) -> None:
    """A write transaction's idle bound is the wait bound."""
    store = make_store(statement_timeout_ms=statement_ms, lock_timeout_ms=1)
    with store.write():
        pass
    assert _read_back(sent)[-1] == shown


@PG
@pytest.mark.parametrize(
    ("read_idle_ms", "shown"), [(None, "10min"), (61_000, "61s"), (1234, "1234ms")]
)
def test_the_read_idle_timeout_is_its_own_bound_as_the_server_shows_it(
    make_store: Make, sent: list[Sent], read_idle_ms: int | None, shown: str
) -> None:
    """A read transaction's idle bound is the read idle bound, whatever the
    wait bound, which still bounds the write transaction's."""
    options = {} if read_idle_ms is None else {"read_idle_timeout_ms": read_idle_ms}
    store = make_store(statement_timeout_ms=1000, lock_timeout_ms=1, **options)
    with store.read():
        pass
    assert _read_back(sent)[-1] == shown
    with store.write():
        pass
    assert _read_back(sent)[-1] == "2s"


@PG
@pytest.mark.parametrize(("write_idle_ms", "shown"), [(2000, "2s"), (600_000, "10min")])
def test_the_write_idle_allowance_replaces_the_wait_bound_for_writes_only(
    make_store: Make, sent: list[Sent], write_idle_ms: int, shown: str
) -> None:
    """An offline command's allowance is the write transaction's idle bound;
    the read's stays its own, and the client's wait stays the wait bound."""
    store = make_store(
        statement_timeout_ms=1000,
        lock_timeout_ms=1,
        write_idle_timeout_ms=write_idle_ms,
    )
    with store.write():
        pass
    assert _read_back(sent)[-1] == shown
    with store.read():
        pass
    assert _read_back(sent)[-1] == "10min"
    assert store._wait == 2.0


@PG
@pytest.mark.parametrize("write_idle_ms", [0, 1999, 2**31, 2000.0, True])
def test_a_write_idle_allowance_below_the_wait_bound_or_malformed_is_refused(
    make_store: Make, write_idle_ms: Any
) -> None:
    """The wait bound here is 2 s; an allowance may only lengthen it."""
    with pytest.raises(ValueError):
        make_store(
            statement_timeout_ms=1000,
            lock_timeout_ms=1,
            write_idle_timeout_ms=write_idle_ms,
        )


_IDLE_ENDED = {"25P03 store_statement_failed", "store_connection_lost"}


@PG
def test_a_write_idle_past_the_wait_bound_but_within_its_allowance_still_works(
    make_store: Make,
) -> None:
    """A store with a write idle allowance, 5 s here: a write transaction
    left idle for longer than the wait bound, 1.5 s, commits."""
    store = make_store(
        statement_timeout_ms=500, lock_timeout_ms=500, write_idle_timeout_ms=5000
    )
    with store.write() as connection:
        connection.execute(INSERT_REALM, ("alpha", AT))
        time.sleep(2.5)
        connection.execute(INSERT_REALM, ("beta", AT))
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["alpha", "beta"]


@PG
def test_a_read_idle_past_the_write_bound_but_within_its_own_still_works(
    make_store: Make,
) -> None:
    """A read transaction holds no gate: left idle for longer than the
    write bound, 1.5 s here, but within its own, 5 s, it still works."""
    store = make_store(
        statement_timeout_ms=500, lock_timeout_ms=500, read_idle_timeout_ms=5000
    )
    _add_realm(store, "alpha")
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]
        time.sleep(2.5)
        assert _realms(connection) == ["alpha"]


@PG
def test_a_write_idle_past_the_write_bound_is_ended_and_frees_the_gate(
    make_store: Make,
) -> None:
    """A write transaction left idle for longer than the write bound, 1.5 s
    here, is ended by the server, whatever the read bound, and the gate is
    free: the next writer is admitted within its 0.5 s lock timeout."""
    store = make_store(
        statement_timeout_ms=500, lock_timeout_ms=500, read_idle_timeout_ms=5000
    )
    with pytest.raises(StoreError) as ended, store.write() as connection:
        connection.execute(INSERT_REALM, ("lost", AT))
        time.sleep(2.5)
        connection.execute(INSERT_REALM, ("later", AT))
    assert str(ended.value) in _IDLE_ENDED
    _add_realm(store, "alpha")
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]


@PG
def test_a_read_idle_past_its_own_bound_is_ended_and_the_next_read_works(
    make_store: Make,
) -> None:
    """A read transaction left idle for longer than its own bound, shortened
    to 1 s here and well within the 6 s write bound, is ended by the server
    with a closed ``StoreError``; the next read works."""
    store = make_store(read_idle_timeout_ms=1000)
    _add_realm(store, "alpha")
    with pytest.raises(StoreError) as ended, store.read() as connection:
        assert _realms(connection) == ["alpha"]
        time.sleep(2)
        _realms(connection)
    assert str(ended.value) in _IDLE_ENDED
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]


@PG
def test_a_connect_to_a_black_hole_returns_within_the_bound(
    instance: PostgresDatabase, lease: PostgresLease, make_store: Make
) -> None:
    """The store's own connections carry a connect_timeout from its wait
    bound, its pool's among them; one to a server that never answers the
    startup fails within it."""
    store = make_store(statement_timeout_ms=1000, lock_timeout_ms=1000)
    assert cast(dict[str, Any], store._pool.kwargs)["connect_timeout"] == 2
    login = instance.app.login()
    proxy = _Proxy(login.host, login.port)
    proxy.hold_up.set()
    proxy.hold_down.set()
    try:
        started = time.monotonic()
        with pytest.raises(StoreError, match="store_open_failed"):
            PostgresStore(
                _through(login, proxy),
                lease=lease,
                registry=_registry(instance),
                statement_timeout_ms=1000,
                lock_timeout_ms=1000,
            )
        assert time.monotonic() - started < _RELEASED_WITHIN_S
    finally:
        proxy.close()


# --- Review round 1: the password is not in the store's frames ----------------------

_FAILING_OPEN = """
import os

from uuid import uuid4

from cairn.catalogue.pg_lease import Ownership, PostgresLease
from cairn.catalogue.pg_migration import PgLogin, Secret
from cairn.catalogue.postgres_store import PostgresStore


def test_open() -> None:
    login = PgLogin(
        host=os.environ["INNER_HOST"],
        port=5432,
        dbname="cairn",
        user="cairn_app",
        password=Secret(os.environ["INNER_PASSWORD"]),
    )
    # No server, so no lease can be taken: one made to look published, for
    # a store that then fails to open.
    lease = PostgresLease(login, run_id=uuid4())
    lease._ownership = Ownership(1, "1/1", "2" * 20, 1, str(uuid4()))
    PostgresStore(login, lease=lease)
"""


def test_a_failed_open_prints_no_password(tmp_path: Path) -> None:
    """A failing open, run in a subprocess with every frame's locals
    printed: only counts are asserted, so a failure prints no password."""
    password = secrets.token_hex(16)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_inner.py").write_text(_FAILING_OPEN)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-l",
            "-vvv",
            "--tb=long",
            "-c",
            str(tmp_path / "pytest.ini"),
            "--rootdir",
            str(tmp_path),
            str(tmp_path / "test_inner.py"),
        ],
        capture_output=True,
        text=True,
        # A socket directory with no server in it: the open fails at once.
        env={**os.environ, "INNER_PASSWORD": password, "INNER_HOST": str(tmp_path)},
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    found = (result.returncode, "store_open_failed" in output, output.count(password))
    assert found == (1, True, 0)


# --- Static --------------------------------------------------------------------------

_SQL_START = (
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "SET",
    "RESET",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "WITH",
    "SAVEPOINT",
    "RELEASE",
)


def test_the_stores_own_statements_are_the_listed_ones() -> None:
    """Every SQL text in the module is one of OWN_STATEMENTS, every one of
    them is used, and only _exchange calls into libpq."""
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    texts = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and node.value.split(" ", 1)[0] in _SQL_START
    }
    # Three are the lease module's, which holds the fence's text, and one
    # the runner's EXTENSION_STATE, filled for the store's own role.
    shared = set(STORE_STATEMENTS) | {postgres_store._EXTENSION_STATE}
    assert len(shared) == 4 and shared < set(OWN_STATEMENTS)
    assert texts == set(OWN_STATEMENTS) - shared
    assert len(OWN_STATEMENTS) == len(set(OWN_STATEMENTS))
    callers = {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        for call in ast.walk(function)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "_send"
    }
    assert callers == {"_exchange"}
    names = {
        target.id
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and isinstance(node.value, ast.Constant)
        and node.value.value in OWN_STATEMENTS
        for target in [node.target]
    }
    assert len(names) == len(OWN_STATEMENTS) - len(shared)
    # The shared ones are sent through the lease module's functions and
    # the read gate's own name.
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert {
        "fence_statements",
        "resample_statements",
        "_READ_GATE",
        "_EXTENSION_STATE",
    } <= used
    # Each is used, beyond its place in OWN_STATEMENTS.
    for name in names:
        loads = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)
        ]
        assert len(loads) >= 2, name


@PG
def test_the_packaged_registry_is_the_default(
    instance: PostgresDatabase, lease: PostgresLease
) -> None:
    store = PostgresStore(instance.app.login(), lease=lease)
    try:
        assert store._registry is packaged_registry()
    finally:
        store.close()


# --- Costs (Task C6 Step 1) -------------------------------------------------------------


@PG
@pytest.mark.skipif(
    not os.environ.get("CAIRN_STORE_COSTS"), reason="set CAIRN_STORE_COSTS=1 to measure"
)
def test_costs(instance: PostgresDatabase, store: PostgresStore) -> None:
    runs = 300
    _add_realm(store, "alpha")

    def median(action: Callable[[], object], count: int = runs) -> float:
        timings = []
        for _ in range(count):
            started = time.perf_counter_ns()
            action()
            timings.append(time.perf_counter_ns() - started)
        return statistics.median(timings) / 1000

    def one_read() -> None:
        with store.read() as connection:
            connection.execute(
                "SELECT 1 FROM realms WHERE realm_id = ?", ("alpha",)
            ).fetchall()

    def one_write() -> None:
        with store.write() as connection:
            connection.execute(
                "SELECT 1 FROM realms WHERE realm_id = ?", ("alpha",)
            ).fetchall()
            connection.commit()

    read, write = median(one_read), median(one_write)
    with store.write() as connection:
        stored = median(
            lambda: connection.execute(
                "SELECT 1 FROM realms WHERE realm_id = ?", ("alpha",)
            ).fetchall(),
            1000,
        )
        connection.rollback()
    registry = store._registry
    bind = median(
        lambda: registry.bind("SELECT 1 FROM realms WHERE realm_id = ?", ("alpha",)),
        10_000,
    )
    with pg_connect(instance.app.conninfo()) as raw:
        raw.execute("SET search_path = pg_catalog, cairn, cairn_index, pg_temp")
        plain = median(
            lambda: raw.execute(
                "SELECT 1 FROM realms WHERE realm_id = %s", ("alpha",)
            ).fetchall(),
            1000,
        )
        raw.rollback()
    print(
        f"\ncosts (median, µs): read() round trip {read:.1f}; write() round trip "
        f"{write:.1f}; statement through the store {stored:.1f}; bind alone "
        f"{bind:.2f}; the same statement raw through psycopg {plain:.1f}"
    )
