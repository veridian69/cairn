"""The move's load library (slice 10, PR 10.3): steps 3 and 4 against a
real PostgreSQL, from schema-13 SQLite sources built by Cairn's own code."""

from __future__ import annotations

import secrets
import sqlite3
import string
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import psycopg
import pytest
import test_session_verification as sv
import test_verification as f
from psycopg import pq, sql
from psycopg.rows import dict_row, tuple_row
from support import catalogue_rows
from support.catalogue_fixture import Catalogue
from support.pg_custody import canary_in
from support.postgres import (
    EmptyDatabase,
    PostgresDatabase,
    Unavailable,
    find_docker,
    server_for,
)
from support.served import lease_free

from cairn.authority import session_types as api
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.mutations import IngestAssertion
from cairn.catalogue import pg_migration
from cairn.catalogue.audit import Classification
from cairn.catalogue.pg_lease import PostgresLease
from cairn.catalogue.pg_migration import (
    MIGRATION_WRITE_PINS,
    PgMigrationError,
    pin_migration_transaction,
)
from cairn.catalogue.pg_privileges import apply_privileges
from cairn.catalogue.sqlite import CATALOGUE_FILENAME
from cairn.catalogue.transactions import CatalogueTransactions, Committed
from cairn.catalogue.verification import VerificationError
from cairn.evidence.attic import ATTIC_FILENAME, SqliteAttic
from cairn.evidence.delivery import deliver_evidence_outbox
from cairn.legacy_sqlite import SourceError, custody, open_schema13
from cairn.legacy_sqlite.schema13 import Schema13
from cairn.operations import move_load
from cairn.operations.move_inventory import CATALOGUE_COPIES, digest_rows
from cairn.operations.move_load import MoveLoadError
from cairn.runtime.lease import LeaseError

pytestmark = pytest.mark.postgres


@contextmanager
def _owner_lease(database: PostgresDatabase) -> Iterator[PostgresLease]:
    lease = PostgresLease(database.owner.login(), run_id=uuid4())
    lease.acquire()
    try:
        yield lease
    finally:
        _end_lease(database, lease)


def _end_lease(database: PostgresDatabase, lease: PostgresLease) -> None:
    """Releases ``lease`` and returns once the server has let its lock go.
    ``release()`` closes the lease's connection and returns at once; its
    backend ends the transaction, and with it the lock, only when it next
    runs, which on a loaded machine can be after a step's last check. Until
    then the lease is still held, by design: no other session can take it,
    and ``require_holder`` rightly passes."""
    lease.release()
    lease_free(database)


@contextmanager
def _owner_transaction(database: PostgresDatabase) -> Iterator[psycopg.Connection[Any]]:
    """The caller's side of a step: an owner transaction, pinned as
    restore's writer pins it, committed when the block ends cleanly."""
    with psycopg.connect(**database.owner.login().keywords(), autocommit=True) as raw:
        raw.execute("BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE")
        pin_migration_transaction(raw, MIGRATION_WRITE_PINS)
        try:
            yield raw
        except BaseException:
            if not raw.broken:
                raw.execute("ROLLBACK")
            raise
        raw.execute("COMMIT")


def _source(root: Path) -> Catalogue:
    source = Catalogue("sqlite", root)
    source.create("c", f.INSTANCE_ID, f.NOW)
    return source


NUL_BODY = "before\x00after"
NUL_METADATA = '{"note":"a\\u0000b"}'
BINARY_PAYLOAD = b"\xff\xfe\x00\x80 not UTF-8 \xc3\x28"
LONG_WORD_PAYLOAD = b"w" * 4096
PENDING_PAYLOAD = b"pending evidence, still in the outbox"


def _ingest(
    service: Any,
    body: str,
    *,
    metadata: str | None = None,
    payload: bytes | None = None,
) -> Any:
    ingested = service._authority.ingest(
        sv.ACTOR,
        IngestAssertion(
            sv.SCOPE,
            Classification.INTERNAL,
            SourceType.AGENT_CLAIM,
            (FactDraft(body, None, None),),
            metadata=metadata,
            evidence_payload=payload,
        ),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
    )
    assert isinstance(ingested, Committed), ingested
    return ingested.value


def _design_source(root: Path, *, body: str = NUL_BODY) -> Path:
    """The design's fixtures (design "Historical load"), written by Cairn's
    own code on SQLite: a pre-0011 terminal, an abandoned turn and its
    replacement, a body holding U+0000, metadata holding the escape
    ``\\u0000``, a delivered payload that is not UTF-8, a delivered payload
    that is one 4,096-byte word, one payload still pending in the outbox,
    and a projection queue that held work and was drained."""
    source = Catalogue("sqlite", root)
    catalogue_rows.enter(source)
    try:
        sv.test_actual_0010_terminal_without_any_claim_history_is_valid(source)
        service = sv._service(source.store("c"))
        sid, abandoned, replacement = uuid4(), uuid4(), uuid4()
        sv._call(
            service, "open", api.OpenSession(sv.SCOPE, sid, Classification.INTERNAL)
        )
        sv._call(service, "begin", api.BeginTurn(sv.SCOPE, sid, abandoned, uuid4()))
        sv._call(
            service,
            "abandon",
            api.AbandonTurn(sv.SCOPE, sid, abandoned, "Interrupted before preparation"),
        )
        attempt = uuid4()
        sv._call(
            service,
            "begin",
            api.BeginTurn(sv.SCOPE, sid, replacement, attempt, abandoned),
        )
        sv._call(
            service,
            "prepare",
            api.PrepareTurn(
                sv.SCOPE,
                sid,
                replacement,
                attempt,
                "The replacement's response",
                (api.DurableObservation("Replacement observation"),),
            ),
        )
        sv._call(service, "commit", api.CommitTurn(sv.SCOPE, sid, replacement))
        _ingest(service, body)
        _ingest(
            service, "binary evidence", metadata=NUL_METADATA, payload=BINARY_PAYLOAD
        )
        _ingest(service, "one long word", payload=LONG_WORD_PAYLOAD)
        data = source.path("c")
        transactions = CatalogueTransactions(
            source.store("c"),
            writer_gate=threading.Lock(),
            clock=lambda: f.NOW,
            uuid_factory=uuid4,
        )
        delivered = deliver_evidence_outbox(
            transactions, SqliteAttic(data), clock=lambda: f.NOW
        )
        assert (delivered.delivered, delivered.failed, delivered.remaining) == (2, 0, 0)
        _ingest(service, "pending evidence", payload=PENDING_PAYLOAD)
        source.verify("c", f.INSTANCE_ID)
    finally:
        catalogue_rows.leave(source)
        source.close()
    # The queue held work and a projector drained it, as v0.11's did.
    with closing(sqlite3.connect(data / CATALOGUE_FILENAME)) as connection:
        with connection:
            connection.execute("DELETE FROM projection_outbox")
    return data


def _move(
    database: PostgresDatabase, data: Path, *, verified: bool = True
) -> move_load.MoveLoadResult:
    """Steps 3 and 4 as the move runs them: one owner lease, the baseline
    committed, then the load committed."""
    with _owner_lease(database) as lease:
        _baseline(database, lease)
        with open_schema13(data) as reader:
            if verified:
                custody.verify_source_custody(reader, f.INSTANCE_ID, attic_enabled=True)
            with _owner_transaction(database) as raw:
                return move_load.load_source(raw, lease.holder, reader)


def _baseline(database: PostgresDatabase, lease: PostgresLease) -> None:
    with _owner_transaction(database) as raw:
        move_load.create_baseline(raw, lease.holder)


