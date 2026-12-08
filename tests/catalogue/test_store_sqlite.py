"""The SQLite store behind the catalogue seam."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from cairn.catalogue import sqlite as catalogue_sqlite
from cairn.catalogue import sqlite_store
from cairn.catalogue.migration import migrate_catalogue
from cairn.catalogue.sqlite import CATALOGUE_FILENAME, canonical_timestamp
from cairn.catalogue.sqlite_store import SqliteStore
from cairn.catalogue.store import (
    StoreConnection,
    StoreConstraintViolation,
    StoreContention,
    StoreError,
    StoreImmutableViolation,
    Utf8Text,
)
from cairn.catalogue.transactions import CatalogueTransactionError, _GuardedTransaction
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig

_INSTANCE = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)


def _store(tmp_path: Path) -> SqliteStore:
    migrate_catalogue(
        CairnConfig(
            schema_version="cairn.config/v1",
            instance_id=_INSTANCE,
            mode="test",
            http=HttpConfig(host="127.0.0.1", port=8000),
            paths=PathConfig(data=tmp_path, credentials=tmp_path / "credentials"),
        ),
        lambda: NOW,
    )
    return SqliteStore(tmp_path)


def _add_realm(store: SqliteStore, realm: str) -> None:
    with store.write() as connection:
        connection.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            (realm, canonical_timestamp(NOW)),
        )
        connection.commit()


def _realms(connection: StoreConnection) -> list[str]:
    rows = connection.execute("SELECT realm_id FROM realms ORDER BY realm_id")
    return [row[0] for row in rows.fetchall()]


def test_read_sees_one_snapshot_whatever_commits_meanwhile(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _add_realm(store, "alpha")
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]
        _add_realm(store, "beta")
        assert _realms(connection) == ["alpha"]
    with store.read() as connection:
        assert _realms(connection) == ["alpha", "beta"]


def test_read_cannot_write(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.read() as connection, pytest.raises(sqlite3.OperationalError):
        connection.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("alpha", canonical_timestamp(NOW)),
        )


def test_uncommitted_write_is_rolled_back_on_exit(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        connection.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("alpha", canonical_timestamp(NOW)),
        )
    with store.read() as connection:
        assert _realms(connection) == []


def test_execute_reports_affected_rows(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        result = connection.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?), (?, ?)",
            ("alpha", canonical_timestamp(NOW), "beta", canonical_timestamp(NOW)),
        )
        assert result.rowcount == 2
        connection.commit()


def test_constraint_failure_is_the_seam_exception_and_the_driver_one(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    _add_realm(store, "alpha")
    with store.write() as connection, pytest.raises(StoreConstraintViolation) as caught:
        connection.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("alpha", canonical_timestamp(NOW)),
        )
    assert isinstance(caught.value, sqlite3.IntegrityError)
    assert not isinstance(caught.value, StoreImmutableViolation)
    assert "realms.realm_id" in str(caught.value)
    assert caught.value.name == str(caught.value)


def test_immutability_trigger_is_typed_with_its_code(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.read() as connection:
        version = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version LIMIT 1"
        ).fetchone()[0]
    with store.write() as connection, pytest.raises(StoreImmutableViolation) as caught:
        connection.execute(
            "DELETE FROM schema_migrations WHERE version = ?", (version,)
        )
    assert caught.value.code.startswith("immutable_")
    assert isinstance(caught.value, sqlite3.IntegrityError)


def test_second_writer_times_out_as_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    holder = sqlite3.connect(tmp_path / CATALOGUE_FILENAME, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    real_open = catalogue_sqlite._open_write_connection

    @contextmanager
    def impatient(data_path: Path, *, create: bool) -> Iterator[sqlite3.Connection]:
        with real_open(data_path, create=create) as connection:
            connection.execute("PRAGMA busy_timeout = 50")
            yield connection

    monkeypatch.setattr(sqlite_store, "_open_write_connection", impatient)
    try:
        with pytest.raises(StoreContention), store.write():
            pass
    finally:
        holder.rollback()
        holder.close()


def test_utf8_text_binds_as_the_string_it_is(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        connection.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            (Utf8Text("alpha"), canonical_timestamp(NOW)),
        )
        connection.commit()
    with store.read() as connection:
        value = connection.execute("SELECT realm_id FROM realms").fetchone()[0]
    assert value == "alpha"
    assert type(value) is str


@pytest.mark.parametrize(
    "statement",
    ["COMMIT", "commit", "  ROLLBACK", "END", "BEGIN", "SAVEPOINT s", "RELEASE s"],
)
def test_a_reader_cannot_end_its_own_snapshot(tmp_path: Path, statement: str) -> None:
    store = _store(tmp_path)
    _add_realm(store, "alpha")
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]
        with pytest.raises(StoreError):
            connection.execute(statement)
        _add_realm(store, "beta")
        # Still the first snapshot: the refused statement ended nothing.
        assert _realms(connection) == ["alpha"]


@pytest.mark.parametrize(
    "statement",
    ["/* hidden */ COMMIT", "-- hidden\nCOMMIT", "/* x */ BEGIN", "/**/end"],
)
def test_a_comment_does_not_hide_transaction_control(
    tmp_path: Path, statement: str
) -> None:
    store = _store(tmp_path)
    _add_realm(store, "alpha")
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]
        with pytest.raises(StoreError):
            connection.execute(statement)
        _add_realm(store, "beta")
        assert _realms(connection) == ["alpha"]


def test_a_writer_cannot_commit_behind_a_comment(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        connection.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("alpha", canonical_timestamp(NOW)),
        )
        with pytest.raises(StoreError):
            connection.execute("/* note */ COMMIT")
        connection.rollback()
    with store.read() as connection:
        assert _realms(connection) == []


def test_a_fetch_failure_without_a_result_code_is_a_store_error(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        result = connection.execute("SELECT CAST(X'FF' AS TEXT)")
        with pytest.raises(StoreError):
            result.fetchall()


def test_a_writer_cannot_send_transaction_control_as_sql(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        with pytest.raises(StoreError):
            connection.execute("COMMIT")
        with pytest.raises(StoreError):
            connection.executemany("ROLLBACK", [()])


@pytest.mark.parametrize(
    "message",
    ["projection_outbox_identity_frozen", "evidence_outbox_identity_frozen"],
)
def test_frozen_identity_triggers_are_immutable_violations(message: str) -> None:
    raised = sqlite_store.translated(sqlite3.IntegrityError(message))
    assert isinstance(raised, StoreImmutableViolation)
    assert raised.code == message


@pytest.mark.parametrize(
    "message", ["session_not_started", "workload_grant_requires_expiry"]
)
def test_other_trigger_refusals_are_constraint_violations(message: str) -> None:
    raised = sqlite_store.translated(sqlite3.IntegrityError(message))
    assert isinstance(raised, StoreConstraintViolation)
    assert not isinstance(raised, StoreImmutableViolation)
    assert raised.name == message


def _busy(code: int) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = code
    return error


@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED])
def test_a_busy_statement_in_a_write_is_contention_where_it_happens(code: int) -> None:
    # Inside a write transaction a handler for StoreError must not swallow
    # the busy timeout: it is contention at the statement, not only on exit.
    raised = sqlite_store.translated(_busy(code), writing=True)
    assert isinstance(raised, StoreContention)
    assert not isinstance(raised, StoreError)


def test_a_busy_read_stays_a_general_store_error() -> None:
    raised = sqlite_store.translated(_busy(sqlite3.SQLITE_BUSY))
    assert isinstance(raised, StoreError)
    assert isinstance(raised, sqlite3.OperationalError)


def test_a_statement_the_store_prepared_is_authorised_again() -> None:
    """The driver caches prepared statements by text. A BEGIN the store
    prepared while permitted must not be reused for a caller's identical
    text without the authoriser being asked again."""
    raw = sqlite3.connect(":memory:", isolation_level=None)
    try:
        guard = sqlite_store._guarded(raw)
        with guard.store_control():
            raw.execute("BEGIN IMMEDIATE")
            raw.rollback()
        with pytest.raises(sqlite3.DatabaseError):
            raw.execute("BEGIN IMMEDIATE")
        assert not raw.in_transaction
    finally:
        raw.close()


def test_a_writer_cannot_run_a_statement_after_its_own_rollback(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        connection.rollback()
        with pytest.raises(StoreError):
            connection.execute(
                "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
                ("alpha", canonical_timestamp(NOW)),
            )
        connection.begin()
        connection.execute(
            "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
            ("alpha", canonical_timestamp(NOW)),
        )
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["alpha"]


# --- attempt(): the savepoint (plan slice 3, Task C4 Step 1) ------------------


def _insert_realm(connection: Any, realm: str) -> None:
    connection.execute(
        "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)",
        (realm, canonical_timestamp(NOW)),
    )


def test_an_attempt_undoes_only_its_own_rows_on_a_violation(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _add_realm(store, "alpha")
    with store.write() as connection:
        _insert_realm(connection, "before")
        with pytest.raises(StoreConstraintViolation), connection.attempt():
            _insert_realm(connection, "inside")
            _insert_realm(connection, "alpha")
        _insert_realm(connection, "after")
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["after", "alpha", "before"]


def test_a_successful_attempt_keeps_its_rows(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        with connection.attempt():
            _insert_realm(connection, "inside")
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["inside"]


def test_another_error_inside_an_attempt_propagates(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        with pytest.raises(StoreError) as caught, connection.attempt():
            _insert_realm(connection, "inside")
            connection.execute("SELECT nothing FROM realms")
        assert not isinstance(caught.value, StoreConstraintViolation)
        with pytest.raises(RuntimeError), connection.attempt():
            raise RuntimeError("not the store's")
        # As without the savepoint: SQLite leaves the transaction usable.
        _insert_realm(connection, "after")
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["after", "inside"]


def test_attempts_do_not_nest(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.write() as connection, connection.attempt():
        with pytest.raises(StoreError, match="do not nest"), connection.attempt():
            pass


def test_an_attempt_does_not_open_savepoints_to_callers(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        with connection.attempt():
            _insert_realm(connection, "inside")
        for text in (
            "SAVEPOINT cairn_attempt",
            "RELEASE SAVEPOINT cairn_attempt",
            "ROLLBACK TO SAVEPOINT cairn_attempt",
        ):
            with pytest.raises(sqlite3.DatabaseError):
                connection.execute(text)


# --- attempt() lifetimes (PR C2 review round 1) --------------------------------

_INSERT_REALM = "INSERT INTO realms(realm_id, created_at) VALUES (?, ?)"


def _traced(connection: Any) -> list[str]:
    """Every statement SQLite runs on the connection from now on."""
    statements: list[str] = []
    connection._raw.set_trace_callback(statements.append)
    return statements


def test_another_exception_inside_an_attempt_releases_its_savepoint(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        traced = _traced(connection)
        for realm in ("alpha", "beta"):
            with pytest.raises(RuntimeError), connection.attempt():
                connection.execute(_INSERT_REALM, (realm, canonical_timestamp(NOW)))
                raise RuntimeError("not the store's")
        assert traced.count("SAVEPOINT cairn_attempt") == 2
        assert traced.count("RELEASE SAVEPOINT cairn_attempt") == 2
        connection.commit()
    with store.read() as connection:
        assert _realms(connection) == ["alpha", "beta"]


@pytest.mark.parametrize("control", ["commit", "rollback", "begin"])
def test_transaction_control_is_refused_inside_an_attempt(
    tmp_path: Path, control: str
) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        with connection.attempt():
            connection.execute(_INSERT_REALM, ("inside", canonical_timestamp(NOW)))
            traced = _traced(connection)
            with pytest.raises(StoreError, match="inside an attempt"):
                getattr(connection, control)()
            assert traced == []
    with store.read() as connection:
        assert _realms(connection) == []


def test_a_guarded_attempt_checks_its_authority_when_entered(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with store.write() as connection:
        guard = _GuardedTransaction(connection)
        attempt = guard.attempt()
        guard.expire()
        traced = _traced(connection)
        with pytest.raises(CatalogueTransactionError, match="transaction_expired"):
            attempt.__enter__()
        assert traced == []