def _refused_load(
    database: PostgresDatabase, data: Path, code: str, **names: str
) -> MoveLoadError:
    """A load refused with ``code``, rolled back by its caller, leaving the
    baselined target as it was."""
    with _owner_lease(database) as lease:
        _baseline(database, lease)
        with open_schema13(data) as reader:
            with pytest.raises(MoveLoadError) as refused:
                with _owner_transaction(database) as raw:
                    move_load.load_source(raw, lease.holder, reader)
    assert refused.value.code == code
    assert (refused.value.table, refused.value.constraint) == (
        names.get("table", ""),
        names.get("constraint", ""),
    )
    assert refused.value.__cause__ is None
    assert refused.value.__context__ is None
    # A fresh refusal from the boundary: no frame of the load's own, whose
    # locals could hold a driver error or a row, travels with it.
    frames = set()
    trace = refused.value.__traceback__
    while trace is not None:
        frames.add(trace.tb_frame.f_code.co_name)
        trace = trace.tb_next
    assert frames.isdisjoint({"_load", "_copy", "_insert_rows", "_compare"})
    _assert_untouched(database)
    return refused.value


def _superuser(database: PostgresDatabase) -> psycopg.Connection[Any]:
    return psycopg.connect(database.conninfo().reveal(), autocommit=True)


def _sequence(connection: psycopg.Connection[Any], table: str, column: str) -> Any:
    return _one(
        connection,
        sql.SQL("SELECT last_value, is_called FROM {}").format(
            sql.SQL(
                _one(
                    connection,
                    "SELECT pg_catalog.pg_get_serial_sequence(%s, %s)",
                    (f"cairn.{table}", column),
                )[0]
            )
        ),
    )


def _one(connection: psycopg.Connection[Any], query: Any, params: Any = None) -> Any:
    row = connection.execute(query, params).fetchone()
    assert row is not None
    return row


def _assert_untouched(database: PostgresDatabase) -> None:
    """A baselined target that no load has written to."""
    with _superuser(database) as admin:
        for table in (*CATALOGUE_COPIES, "attic_payloads"):
            assert admin.execute(
                sql.SQL("SELECT count(*) FROM {}").format(
                    sql.Identifier("cairn", table)
                )
            ).fetchone() == (0,), table
        assert admin.execute(
            "SELECT singleton, epoch, run_id FROM cairn.instance_gate"
        ).fetchall() == [(1, 0, None)]
        assert (
            admin.execute(
                move_load._NOT_ENABLED, {"schemas": ["cairn", "cairn_index"]}
            ).fetchall()
            == []
        )
        assert _sequence(admin, "projection_outbox", "sequence") == (1, False)
        assert _sequence(admin, "attic_payloads", "id") == (1, False)


def _first_insert(database: PostgresDatabase) -> dict[str, int]:
    """The value the first insert into each identity takes after the move,
    rolled back: as the superuser with the replication role, so that no
    foreign key needs a referenced row."""
    taken = {}
    with _superuser(database) as admin:
        with admin.transaction(force_rollback=True):
            admin.execute("SET LOCAL session_replication_role = replica")
            taken["projection_outbox"] = _one(
                admin,
                "INSERT INTO cairn.projection_outbox "
                "(work_id, kind, fact_id, created_at, attempts) "
                "VALUES (%s, 'fact-rebuild', %s, '2026-08-05T12:00:00.000000Z', 0) "
                "RETURNING sequence",
                (str(uuid4()), str(uuid4())),
            )[0]
            taken["attic_payloads"] = _one(
                admin,
                "INSERT INTO cairn.attic_payloads (evidence_id, payload, digest) "
                "VALUES (%s, %s, %s) RETURNING id",
                (str(uuid4()), b"x", bytes(32)),
            )[0]
    return taken


# --- The fixtures, loaded --------------------------------------------------------


def _negative_attic_source(root: Path) -> Path:
    data = _design_source(root)
    with closing(sqlite3.connect(data / ATTIC_FILENAME)) as attic, attic:
        attic.execute("UPDATE payloads SET id = id - 5")
    return data


def test_a_negative_attic_maximum_resumes_where_sqlite_would(tmp_path: Path) -> None:
    data = _negative_attic_source(tmp_path / "src")
    with open_schema13(data) as reader:
        custody.verify_source_custody(reader, f.INSTANCE_ID, attic_enabled=True)
        restart = reader.next_identity("payloads", "id")
    with closing(sqlite3.connect(data / ATTIC_FILENAME)) as attic, attic:
        assert attic.execute("SELECT max(id) FROM payloads").fetchone() == (-3,)
        actual = attic.execute(
            "INSERT INTO payloads (evidence_id, payload, digest) VALUES (?, ?, ?)",
            (str(uuid4()), b"x", bytes(32)),
        ).lastrowid
    assert actual == -2
    assert restart == actual


def _queue_at(data: Path, highest: int, used: int) -> None:
    with closing(sqlite3.connect(data / CATALOGUE_FILENAME)) as queue, queue:
        queue.execute(
            "INSERT INTO projection_outbox "
            "(sequence, work_id, kind, fact_id, created_at, attempts) "
            "SELECT ?, ?, 'fact-rebuild', fact_id, ?, 0 FROM facts LIMIT 1",
            (highest, str(uuid4()), "2026-08-05T12:00:00.000000Z"),
        )
        queue.execute(
            "UPDATE sqlite_sequence SET seq = ? WHERE name = 'projection_outbox'",
            (used,),
        )


@pytest.mark.parametrize(
    ("table", "highest"),
    [
        ("attic_payloads", -3),
        ("projection_outbox", -3),
        ("attic_payloads", 2**63 - 1),
        ("projection_outbox", 2**63 - 1),
    ],
    ids=["attic-negative", "projection-negative", "attic-max", "projection-max"],
)
def test_an_unrepresentable_restart_is_refused_before_writes(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    highest: int,
) -> None:
    if table == "attic_payloads" and highest < 0:
        data = _negative_attic_source(tmp_path / "src")
    else:
        data = _design_source(tmp_path / "src")
        if table == "attic_payloads":
            with closing(sqlite3.connect(data / ATTIC_FILENAME)) as attic, attic:
                attic.execute("UPDATE payloads SET id = ? WHERE id = 2", (highest,))
        else:
            _queue_at(data, highest, highest)
    changes: list[tuple[str, str, str]] = []
    original = move_load._trigger

    def observe(action: str, name: str, trigger: str) -> sql.Composed:
        changes.append((action, name, trigger))
        return original(action, name, trigger)

    monkeypatch.setattr(move_load, "_trigger", observe)
    _refused_load(postgres_empty_database, data, "identity_out_of_range", table=table)
    assert changes == []


def test_the_projection_maximum_wins_over_an_older_sqlite_sequence(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    data = _design_source(tmp_path / "src")
    _queue_at(data, 30, 1)
    result = _move(postgres_empty_database, data)
    assert result.identities["projection_outbox"] == (31, False)
    assert _first_insert(postgres_empty_database)["projection_outbox"] == 31


def test_an_attic_with_a_gap_restarts_after_its_highest_id(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    data = _design_source(tmp_path / "src")
    with closing(sqlite3.connect(data / ATTIC_FILENAME)) as attic, attic:
        attic.execute("UPDATE payloads SET id = 1000 WHERE id = 2")
    result = _move(postgres_empty_database, data)
    assert result.identities["attic_payloads"] == (1001, False)
    assert _first_insert(postgres_empty_database)["attic_payloads"] == 1001


def test_a_never_used_source_loads_and_restarts_both_identities_at_one(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    source = _source(tmp_path / "src")
    data = source.path("c")
    source.close()
    result = _move(postgres_empty_database, data)
    assert result.tables["catalogue_metadata"].row_count == 1
    assert sum(digest.row_count for digest in result.tables.values()) == 2
    assert result.identities == {
        "projection_outbox": (1, False),
        "attic_payloads": (1, False),
    }
    assert _first_insert(postgres_empty_database) == {
        "projection_outbox": 1,
        "attic_payloads": 1,
    }


def test_the_design_fixtures_load_digest_equal(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    data = _design_source(tmp_path / "src")
    with open_schema13(data) as reader:
        expected = {name: digest_rows(reader.rows(name)) for name in CATALOGUE_COPIES}
        expected["attic_payloads"] = digest_rows(reader.attic_rows())
        drained = reader.next_identity("projection_outbox", "sequence")
    with closing(sqlite3.connect(data / CATALOGUE_FILENAME)) as source:
        (sequence_sum,) = source.execute(
            "SELECT sum(last_sequence) FROM audit_heads"
        ).fetchone()
    result = _move(postgres_empty_database, data)

    # Every inventory table, and the Attic, equal by digest; the fixture's
    # own shapes are among the rows.
    assert dict(result.tables) == expected
    counts = {name: digest.row_count for name, digest in result.tables.items()}
    assert counts["memory_session_terminals"] == 2
    assert counts["memory_session_commit_claims"] == 1
    assert counts["memory_session_abandonments"] == 1
    assert counts["memory_session_turns"] == 3
    assert counts["evidence_outbox"] == 1
    assert counts["attic_payloads"] == 2
    with _superuser(postgres_empty_database) as admin:
        assert admin.execute(
            "SELECT count(*) FROM cairn.facts WHERE body = %s", (NUL_BODY.encode(),)
        ).fetchone() == (1,)
        assert admin.execute(
            "SELECT count(*) FROM cairn.assertions WHERE metadata = %s",
            (NUL_METADATA,),
        ).fetchone() == (1,)
        assert sorted(
            bytes(row[0])
            for row in admin.execute("SELECT payload FROM cairn.attic_payloads")
        ) == sorted([BINARY_PAYLOAD, LONG_WORD_PAYLOAD])
        assert admin.execute(
            "SELECT count(*) FROM cairn.evidence_outbox WHERE payload = %s",
            (PENDING_PAYLOAD,),
        ).fetchone() == (1,)
        # Only the fixture's own rows: nothing queued for projection.
        assert admin.execute(
            "SELECT count(*) FROM cairn.projection_outbox"
        ).fetchone() == (0,)
    # The drained queue resumes after the source's last value; the Attic
    # after its highest id. Each read back inside the load, as restarted,
    # and each the value of the first insert after the commit.
    assert drained > 1
    assert result.identities == {
        "projection_outbox": (drained, False),
        "attic_payloads": (3, False),
    }
    assert _first_insert(postgres_empty_database) == {
        "projection_outbox": drained,
        "attic_payloads": 3,
    }
    assert result.audit_heads.count == counts["audit_heads"]
    assert sequence_sum > result.audit_heads.count
    assert result.audit_heads.sequence_sum == sequence_sum


def test_the_load_commits_a_store_the_postgres_verifier_accepts(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    pytestconfig: pytest.Config,
) -> None:
    data = _design_source(tmp_path / "src")
    _move(postgres_empty_database, data)
    report = _verify(tmp_path, postgres_empty_database, pytestconfig)
    assert report.evidence_outbox_depth == 1


def _verify(
    tmp_path: Path, database: PostgresDatabase, pytestconfig: pytest.Config
) -> Any:
    """The full PostgreSQL verifier, as the catalogue fixture runs it, once
    the owner has applied the object grants."""
    apply_privileges(database.owner.login())
    target = Catalogue(
        "postgres", tmp_path / "pg", server=server_for(pytestconfig, "catalogue")
    )
    (tmp_path / "pg" / "moved").mkdir(parents=True)
    target._databases["moved"] = database
    target._register("moved")
    try:
        return target.verify("moved", f.INSTANCE_ID)
    finally:
        target._databases.clear()
        target.close()


# --- S1's observations, asserted --------------------------------------------------


def test_with_the_guards_in_force_a_replacement_turn_is_refused(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _design_source(tmp_path / "src")
    monkeypatch.setattr(move_load, "insert_guards", lambda: ())
    _refused_load(
        postgres_empty_database,
        data,
        "load_row_refused",
        table="memory_session_turns",
        constraint="session_not_abandoned",
    )


def test_enabling_a_guard_before_the_keys_are_checked_fails_where_checks_pend(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    data = _design_source(tmp_path / "src")
    outcome: dict[str, str] = {}
    with _owner_lease(postgres_empty_database) as lease:
        _baseline(postgres_empty_database, lease)
        with open_schema13(data) as reader:
            with pytest.raises(RuntimeError, match="^rolled back$"):
                with _owner_transaction(postgres_empty_database) as raw:
                    guards = move_load.insert_guards()
                    for table, name in guards:
                        raw.execute(move_load._trigger("DISABLE", table, name))
                    raw.execute("SET CONSTRAINTS ALL DEFERRED")
                    for table in CATALOGUE_COPIES:
                        columns = tuple(c.name for c in reader.tables[table].columns)
                        move_load._copy(
                            raw, table, columns, reader.rows(table), overriding=False
                        )
                    for table, name in guards:
                        raw.execute("SAVEPOINT probe")
                        try:
                            raw.execute(move_load._trigger("ENABLE", table, name))
                            outcome[table] = "enabled"
                        except psycopg.Error as error:
                            outcome[table] = error.sqlstate or ""
                        raw.execute("ROLLBACK TO SAVEPOINT probe")
                    raise RuntimeError("rolled back")
    assert outcome == {
        "grants": "enabled",
        "memory_session_abandonments": "enabled",
        "memory_session_preparations": "enabled",
        "memory_session_terminals": "55006",
        "memory_session_turns": "55006",
    }
    _assert_untouched(postgres_empty_database)


def _skip_enabling(table: str) -> Callable[[str, str, str], sql.Composable]:
    original = move_load._trigger

    def trigger(action: str, on: str, name: str) -> sql.Composable:
        if action == "ENABLE" and on == table:
            return sql.SQL("SELECT 1")
        return original(action, on, name)

    return trigger


def test_a_guard_left_disabled_is_refused_before_the_commit(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _design_source(tmp_path / "src")
    monkeypatch.setattr(move_load, "_trigger", _skip_enabling("grants"))
    _refused_load(postgres_empty_database, data, "trigger_disabled")


def test_a_guard_left_disabled_at_the_commit_fails_the_verifier(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: pytest.Config,
) -> None:
    """Why the load confirms every trigger before it commits."""
    data = _design_source(tmp_path / "src")
    monkeypatch.setattr(move_load, "_trigger", _skip_enabling("grants"))
    monkeypatch.setattr(
        move_load, "_NOT_ENABLED", "SELECT %(schemas)s::text[] WHERE false"
    )
    _move(postgres_empty_database, data)
    with pytest.raises(VerificationError) as refused:
        _verify(tmp_path, postgres_empty_database, pytestconfig)
    assert refused.value.code == "catalogue_schema_invalid"


def test_every_trigger_that_fires_on_insert_is_a_listed_guard(
    postgres_empty_database: PostgresDatabase,
) -> None:
    with _owner_lease(postgres_empty_database) as lease:
        _baseline(postgres_empty_database, lease)
    with _superuser(postgres_empty_database) as admin:
        found = admin.execute(
            "SELECT c.relname::text, t.tgname::text FROM pg_catalog.pg_trigger t "
            "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname IN ('cairn', 'cairn_index') AND NOT t.tgisinternal "
            "AND (t.tgtype::int & 4) <> 0"
        ).fetchall()
    assert set(found) == set(move_load.insert_guards())
    assert len(move_load.insert_guards()) == 5


# --- Equality checks: each refuses, and the caller's rollback leaves nothing ----


@pytest.mark.parametrize(
    ("table", "column"),
    [("facts", "body"), ("attic_payloads", "payload"), ("audit_heads", "last_hash")],
)
def test_a_row_that_differs_from_the_source_is_a_digest_mismatch(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    column: str,
) -> None:
    data = _design_source(tmp_path / "src")
    original = move_load._insert_rows

    def altered(
        connection: Any, name: str, columns: Any, statement: Any, rows: Any
    ) -> None:
        if name == table:
            rows = list(rows)
            at = columns.index(column)
            last = list(rows[-1])
            value = bytes(last[at])
            # A byte other than the one there: the audit head's hash is a
            # digest, which ends in "!" in one run of 256.
            last[at] = value[:-1] + (b"?" if value.endswith(b"!") else b"!")
            rows[-1] = tuple(last)
        original(connection, name, columns, statement, rows)

    monkeypatch.setattr(move_load, "_insert_rows", altered)
    _refused_load(postgres_empty_database, data, "digest_mismatch", table=table)


def test_a_sequence_that_does_not_read_back_as_restarted_is_refused(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _design_source(tmp_path / "src")
    monkeypatch.setattr(
        move_load,
        "_after_restart",
        lambda connection: connection.execute(
            "SELECT pg_catalog.nextval('cairn.projection_outbox_sequence_seq')"
        ),
    )
    # The restart rolls back with the load: no residue (S1, round 1).
    _refused_load(
        postgres_empty_database, data, "sequence_mismatch", table="projection_outbox"
    )


# --- Refusals ---------------------------------------------------------------------


def test_a_load_whose_lease_ended_before_the_commit_is_refused(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _design_source(tmp_path / "src")
    with _owner_lease(postgres_empty_database) as lease:
        _baseline(postgres_empty_database, lease)
        monkeypatch.setattr(
            move_load,
            "_after_restart",
            lambda _: _end_lease(postgres_empty_database, lease),
        )
        with open_schema13(data) as reader:
            with pytest.raises(MoveLoadError, match="^lease_not_held$"):
                with _owner_transaction(postgres_empty_database) as raw:
                    move_load.load_source(raw, lease.holder, reader)
    _assert_untouched(postgres_empty_database)


def test_a_load_for_another_holder_writes_nothing(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    data = _design_source(tmp_path / "src")
    with _owner_lease(postgres_empty_database) as earlier:
        _baseline(postgres_empty_database, earlier)
        stale = earlier.holder
    with _owner_lease(postgres_empty_database) as lease:
        with open_schema13(data) as reader:
            with _owner_transaction(postgres_empty_database) as raw:
                with pytest.raises(MoveLoadError, match="^lease_not_held$"):
                    move_load.load_source(raw, stale, reader)
                # Still in the transaction: nothing was written in it.
                assert (
                    raw.execute(
                        move_load._NOT_ENABLED, {"schemas": ["cairn"]}
                    ).fetchall()
                    == []
                )
                assert raw.execute(
                    "SELECT count(*) FROM cairn.catalogue_metadata"
                ).fetchone() == (0,)
            assert lease.holder != stale
    _assert_untouched(postgres_empty_database)


def test_a_baseline_for_another_holder_writes_nothing(
    postgres_empty_database: PostgresDatabase,
) -> None:
    with _owner_lease(postgres_empty_database) as earlier:
        stale = earlier.holder
    with _owner_lease(postgres_empty_database):
        with _owner_transaction(postgres_empty_database) as raw:
            with pytest.raises(MoveLoadError, match="^lease_not_held$"):
                move_load.create_baseline(raw, stale)
            assert raw.execute(
                "SELECT count(*) FROM pg_catalog.pg_namespace "
                "WHERE nspname IN ('cairn', 'cairn_index')"
            ).fetchone() == (0,)


def test_a_stale_baseline_holder_is_refused_even_with_a_schema_present(
    postgres_empty_database: PostgresDatabase,
) -> None:
    with _owner_lease(postgres_empty_database) as earlier:
        _baseline(postgres_empty_database, earlier)
        stale = earlier.holder
    with _owner_lease(postgres_empty_database):
        with pytest.raises(MoveLoadError, match="^lease_not_held$"):
            with _owner_transaction(postgres_empty_database) as raw:
                move_load.create_baseline(raw, stale)
    _assert_untouched(postgres_empty_database)


def test_lease_loss_while_waiting_for_the_gate_is_refused_before_writes(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    database = postgres_empty_database
    data = _design_source(tmp_path / "src")
    with _owner_lease(database) as lease:
        _baseline(database, lease)
        holder = lease.holder

        def load() -> None:
            with (
                open_schema13(data) as reader,
                psycopg.connect(**database.owner.login().keywords()) as raw,
                raw.transaction(force_rollback=True),
            ):
                pin_migration_transaction(raw, MIGRATION_WRITE_PINS)
                raw.execute("SET LOCAL lock_timeout = '10s'")
                with pytest.raises(MoveLoadError, match="^lease_not_held$"):
                    move_load.load_source(raw, holder, reader)
                assert (
                    raw.execute(
                        move_load._NOT_ENABLED, {"schemas": ["cairn"]}
                    ).fetchall()
                    == []
                )
                assert raw.execute(
                    "SELECT count(*) FROM cairn.catalogue_metadata"
                ).fetchone() == (0,)

        with ThreadPoolExecutor(max_workers=1) as pool, _superuser(database) as admin:
            with admin.transaction():
                admin.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE")
                pid = admin.info.backend_pid
                worker = pool.submit(load)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not worker.done():
                    admin.execute("SELECT pg_catalog.pg_stat_clear_snapshot()")
                    if admin.execute(
                        "SELECT 1 FROM pg_catalog.pg_stat_activity "
                        "WHERE datname = current_database() "
                        "AND %s = ANY(pg_catalog.pg_blocking_pids(pid))",
                        (pid,),
                    ).fetchone():
                        break
                    time.sleep(0.01)
                else:
                    raise AssertionError("load did not wait for the gate")
                _end_lease(database, lease)
            worker.result(timeout=10)
    _assert_untouched(database)


def test_a_baseline_whose_lease_ended_before_the_commit_is_refused(
    postgres_empty_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _owner_lease(postgres_empty_database) as lease:
        original = pg_migration.apply_baseline_held

        def then_lose_the_lease(*args: Any) -> Any:
            created = original(*args)
            _end_lease(postgres_empty_database, lease)
            return created

        monkeypatch.setattr(move_load, "apply_baseline_held", then_lose_the_lease)
        with pytest.raises(MoveLoadError, match="^lease_not_held$"):
            _baseline(postgres_empty_database, lease)
    with _superuser(postgres_empty_database) as admin:
        assert admin.execute(
            "SELECT count(*) FROM pg_catalog.pg_namespace "
            "WHERE nspname IN ('cairn', 'cairn_index')"
        ).fetchone() == (0,)


def test_the_held_baseline_refuses_a_database_that_already_holds_it(
    postgres_empty_database: PostgresDatabase,
) -> None:
    """``apply_baseline_held`` never answers ``Current``: under a lease the
    caller holds, an existing baseline is ``catalogue_present``."""
    with _owner_lease(postgres_empty_database) as lease:
        _baseline(postgres_empty_database, lease)
        with _owner_transaction(postgres_empty_database) as raw:
            with pytest.raises(PgMigrationError, match="catalogue_present$"):
                pg_migration.apply_baseline_held(raw, lease.holder, lambda: f.NOW)


@pytest.mark.parametrize("schema", ["cairn", "cairn_index"])
def test_a_target_holding_either_schema_is_not_empty_before_any_write(
    postgres_empty_database: PostgresDatabase, schema: str
) -> None:
    """Another command may create a schema between the preflight and the
    lease: checked again under it."""
    with psycopg.connect(
        postgres_empty_database.owner.conninfo().reveal(), autocommit=True
    ) as owner:
        owner.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    with _owner_lease(postgres_empty_database) as lease:
        with _owner_transaction(postgres_empty_database) as raw:
            with pytest.raises(MoveLoadError, match="^target_not_empty$"):
                move_load.create_baseline(raw, lease.holder)
            assert raw.execute(
                "SELECT count(*) FROM pg_catalog.pg_namespace "
                "WHERE nspname IN ('cairn', 'cairn_index')"
            ).fetchone() == (1,)


def test_a_target_loaded_once_is_not_loaded_again(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    data = _source(tmp_path / "src").path("c")
    _move(postgres_empty_database, data)
    with _owner_lease(postgres_empty_database) as lease:
        with open_schema13(data) as reader:
            with pytest.raises(MoveLoadError, match="^target_not_empty$"):
                with _owner_transaction(postgres_empty_database) as raw:
                    move_load.load_source(raw, lease.holder, reader)
        with pytest.raises(MoveLoadError, match="^target_not_empty$"):
            _baseline(postgres_empty_database, lease)


@pytest.mark.parametrize(
    "table", ["store_activation", "projection_outbox", "attic_search"]
)
def test_a_row_in_a_non_copied_table_prevents_the_load(
    tmp_path: Path, postgres_empty_database: PostgresDatabase, table: str
) -> None:
    database = postgres_empty_database
    data = _source(tmp_path / "src").path("c")
    with _owner_lease(database) as lease:
        _baseline(database, lease)
        with _superuser(database) as admin, admin.transaction():
            admin.execute("SET LOCAL session_replication_role = replica")
            if table == "store_activation":
                admin.execute(
                    "INSERT INTO cairn.store_activation VALUES (1, %s, NULL, %s)",
                    (str(uuid4()), "2026-08-05T12:00:00.000000Z"),
                )
            elif table == "projection_outbox":
                admin.execute(
                    "INSERT INTO cairn.projection_outbox "
                    "(sequence, work_id, kind, fact_id, created_at, attempts) "
                    "OVERRIDING SYSTEM VALUE VALUES (1, %s, 'fact-rebuild', %s, %s, 0)",
                    (str(uuid4()), str(uuid4()), "2026-08-05T12:00:00.000000Z"),
                )
            else:
                admin.execute("INSERT INTO cairn_index.attic_search VALUES (1, NULL)")
        with open_schema13(data) as reader:
            with _owner_transaction(database) as raw:
                with pytest.raises(MoveLoadError, match="^target_not_empty$"):
                    move_load.load_source(raw, lease.holder, reader)
                assert raw.execute(
                    "SELECT count(*) FROM cairn.catalogue_metadata"
                ).fetchone() == (0,)


def test_a_target_whose_gate_was_published_is_refused(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    data = _source(tmp_path / "src").path("c")
    with _owner_lease(postgres_empty_database) as lease:
        _baseline(postgres_empty_database, lease)
        lease.publish()
        with open_schema13(data) as reader:
            with pytest.raises(MoveLoadError, match="^target_state_invalid$"):
                with _owner_transaction(postgres_empty_database) as raw:
                    move_load.load_source(raw, lease.holder, reader)


def test_a_session_that_is_not_the_owner_is_refused(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    data = _source(tmp_path / "src").path("c")
    app = postgres_empty_database.app
    lease = PostgresLease(app.login(), run_id=uuid4())
    lease.acquire()
    try:
        with open_schema13(data) as reader:
            with psycopg.connect(**app.login().keywords(), autocommit=True) as raw:
                raw.execute("BEGIN")
                with pytest.raises(MoveLoadError, match="^store_role_mismatch$"):
                    move_load.load_source(raw, lease.holder, reader)
                with pytest.raises(MoveLoadError, match="^store_role_mismatch$"):
                    move_load.create_baseline(raw, lease.holder)
    finally:
        lease.release()


def test_an_owner_role_assumed_from_another_login_is_refused(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    database = postgres_empty_database
    data = _source(tmp_path / "src").path("c")
    with _owner_lease(database) as lease:
        _baseline(database, lease)
        with open_schema13(data) as reader, _superuser(database) as admin:
            with admin.transaction(force_rollback=True):
                pin_migration_transaction(admin, MIGRATION_WRITE_PINS)
                admin.execute("SET LOCAL ROLE cairn_owner")
                with pytest.raises(MoveLoadError, match="^store_role_mismatch$"):
                    move_load.create_baseline(admin, lease.holder)
                with pytest.raises(MoveLoadError, match="^store_role_mismatch$"):
                    move_load.load_source(admin, lease.holder, reader)
    _assert_untouched(database)


@pytest.mark.parametrize(
    "settings",
    ["ISOLATION LEVEL REPEATABLE READ", "READ ONLY"],
    ids=["repeatable-read", "read-only"],
)
def test_both_steps_require_read_committed_and_read_write(
    tmp_path: Path, postgres_empty_database: PostgresDatabase, settings: str
) -> None:
    database = postgres_empty_database
    data = _source(tmp_path / "src").path("c")
    with _owner_lease(database) as lease, open_schema13(data) as reader:
        with psycopg.connect(
            **database.owner.login().keywords(), autocommit=True
        ) as raw:
            raw.execute(sql.SQL("BEGIN {}").format(sql.SQL(settings)))
            with pytest.raises(MoveLoadError, match="^transaction_settings_invalid$"):
                move_load.create_baseline(raw, lease.holder)
            with pytest.raises(MoveLoadError, match="^transaction_settings_invalid$"):
                move_load.load_source(raw, lease.holder, reader)


def test_a_session_with_triggers_off_or_another_encoding_is_refused(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    data = _source(tmp_path / "src").path("c")
    with _owner_lease(postgres_empty_database) as lease:
        _baseline(postgres_empty_database, lease)
        with open_schema13(data) as reader:
            with pytest.raises(MoveLoadError, match="^client_encoding_not_utf8$"):
                with _owner_transaction(postgres_empty_database) as raw:
                    raw.execute("SET LOCAL client_encoding = 'LATIN1'")
                    move_load.load_source(raw, lease.holder, reader)
            with _superuser(postgres_empty_database) as admin:
                admin.execute(
                    sql.SQL(
                        "ALTER ROLE cairn_owner IN DATABASE {} "
                        "SET session_replication_role = replica"
                    ).format(sql.Identifier(postgres_empty_database.dbname))
                )
            with pytest.raises(MoveLoadError, match="^target_state_invalid$"):
                with _owner_transaction(postgres_empty_database) as raw:
                    move_load.load_source(raw, lease.holder, reader)
    _assert_untouched(postgres_empty_database)


def test_a_source_read_failure_mid_copy_keeps_the_readers_code(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader refusal raised while ``executemany`` consumes its rows
    leaves as the reader's own closed code, not as a driver failure."""
    data = _design_source(tmp_path / "src")
    original = Schema13.rows

    def failing(self: Schema13, name: str) -> Iterator[Any]:
        rows = original(self, name)
        if name == "facts":
            yield next(rows)
            raise SourceError("source_text_invalid")
        yield from rows

    monkeypatch.setattr(Schema13, "rows", failing)
    _refused_load(postgres_empty_database, data, "source_text_invalid")


def test_a_deferred_key_refusal_keeps_its_table_and_constraint(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _design_source(tmp_path / "src")
    original = move_load._insert_rows
    missing = str(uuid4())
    copied: list[str] = []

    def break_replacement(
        connection: move_load.Connection,
        table: str,
        columns: tuple[str, ...],
        statement: sql.Composed,
        rows: Iterator[Any],
    ) -> None:
        if table == "memory_session_turns":
            index = columns.index("replaces_turn_id")
            rows = (
                (*row[:index], missing, *row[index + 1 :])
                if row[index] is not None
                else row
                for row in rows
            )
        original(connection, table, columns, statement, rows)
        copied.append(table)

    monkeypatch.setattr(move_load, "_insert_rows", break_replacement)
    refused = _refused_load(
        postgres_empty_database,
        data,
        "load_row_refused",
        table="memory_session_turns",
        constraint="memory_session_turns_session_id_replaces_turn_id_fkey",
    )
    assert copied[-1] == "attic_payloads"
    assert missing not in str(refused) + repr(refused)


@pytest.mark.parametrize("wait_at", ["settings", "gate", "insert", "immediate"])
def test_lock_contention_has_a_bound_and_a_closed_refusal(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    wait_at: str,
) -> None:
    database = postgres_empty_database
    data = _design_source(tmp_path / "src")
    monkeypatch.setattr(move_load, "LOCK_TIMEOUT", "150ms")
    with _owner_lease(database) as lease:
        _baseline(database, lease)
        with _superuser(database) as blocker:
            if wait_at == "immediate":
                blocker.execute("""
                    CREATE FUNCTION public.move_delayed_lock() RETURNS trigger
                    LANGUAGE plpgsql AS $$
                    BEGIN PERFORM pg_catalog.pg_advisory_xact_lock(123, 456);
                        RETURN NEW;
                    END;
                    $$;
                    CREATE CONSTRAINT TRIGGER move_delayed_lock
                    AFTER INSERT ON cairn.catalogue_metadata
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                    EXECUTE FUNCTION public.move_delayed_lock();
                    """)
            with blocker.transaction(), open_schema13(data) as reader:
                blocker.execute(
                    sql.SQL(
                        {
                            "settings": "LOCK TABLE pg_catalog.pg_settings IN ACCESS EXCLUSIVE MODE",
                            "gate": "SELECT 1 FROM cairn.instance_gate FOR UPDATE",
                            "insert": "LOCK TABLE cairn.catalogue_metadata IN SHARE MODE",
                            "immediate": "SELECT pg_catalog.pg_advisory_xact_lock(123, 456)",
                        }[wait_at]
                    )
                )
                with pytest.raises(MoveLoadError, match="^catalogue_in_use$"):
                    with _owner_transaction(database) as raw:
                        raw.execute("SET LOCAL lock_timeout = 0")
                        # The mutation that leaves lock_timeout at zero must
                        # fail quickly as a statement timeout instead.
                        raw.execute("SET LOCAL statement_timeout = '5s'")
                        move_load.load_source(raw, lease.holder, reader)
    _assert_untouched(database)


def test_baseline_preserves_a_finite_caller_lock_timeout(
    postgres_empty_database: PostgresDatabase,
) -> None:
    """Kills resetting the caller's finite bound inside the held runner."""
    with _owner_lease(postgres_empty_database) as lease:
        with _owner_transaction(postgres_empty_database) as raw:
            raw.execute("SET LOCAL lock_timeout = '2s'")
            move_load.create_baseline(raw, lease.holder, clock=lambda: f.NOW)
            assert raw.execute("SHOW lock_timeout").fetchone() == ("2s",)


@pytest.mark.parametrize("step", ["baseline", "load"])
@pytest.mark.parametrize(("initial", "expected_ms"), [("0", "60000"), ("2s", "2000")])
@pytest.mark.parametrize("cursors", [psycopg.Cursor, psycopg.RawCursor])
def test_a_dict_row_connection_is_bounded_then_refused(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    step: str,
    initial: str,
    expected_ms: str,
    cursors: type[psycopg.Cursor[Any]],
) -> None:
    """Kills reading the bound through the caller's row or cursor factory:
    a RawCursor takes $1 placeholders and would fail the bound's statement."""
    database = postgres_empty_database
    data = _design_source(tmp_path / "src")
    with _owner_lease(database) as lease, open_schema13(data) as reader:
        if step == "load":
            _baseline(database, lease)
        with _owner_transaction(database) as raw:
            raw.execute(
                sql.SQL("SET LOCAL lock_timeout TO {}").format(sql.Literal(initial))
            )
            raw.row_factory = dict_row
            raw.cursor_factory = cursors
            with pytest.raises(MoveLoadError) as refused:
                if step == "baseline":
                    move_load.create_baseline(raw, lease.holder)
                else:
                    move_load.load_source(raw, lease.holder, reader)
            assert raw.execute(
                "SELECT setting, unit FROM pg_catalog.pg_settings WHERE name = 'lock_timeout'"
            ).fetchone() == {"setting": expected_ms, "unit": "ms"}
            assert refused.value.code == "transaction_settings_invalid"


@pytest.mark.parametrize("step", ["baseline", "load"])
@pytest.mark.parametrize("initial", ["0", "2s"])
def test_the_lock_bound_precedes_the_first_holder_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, initial: str
) -> None:
    """Kills late installation or overwriting a finite caller timeout."""
    events: list[Any] = []
    effective_timeout = initial

    def execute(query: str, args: tuple[str]) -> None:
        nonlocal effective_timeout
        events.append((query, args))
        if effective_timeout == "0":
            (effective_timeout,) = args

    @contextmanager
    def cursor(_connection: Any, *, row_factory: Any) -> Iterator[SimpleNamespace]:
        events.append(row_factory)
        yield SimpleNamespace(execute=execute)

    def holder_query(_connection: Any, _holder: Any) -> None:
        events.append(("holder query", effective_timeout))
        raise LeaseError("data_unavailable")

    monkeypatch.setattr(move_load, "require_holder", holder_query)
    # The bound's cursor is Psycopg's own class, not one the connection makes.
    monkeypatch.setattr(psycopg, "Cursor", cursor)
    raw = cast(
        "move_load.Connection",
        SimpleNamespace(
            row_factory=tuple_row,
            pgconn=SimpleNamespace(transaction_status=pq.TransactionStatus.INTRANS),
        ),
    )
    holder = (1, "1/1", "0" * 20)
    data = _source(tmp_path / "src").path("c")
    with open_schema13(data) as reader:
        with pytest.raises(MoveLoadError, match="^lease_not_held$"):
            if step == "baseline":
                move_load.create_baseline(raw, holder)
            else:
                move_load.load_source(raw, holder, reader)
    assert events == [
        tuple_row,
        (
            "SELECT pg_catalog.set_config('lock_timeout', %s, true) "
            "WHERE pg_catalog.current_setting('lock_timeout') OPERATOR(pg_catalog.=) '0'",
            ("60s",),
        ),
        ("holder query", "60s" if initial == "0" else initial),
    ]


@pytest.mark.parametrize("step", ["baseline", "load"])
def test_a_step_requires_an_open_transaction_before_proving_the_holder(
    tmp_path: Path, step: str
) -> None:
    raw = cast(
        "move_load.Connection",
        SimpleNamespace(
            pgconn=SimpleNamespace(transaction_status=pq.TransactionStatus.IDLE)
        ),
    )
    holder = (1, "1/1", "0" * 20)
    data = _source(tmp_path / "src").path("c")
    with open_schema13(data) as reader:
        with pytest.raises(MoveLoadError, match="^transaction_required$"):
            if step == "baseline":
                move_load.create_baseline(raw, holder)
            else:
                move_load.load_source(raw, holder, reader)


@pytest.mark.parametrize("step", ["baseline", "load"])
def test_public_traceback_locals_keep_neither_connection_nor_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    raw = cast("move_load.Connection", SimpleNamespace(dsn="synthetic-dsn-canary"))
    holder = (1, "1/1", "0" * 20)
    data = _source(tmp_path / "src").path("c")

    def refuse(*args: Any) -> None:
        raise psycopg.OperationalError("synthetic-driver-canary")

    monkeypatch.setattr(move_load, "_create_baseline", refuse)
    monkeypatch.setattr(move_load, "_load", refuse)
    with open_schema13(data) as reader:
        reader = replace(
            reader, history=((13, "name", b"hash", "synthetic-row-canary"),)
        )
        with pytest.raises(MoveLoadError, match="^load_failed$") as refused:
            if step == "baseline":
                move_load.create_baseline(raw, holder)
            else:
                move_load.load_source(raw, holder, reader)
    error = refused.value
    trace = error.__traceback__
    while (
        trace is not None and trace.tb_frame.f_globals["__name__"] != move_load.__name__
    ):
        trace = trace.tb_next
    captured = traceback.TracebackException(
        type(error), error, trace, capture_locals=True
    )
    assert [frame.name for frame in captured.stack] == [
        "create_baseline" if step == "baseline" else "load_source",
        "_boundary",
    ]
    assert "-canary" not in "".join(captured.format())
    assert not {"connection", "source"} & (captured.stack[0].locals or {}).keys()


def test_neither_step_runs_while_its_caller_handles_an_exception(
    tmp_path: Path,
) -> None:
    data = _source(tmp_path / "src").path("c")
    with open_schema13(data) as reader:
        try:
            raise ValueError("the caller's own")
        except ValueError:
            for step in (
                lambda: move_load.load_source(None, (1, "1/1", "0" * 20), reader),  # type: ignore[arg-type]
                lambda: move_load.create_baseline(None, (1, "1/1", "0" * 20)),  # type: ignore[arg-type]
            ):
                with pytest.raises(MoveLoadError) as refused:
                    step()
                assert refused.value.code == "move_called_while_handling_error"
                assert refused.value.__context__ is None


# --- Diagnostics: names only, never a value (D8) ---------------------------------


def _canary() -> str:
    return "canary" + "".join(secrets.choice(string.ascii_lowercase) for _ in range(16))


def _server_log(pytestconfig: pytest.Config) -> str:
    docker = find_docker()
    assert not isinstance(docker, Unavailable)
    name = server_for(pytestconfig, "postgres_empty_database").address.name
    read = docker.run("logs", name)
    assert read.returncode == 0
    return str(read.stdout) + str(read.stderr)


_QUIET_LOGS = (
    ("log_error_verbosity", "terse"),
    ("log_min_error_statement", "panic"),
    ("log_statement", "none"),
    ("log_parameter_max_length", "0"),
    ("log_parameter_max_length_on_error", "0"),
)


def _set_database_settings(
    database: PostgresDatabase, settings: tuple[tuple[str, str], ...]
) -> None:
    with _superuser(database) as admin:
        for name, value in settings:
            admin.execute(
                sql.SQL("ALTER DATABASE {} SET {} = {}").format(
                    sql.Identifier(database.dbname),
                    sql.Identifier(name),
                    sql.Literal(value),
                )
            )


@pytest.fixture
def postgres_empty_database(
    postgres_empty_database: PostgresDatabase,
) -> PostgresDatabase:
    """Use the rehearsal's log settings for move tests only."""
    _set_database_settings(postgres_empty_database, _QUIET_LOGS)
    return postgres_empty_database


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("log_destination", "stderr, csvlog"),
        ("log_destination", "jsonlog"),
        ("log_error_verbosity", "default"),
        ("log_min_error_statement", "error"),
        ("log_statement", "all"),
        ("log_parameter_max_length", "-1"),
        ("log_parameter_max_length_on_error", "64"),
        ("log_min_duration_statement", "0"),
        ("log_min_duration_sample", "0"),
        ("log_transaction_sample_rate", "0.5"),
        ("debug_print_parse", "on"),
        ("debug_print_rewritten", "on"),
        ("debug_print_plan", "on"),
        ("auto_explain.log_min_duration", "0"),
        ("log_min_messages", "debug2"),
        ("log_min_messages", "debug1"),
        ("local_preload_libraries", "unknown_plugin"),
        ("local_preload_libraries.reset_val", "unknown_plugin"),
        ("log_destination", None),
        ("log_min_messages", None),
        ("log_min_duration_sample", None),
        ("log_statement_sample_rate", None),
        ("local_preload_libraries", None),
    ],
    ids=[
        "csv",
        "json",
        "detail",
        "error-statement",
        "statement",
        "bind",
        "error-bind",
        "slow",
        "sample",
        "transaction-sample",
        "parse",
        "rewrite",
        "plan",
        "auto-explain",
        "debug-parse",
        "debug-other",
        "local-unknown",
        "local-unknown-at-login",
        "missing-destination",
        "missing-log-level",
        "missing-sample-threshold",
        "missing-sample-rate",
        "missing-local-preload",
    ],
)
def test_each_unsafe_effective_log_setting_is_refused(
    name: str, value: str | None
) -> None:
    settings = dict(_QUIET_LOGS) | {
        "log_destination": "stderr",
        "log_min_duration_statement": "-1",
        "log_min_duration_sample": "-1",
        "log_statement_sample_rate": "1",
        "log_transaction_sample_rate": "0",
        "debug_print_parse": "off",
        "debug_print_rewritten": "off",
        "debug_print_plan": "off",
        "log_min_messages": "warning",
        "local_preload_libraries": "",
    }
    if value is None:
        settings["log_statement_sample_rate"] = "0"
        del settings[name]
    else:
        settings[name] = value

    def show_settings(_query: str, args: tuple[list[str]]) -> SimpleNamespace:
        (names,) = args
        return SimpleNamespace(
            fetchall=lambda: [
                (n, settings[n], settings.get(f"{n}.reset_val", settings[n]))
                for n in names
                if n in settings
            ]
        )

    raw = cast("move_load.Connection", SimpleNamespace(execute=show_settings))
    with pytest.raises(MoveLoadError, match="^server_logging_unsafe$"):
        move_load._check_logging(raw)


@pytest.mark.parametrize(
    ("name", "value"), [("log_statement", "all"), ("log_min_messages", "debug2")]
)
def test_an_unsafe_load_session_is_refused_before_the_first_insert(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: pytest.Config,
    name: str,
    value: str,
) -> None:
    """Kills skipping or delaying admission, including omitting the debug gate."""
    database = postgres_empty_database
    canary = _canary()
    data = _design_source(tmp_path / "src", body=canary)
    _set_database_settings(database, ((name, value),))
    before = _server_log(pytestconfig)
    attempted: list[str] = []
    original = move_load._insert_rows

    def observe(connection: Any, table: str, *args: Any) -> None:
        attempted.append(table)
        original(connection, table, *args)

    monkeypatch.setattr(move_load, "_insert_rows", observe)
    _refused_load(database, data, "server_logging_unsafe")
    assert attempted == []
    after = _server_log(pytestconfig)
    assert after.startswith(before)
    assert not canary_in(after[len(before) :], canary)


def test_load_inserts_bind_rows_even_with_a_client_cursor_factory(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: pytest.Config,
) -> None:
    """Kills taking the caller's ClientCursor for either source's inserts."""
    database = postgres_empty_database
    canary = _canary()
    data = _design_source(tmp_path / "src", body=canary)
    _set_database_settings(database, (("log_min_messages", "debug2"),))
    # Synthetic control: let debug Parse logging see both real INSERTs.
    monkeypatch.setattr(move_load, "_check_logging", lambda _connection: None)
    with _owner_lease(database) as lease:
        _baseline(database, lease)
        before = _server_log(pytestconfig)
        with open_schema13(data) as reader, _owner_transaction(database) as raw:
            raw.cursor_factory = psycopg.ClientCursor
            result = move_load.load_source(raw, lease.holder, reader)
            assert result.tables["facts"] == digest_rows(reader.rows("facts"))
            assert result.tables["attic_payloads"] == digest_rows(reader.attic_rows())
    after = _server_log(pytestconfig)
    assert after.startswith(before)
    added = after[len(before) :]
    for table in ("facts", "attic_payloads"):
        assert any(
            "parse " in line
            and f'INSERT INTO "cairn"."{table}"' in line
            and "VALUES ($1," in line
            for line in added.splitlines()
        )
    assert not canary_in(added, canary)


def test_the_load_is_admitted_without_an_admission_schema(
    tmp_path: Path, postgres_empty_database: PostgresDatabase
) -> None:
    """Kills requiring a database administrator to install the reader."""
    database = postgres_empty_database
    data = _design_source(tmp_path / "src")
    with _owner_lease(database) as lease:
        _baseline(database, lease)
        with open_schema13(data) as reader, _owner_transaction(database) as raw:
            assert raw.execute(
                "SELECT pg_catalog.to_regnamespace('cairn_move_admission')"
            ).fetchone() == (None,)
            result = move_load.load_source(raw, lease.holder, reader)
            assert result.tables["facts"] == digest_rows(reader.rows("facts"))


def test_a_mistyped_string_cannot_reach_a_numeric_input_error(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: pytest.Config,
) -> None:
    """Kills adapting strings with the unknown type OID in an insert."""
    data = _design_source(tmp_path / "src")
    canary = _canary()
    original = move_load._insert_rows

    def mistyped(
        connection: Any, table: str, columns: Any, statement: Any, rows: Any
    ) -> None:
        if table == "catalogue_metadata":
            at = columns.index("singleton")
            rows = (row[:at] + (canary,) + row[at + 1 :] for row in rows)
        original(connection, table, columns, statement, rows)

    monkeypatch.setattr(move_load, "_insert_rows", mistyped)
    before = _server_log(pytestconfig)
    _refused_load(
        postgres_empty_database, data, "load_failed", table="catalogue_metadata"
    )
    after = _server_log(pytestconfig)
    assert after.startswith(before)
    assert not canary_in(after[len(before) :], canary)


def test_a_successful_load_does_not_log_row_contents(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    pytestconfig: pytest.Config,
) -> None:
    database = postgres_empty_database
    canary = _canary()
    data = _design_source(tmp_path / "src", body=canary)
    # A duration-only log and a sample threshold with a zero rate are safe.
    _set_database_settings(
        database,
        (
            ("log_duration", "on"),
            ("log_min_duration_sample", "0"),
            ("log_statement_sample_rate", "0"),
            ("log_lock_waits", "on"),
            ("log_temp_files", "0"),
        ),
    )
    before = _server_log(pytestconfig)
    result = _move(database, data)
    with open_schema13(data) as reader:
        assert result.tables["facts"] == digest_rows(reader.rows("facts"))
    after = _server_log(pytestconfig)
    assert after.startswith(before)
    added = after[len(before) :]
    assert "duration:" in added
    assert not canary_in(added, canary)


@pytest.mark.parametrize("quiet", [True, False], ids=["terse", "default-control"])
def test_a_refused_row_is_named_by_table_and_constraint_only(
    tmp_path: Path,
    postgres_empty_database: PostgresDatabase,
    pytestconfig: pytest.Config,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    quiet: bool,
) -> None:
    """A CHECK refusal on a canary value: the refusal names the table and
    the constraint, and neither it nor stdout and stderr carry the value.
    With the plan's logging settings on the database the server log does
    not either. The default-settings control deliberately bypasses only
    admission to prove that the log probe would see that DETAIL."""
    data = _design_source(tmp_path / "src")
    canary = _canary()
    with closing(sqlite3.connect(data / ATTIC_FILENAME)) as attic, attic:
        attic.execute(
            "UPDATE payloads SET payload = ?, digest = X'00' WHERE id = 1",
            (canary.encode(),),
        )
    if not quiet:
        with _superuser(postgres_empty_database) as admin:
            admin.execute(
                sql.SQL("ALTER DATABASE {} RESET ALL").format(
                    sql.Identifier(postgres_empty_database.dbname)
                )
            )
        monkeypatch.setattr(move_load, "_check_logging", lambda _connection: None)
    before = _server_log(pytestconfig)
    capfd.readouterr()
    refused = _refused_load(
        postgres_empty_database,
        data,
        "load_row_refused",
        table="attic_payloads",
        constraint="ck_attic_payloads_digest",
    )
    out, err = capfd.readouterr()
    assert not canary_in(out + err + str(refused) + repr(refused), canary)
    added = ""
    for _ in range(50):
        now = _server_log(pytestconfig)
        assert now.startswith(before)
        added = now[len(before) :]
        if "ck_attic_payloads_digest" in added and (quiet or canary_in(added, canary)):
            break
        time.sleep(0.1)
    assert "ck_attic_payloads_digest" in added
    assert canary_in(added, canary) is not quiet


# --- S2: a production-sized load, row-wise and with COPY ----------------------------

S2_ASSERTIONS = 400
S2_FACTS_PER_ASSERTION = 10
S2_SESSIONS = 40
# The plan's rule: the load moves to COPY only if row-wise exceeds a minute.
S2_ROW_WISE_LIMIT_S = 60.0


def _production_sized_source(root: Path) -> Path:
    """About 4,000 facts, written by Cairn's own code: committed sessions
    with their observations, assertions of ten facts each, and one payload
    in four of them delivered to the Attic, binary and long-word ones
    among them."""
    source = Catalogue("sqlite", root)
    catalogue_rows.enter(source)
    try:
        service, _, _ = sv._seed(source)
        for _ in range(S2_SESSIONS):
            sid, turn, attempt = uuid4(), uuid4(), uuid4()
            sv._call(
                service, "open", api.OpenSession(sv.SCOPE, sid, Classification.INTERNAL)
            )
            sv._call(service, "begin", api.BeginTurn(sv.SCOPE, sid, turn, attempt))
            sv._call(
                service,
                "prepare",
                api.PrepareTurn(
                    sv.SCOPE,
                    sid,
                    turn,
                    attempt,
                    "A session's response",
                    (
                        api.DurableObservation(f"Session {sid} first observation"),
                        api.DurableObservation(f"Session {sid} second observation"),
                    ),
                ),
            )
            sv._call(service, "commit", api.CommitTurn(sv.SCOPE, sid, turn))
        for number in range(S2_ASSERTIONS):
            payload = None
            if number % 4 == 0:
                payload = (
                    bytes([number % 256, 0xFF, 0x00]) * 300
                    if number % 3 == 0
                    else b"w" * 4096
                    if number % 3 == 1
                    else f"exact evidence {number} ".encode() * 40
                )
            service._authority.ingest(
                sv.ACTOR,
                IngestAssertion(
                    sv.SCOPE,
                    Classification.INTERNAL,
                    SourceType.AGENT_CLAIM,
                    tuple(
                        FactDraft(
                            f"Fact {fact} of assertion {number}: the build on "
                            "the integration branch passed its checks again",
                            None,
                            None,
                        )
                        for fact in range(S2_FACTS_PER_ASSERTION)
                    ),
                    metadata='{"run":"' + str(number) + '"}',
                    evidence_payload=payload,
                ),
                idempotency_key=uuid4(),
                correlation_id=uuid4(),
            )
        data = source.path("c")
        transactions = CatalogueTransactions(
            source.store("c"),
            writer_gate=threading.Lock(),
            clock=lambda: f.NOW,
            uuid_factory=uuid4,
        )
        attic = SqliteAttic(data)
        while deliver_evidence_outbox(
            transactions, attic, clock=lambda: f.NOW
        ).remaining:
            pass
    finally:
        catalogue_rows.leave(source)
        source.close()
    return data


def _copy_rows(
    connection: psycopg.Connection[Any],
    table: str,
    columns: tuple[str, ...],
    statement: Any,
    rows: Any,
) -> None:
    """S2's alternative to the row-wise insert: COPY, which writes an
    identity column's value as given."""
    with connection.cursor() as cursor:
        with cursor.copy(
            sql.SQL("COPY {} ({}) FROM STDIN").format(
                sql.Identifier("cairn", table),
                sql.SQL(", ").join(map(sql.Identifier, columns)),
            )
        ) as copy:
            for row in rows:
                copy.write_row(row)


def _timed_load(
    database: PostgresDatabase, data: Path
) -> tuple[float, move_load.MoveLoadResult]:
    with _owner_lease(database) as lease:
        _baseline(database, lease)
        with open_schema13(data) as reader:
            with _owner_transaction(database) as raw:
                started = time.monotonic()
                result = move_load.load_source(raw, lease.holder, reader)
                elapsed = time.monotonic() - started
    return elapsed, result


def test_s2_a_production_sized_load_row_wise_and_with_copy(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 (plan section 5): one synthetic production-sized set loaded row-wise, as
    the library does, and with COPY through the same seam, each timed from
    the load's first statement to the end of its digest check. Both must
    agree, and row-wise must stay under the plan's minute."""
    built = time.monotonic()
    data = _production_sized_source(tmp_path / "src")
    built = time.monotonic() - built
    server = server_for(pytestconfig, "postgres_empty_database")
    timings: dict[str, float] = {}
    results: dict[str, move_load.MoveLoadResult] = {}
    for method in ("row-wise", "copy"):
        name = server.create_empty_database(EmptyDatabase())
        try:
            with monkeypatch.context() as patched:
                if method == "copy":
                    patched.setattr(move_load, "_insert_rows", _copy_rows)
                database = server.database(name)
                _set_database_settings(database, _QUIET_LOGS)
                timings[method], results[method] = _timed_load(database, data)
        finally:
            server.drop_database(name)
    assert results["copy"] == results["row-wise"]
    counts = {name: d.row_count for name, d in results["row-wise"].tables.items()}
    assert counts["facts"] >= 4000
    assert counts["attic_payloads"] == S2_ASSERTIONS // 4
    with psycopg.connect(server.public().conninfo().reveal()) as admin:
        versions = admin.execute(
            "SELECT pg_catalog.current_setting('server_version'), "
            "(SELECT default_version FROM pg_catalog.pg_available_extensions "
            " WHERE name = 'vector')"
        ).fetchone()
    print(
        f"\nS2 rows={sum(counts.values())} facts={counts['facts']} "
        f"audit_events={counts['audit_events']} "
        f"sessions={counts['memory_sessions']} "
        f"attic_payloads={counts['attic_payloads']} build_s={built:.2f} "
        f"row_wise_s={timings['row-wise']:.3f} copy_s={timings['copy']:.3f} "
        f"server={versions} psycopg={psycopg.__version__} "
        f"libpq={psycopg.pq.version()}"
    )
    assert timings["row-wise"] < S2_ROW_WISE_LIMIT_S
