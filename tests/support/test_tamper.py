"""The tamper fixture, proven before any test relies on it (plan slice 3,
PR E, Step 2).

**The modes,** on both backends: each performs its write; the same
statement without the bypass is refused, and the block records by what; a
block whose writes did not need its mode fails when it closes; and the
verifier reports the failure the write was made for, not one of the
schema.

**The forged validated flag.** ``unchecked`` drops a CHECK, writes the row
it refuses, adds the constraint back from the baseline's own text as ``NOT
VALID`` and sets ``convalidated`` in ``pg_constraint`` directly. These
tests show, for every CHECK of the baseline, that the definition digest is
afterwards the pinned one and the verifier's state flags hold; and, for a
violating row, that ``cairn_app`` reads it and the verifier's logical
checks, not its engine checks, are what report it.
"""

from __future__ import annotations

import sqlite3
import traceback
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import psycopg
import pytest

from cairn.catalogue import postgres_verifier
from cairn.catalogue.pg_definition import definition_digest
from cairn.catalogue.pg_migration import initialise_instance
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.verification import VerificationError, verify_store
from support import tamper
from support.catalogue_fixture import Catalogue
from support.pg_catalogue import Leases
from support.postgres import PostgresDatabase
from support.test_catalogue_fixture import _populate

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)
ZEROS = bytes(32)

# What a statement raises when a control of the database refuses it.
REFUSED = (sqlite3.IntegrityError, psycopg.Error)
# The codes that say the schema itself is not the packaged one.
SCHEMA_CODES = {"catalogue_schema_invalid", "postgres_integrity_failed"}

_MUTATE_EVENT = "UPDATE audit_events SET action_code = ? WHERE chain_kind = 'instance'"
_DANGLING = (
    "INSERT INTO audit_scope_index (chain_kind, chain_identity, sequence, "
    "role, ordinal) VALUES ('realm', 'local', 88, 'source', -1)"
)
_DROP_SCOPE = "DELETE FROM audit_scope_index WHERE chain_kind = 'realm'"
_BAD_REALM = "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)"
_DROP_INDEX = {
    "sqlite": "DROP INDEX ix_audit_events_recorded_at",
    "postgres": "DROP INDEX cairn.ix_audit_events_recorded_at",
}


def _pinned() -> str:
    return postgres_verifier._packaged().digest


def _seeded(catalogue: Catalogue) -> None:
    catalogue.create("main", INSTANCE_ID, NOW)
    _populate(catalogue, "main")
    assert catalogue.verify("main", INSTANCE_ID).event_count == 2


def _code(catalogue: Catalogue) -> str:
    with pytest.raises(VerificationError) as caught:
        catalogue.verify("main", INSTANCE_ID)
    return caught.value.code


def _count(catalogue: Catalogue, sql: str) -> int:
    with catalogue.tamper("main") as connection:
        return int(connection.execute(sql).fetchone()[0])


def test_ordinary_makes_a_legal_write_with_nothing_to_prove(
    catalogue: Catalogue,
) -> None:
    _seeded(catalogue)
    with catalogue.tamper("main") as connection:
        assert connection.backend == catalogue.backend
        assert connection.execute(_DROP_SCOPE).rowcount > 0
        assert connection.refusals == []
    assert _code(catalogue) == "scope_index_invalid"


@pytest.mark.parametrize(
    ("statement", "parameters"),
    [(_MUTATE_EVENT, ("forged",)), (_DANGLING, ()), (_BAD_REALM, ("Bad_Realm", "x"))],
    ids=["trigger", "foreign-key", "check"],
)
def test_ordinary_has_every_control_in_force(
    catalogue: Catalogue, statement: str, parameters: tuple[str, ...]
) -> None:
    """SQLite's included: a raw connection there has foreign keys off
    unless they are turned on."""
    _seeded(catalogue)
    with pytest.raises(REFUSED), catalogue.tamper("main") as connection:
        connection.execute(statement, parameters)
    assert catalogue.verify("main", INSTANCE_ID).event_count == 2


def test_a_block_that_raises_leaves_nothing(catalogue: Catalogue) -> None:
    """A block is one transaction on both backends."""
    _seeded(catalogue)
    with pytest.raises(RuntimeError), catalogue.tamper("main") as connection:
        connection.execute(_DROP_SCOPE)
        raise RuntimeError
    assert catalogue.verify("main", INSTANCE_ID).event_count == 2


def test_a_block_in_the_wrong_mode_leaves_nothing(catalogue: Catalogue) -> None:
    """Its rules are judged before the commit: a test that caught the
    ``WrongMode`` would find the catalogue as it was."""
    _seeded(catalogue)
    with pytest.raises(tamper.WrongMode), catalogue.tamper("main", "data") as c:
        c.execute(_DROP_SCOPE)
    assert catalogue.verify("main", INSTANCE_ID).event_count == 2


def test_a_definition_changed_outside_schema_fails_the_block(
    catalogue: Catalogue,
) -> None:
    """A refused write beside it is no excuse: ``data`` leaves every
    definition as it was."""
    _seeded(catalogue)
    index = {
        "sqlite": "CREATE INDEX ix_probe ON audit_events (action_code)",
        "postgres": "CREATE INDEX ix_probe ON cairn.audit_events (action_code)",
    }[catalogue.backend]
    with (
        pytest.raises(tamper.WrongMode, match="changed the definition"),
        catalogue.tamper("main", "data") as connection,
    ):
        connection.execute(_MUTATE_EVENT, ("forged",))
        connection.execute(index)
    assert catalogue.verify("main", INSTANCE_ID).event_count == 2


_PRINCIPAL = "11111111-2222-4333-8444-555555555555"
_OPERATION = (
    "INSERT INTO memory_session_operations (mutation_id, principal_id, "
    "operation, idempotency_key, command_digest, recorded_at) "
    "VALUES (?, ?, 'session-open', ?, ?, ?)"
)


def _principal(catalogue: Catalogue) -> None:
    with catalogue.tamper("main") as connection:
        connection.execute(
            "INSERT INTO principals (principal_id, kind, label, created_at) "
            "VALUES (?, 'human', 'probe', ?)",
            (_PRINCIPAL, "2026-08-05T12:00:00.000000Z"),
        )


def _dangling_operation() -> tuple[object, ...]:
    """A session operation whose two keys, both deferred to the commit,
    name no idempotency record."""
    return (
        "22222222-3333-4444-8555-666666666666",
        _PRINCIPAL,
        "33333333-4444-4555-8666-777777777777",
        ZEROS,
        "2026-08-05T12:00:00.000000Z",
    )


@pytest.mark.sqlite_only
def test_replacing_a_dangling_row_by_another_for_the_same_parent_is_a_refusal(
    catalogue: Catalogue,
) -> None:
    """The missing parent is the same before and after,
    the child row is another (on SQLite told apart by its ``rowid``)."""
    _seeded(catalogue)
    with catalogue.tamper("main", "data") as connection:
        connection.execute(_DANGLING)
        connection.execute(
            "INSERT INTO audit_scope_index (chain_kind, chain_identity, sequence, "
            "role, ordinal) VALUES ('realm', 'local', 88, 'requested', -1)"
        )
    with catalogue.tamper("main", "data") as connection:
        connection.execute("DELETE FROM audit_scope_index WHERE role = 'source'")
        connection.execute(
            "INSERT INTO audit_scope_index (chain_kind, chain_identity, sequence, "
            "role, ordinal) VALUES ('realm', 'local', 88, 'target', -1)"
        )
    assert connection.refusals[-1] == "foreign_key"


def test_updating_a_column_outside_the_key_of_a_dangling_row_is_no_refusal(
    catalogue: Catalogue,
) -> None:
    """A normal session may update that column of a row
    already dangling, so the block is in the wrong mode."""
    _seeded(catalogue)
    with catalogue.tamper("main", "data") as connection:
        connection.execute(_DANGLING)
    with (
        pytest.raises(tamper.WrongMode),
        catalogue.tamper("main", "data") as connection,
    ):
        connection.execute(
            "UPDATE audit_scope_index SET role = 'target' WHERE sequence = 88"
        )


@pytest.mark.sqlite_only
def test_a_key_that_is_not_utf8_does_not_stop_the_scan(catalogue: Catalogue) -> None:
    """SQLite takes the octet 0xff in a text key, and
    the scan of dangling references reads its octets, not its characters."""
    _seeded(catalogue)
    _principal(catalogue)
    with catalogue.tamper("main", "data") as connection:
        connection.execute(
            "INSERT INTO memory_session_operations (mutation_id, principal_id, "
            "operation, idempotency_key, command_digest, recorded_at) "
            "VALUES (CAST(x'ff' AS TEXT) || 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', ?, 'session-open', ?, ?, ?)",
            _dangling_operation()[1:],
        )
    assert connection.refusals[-1] == "foreign_key"


def test_a_reference_deferred_to_the_commit_is_judged_when_the_block_closes(
    catalogue: Catalogue,
) -> None:
    """The statement itself is accepted and the key is checked
    only at the commit, which a trial never reaches."""
    _seeded(catalogue)
    _principal(catalogue)
    with catalogue.tamper("main", "data") as connection:
        connection.execute(_OPERATION, _dangling_operation())
    assert connection.refusals == ["", "foreign_key"]
    assert _code(catalogue) == "foreign_key_failed"


def test_a_reference_that_dangles_in_the_block_and_is_repaired_is_no_refusal(
    catalogue: Catalogue,
) -> None:
    """The check is of the block's end, so a deferred reference written
    dangling and removed again is no foreign-key violation."""
    _seeded(catalogue)
    _principal(catalogue)
    with catalogue.tamper("main", "data") as connection:
        connection.execute(_OPERATION, _dangling_operation())
        connection.execute(
            "DELETE FROM memory_session_operations WHERE mutation_id = ?",
            (_dangling_operation()[0],),
        )
    # The row's removal is refused by its immutability trigger, which is
    # what the block proves; the reference it left dangling for a moment
    # is not one.
    assert "foreign_key" not in connection.refusals
    assert catalogue.verify("main", INSTANCE_ID).event_count == 2


def test_moving_a_dangling_reference_to_another_missing_parent_is_a_refusal(
    catalogue: Catalogue,
) -> None:
    """The inverse case: the same row dangles before and after, at a
    different key, which a normal session would be refused at the commit."""
    _seeded(catalogue)
    _principal(catalogue)
    with catalogue.tamper("main", "data") as connection:
        connection.execute(_OPERATION, _dangling_operation())
    with catalogue.tamper("main", "data") as connection:
        connection.execute(
            "UPDATE memory_session_operations SET idempotency_key = ?",
            ("44444444-5555-4666-8777-888888888888",),
        )
    assert connection.refusals[-1] == "foreign_key"


def test_an_ordinary_block_is_refused_a_reference_deferred_to_its_commit(
    catalogue: Catalogue,
) -> None:
    _seeded(catalogue)
    _principal(catalogue)
    with pytest.raises(REFUSED), catalogue.tamper("main") as connection:
        connection.execute(_OPERATION, _dangling_operation())
    assert catalogue.verify("main", INSTANCE_ID).event_count == 2


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_trial_leaves_a_sequence_where_it_was(catalogue: Catalogue) -> None:
    """A rollback leaves a sequence advanced; the trial sets it back, so
    the write takes the value it would have taken alone."""
    _seeded(catalogue)
    position = "SELECT last_value, is_called FROM cairn.projection_outbox_sequence_seq"
    with catalogue.tamper("main", "data") as connection:
        before = connection.execute(position).fetchone()
        connection.execute(_MUTATE_EVENT, ("forged",))
        (value,) = connection.execute(
            "SELECT pg_catalog.nextval('cairn.projection_outbox_sequence_seq')"
        ).fetchone()
        assert connection.execute(position).fetchone() == (value, True)
    assert value == (before[0] + 1 if before[1] else before[0])


_POSITION = "SELECT last_value, is_called FROM cairn.projection_outbox_sequence_seq"


def _position(catalogue: Catalogue) -> Any:
    """Where the sequence stands, read by a block that has a refused write
    (the trial puts back what it drew, so the read is of what the block
    left)."""
    with catalogue.tamper("main", "data") as connection:
        connection.execute(_MUTATE_EVENT, ("probe",))
        return connection.execute(_POSITION).fetchone()


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_rejected_block_leaves_a_sequence_where_it_was(catalogue: Catalogue) -> None:
    """A block that only draws from a sequence is in the wrong
    mode, and its draw must not outlive the rollback."""
    _seeded(catalogue)
    first = _position(catalogue)
    with pytest.raises(tamper.WrongMode), catalogue.tamper("main", "data") as c:
        c.execute("SELECT pg_catalog.nextval('cairn.projection_outbox_sequence_seq')")
    assert _position(catalogue) == first


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_schema_block_may_rename_a_sequence_and_go_on(catalogue: Catalogue) -> None:
    """The trial of the next statement finds the sequence by the name it has
    then; the rollback of a block that fails puts the
    sequence back under its old name."""
    _seeded(catalogue)
    with pytest.raises(RuntimeError), catalogue.tamper("main", "schema") as c:
        c.execute(
            "ALTER SEQUENCE cairn.projection_outbox_sequence_seq "
            "RENAME TO projection_outbox_sequence_seq2"
        )
        c.execute("CREATE INDEX ix_probe ON cairn.audit_events (action_code)")
        raise RuntimeError
    _position(catalogue)


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_sequence_with_a_quoted_name_is_set_back_by_its_oid(
    catalogue: Catalogue,
) -> None:
    """``regclass`` folds the name ``"ProjectionProbe"`` to
    lower case, so a restore by name misses the sequence."""
    _seeded(catalogue)
    with pytest.raises(RuntimeError), catalogue.tamper("main", "schema") as c:
        c.execute(
            "ALTER SEQUENCE cairn.projection_outbox_sequence_seq "
            'RENAME TO "ProjectionProbe"'
        )
        standing = c._positions()  # type: ignore[attr-defined]
        c.execute("SELECT pg_catalog.nextval('cairn.\"ProjectionProbe\"')")
        assert c._positions() != standing  # type: ignore[attr-defined]
        c._restore(standing)  # type: ignore[attr-defined]
        assert c._positions() == standing  # type: ignore[attr-defined]
        raise RuntimeError


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_setting_back_a_sequence_that_no_longer_exists_is_skipped(
    catalogue: Catalogue,
) -> None:
    """The security review's nit: the guard must hold when the statement is
    bound, not only when it is evaluated."""
    _seeded(catalogue)
    with catalogue.tamper("main", "data") as connection:
        connection.execute(_MUTATE_EVENT, ("forged",))
        connection._restore([(0, 1, True)])  # type: ignore[attr-defined]


def test_unchecked_takes_its_drop_with_a_write_that_fails(
    catalogue: Catalogue,
) -> None:
    """Both reviews' case: a row that breaks the named CHECK and another.
    The named one is what the trial reports first, so the bypass runs, and
    the other refuses the write. The test catches the error inside the
    block, as a careless one might: the block commits, and the named CHECK
    is there and in force."""
    _seeded(catalogue)
    # Each backend reports the first CHECK it evaluates: SQLite in the
    # order of the definition, PostgreSQL in the order of the names.
    named = {"sqlite": "ck_realms_realm_id", "postgres": "ck_realms_created_at"}[
        catalogue.backend
    ]
    with catalogue.tamper(
        "main", "unchecked", table="realms", constraint=named
    ) as connection:
        with pytest.raises(REFUSED):
            connection.execute(_BAD_REALM, ("Bad_Realm", "no time at all"))
        assert connection.refusals == [f"check:{named}"]
        connection.execute(
            _BAD_REALM,
            {
                "sqlite": ("Worse_Realm", "2026-08-05T12:00:00.000000Z"),
                "postgres": ("fine", "no time at all"),
            }[catalogue.backend],
        )
    assert _count(catalogue, "SELECT count(*) FROM realms") == 2
    with pytest.raises(REFUSED), catalogue.tamper("main") as connection:
        connection.execute(_BAD_REALM, ("Bad_Realm", "no time at all"))
    if catalogue.backend == "postgres":
        with tamper.connect(catalogue.database("main").conninfo()) as connection:
            assert definition_digest(connection) == _pinned()


def test_data_rewrites_an_immutable_row_and_leaves_the_definition(
    catalogue: Catalogue,
) -> None:
    _seeded(catalogue)
    with catalogue.tamper("main", "data") as connection:
        assert connection.execute(_MUTATE_EVENT, ("forged",)).rowcount == 1
        assert [bool(refusal) for refusal in connection.refusals] == [True]
        assert not connection.refusals[0].startswith(("check:", "foreign_key"))
        assert connection.refusals[0] != "privilege"
    # Not a schema code: every trigger is back, or was never away.
    assert _code(catalogue) == "audit_projection_invalid"
    # And in force again.
    with pytest.raises(REFUSED), catalogue.tamper("main") as connection:
        connection.execute(_MUTATE_EVENT, ("again",))


def test_data_writes_a_dangling_reference_the_verifier_calls_by_its_name(
    catalogue: Catalogue,
) -> None:
    _seeded(catalogue)
    with catalogue.tamper("main", "data") as connection:
        connection.execute(_DANGLING)
    # PostgreSQL's reference is immediate: the statement itself is refused.
    # SQLite's is judged when the block closes.
    assert connection.refusals[-1] == "foreign_key"
    assert _code(catalogue) == "foreign_key_failed"


def test_data_reads_what_it_has_written_and_writes_what_it_read(
    catalogue: Catalogue,
) -> None:
    """A test that reads a row, computes and writes back: the read is a
    statement like any other, refused by nothing."""
    _seeded(catalogue)
    with catalogue.tamper("main", "data") as connection:
        connection.execute(
            "UPDATE audit_events SET event_hash = ? WHERE chain_kind = 'instance'",
            (ZEROS,),
        )
        (read,) = connection.execute(
            "SELECT event_hash FROM audit_events WHERE chain_kind = 'instance'"
        ).fetchall()
        assert bytes(read[0]) == ZEROS
        assert [bool(refusal) for refusal in connection.refusals] == [True, False]
    assert _code(catalogue) not in SCHEMA_CODES


@pytest.mark.parametrize("mode", ["data", "schema"])
def test_a_block_whose_writes_are_legal_is_in_the_wrong_mode(
    catalogue: Catalogue, mode: tamper.Mode
) -> None:
    _seeded(catalogue)
    with pytest.raises(tamper.WrongMode), catalogue.tamper("main", mode) as connection:
        connection.execute(_DROP_SCOPE)


def test_unchecked_defeats_the_named_check_and_nothing_else(
    catalogue: Catalogue,
) -> None:
    _seeded(catalogue)
    arguments = {"table": "realms", "constraint": "ck_realms_realm_id"}
    created = "2026-08-05T12:00:00.000000Z"
    with catalogue.tamper("main", "unchecked", **arguments) as connection:
        connection.execute(_BAD_REALM, ("Bad_Realm", created))
        assert connection.refusals == ["check:ck_realms_realm_id"]
    assert _count(catalogue, "SELECT count(*) FROM realms") == 2
    # The check holds again for the next writer.
    with pytest.raises(REFUSED), catalogue.tamper("main") as connection:
        connection.execute(_BAD_REALM, ("Worse_Realm", created))
    # Another CHECK of the same table is not defeated.
    with (
        pytest.raises(REFUSED),
        catalogue.tamper("main", "unchecked", **arguments) as connection,
    ):
        connection.execute(_BAD_REALM, ("fine", "no time at all"))
    # Nor is a trigger.
    with (
        pytest.raises(REFUSED),
        catalogue.tamper("main", "unchecked", **arguments) as connection,
    ):
        connection.execute(_MUTATE_EVENT, ("forged",))
    # A block in which the named check refused nothing is in the wrong mode.
    with (
        pytest.raises(tamper.WrongMode),
        catalogue.tamper("main", "unchecked", **arguments) as connection,
    ):
        connection.execute(_BAD_REALM, ("fine", created))
    if catalogue.backend == "postgres":
        with tamper.connect(catalogue.database("main").conninfo()) as connection:
            assert definition_digest(connection) == _pinned()
            assert connection.execute(
                "SELECT count(*) FROM pg_catalog.pg_constraint WHERE NOT convalidated"
            ).fetchone() == (0,)
    # What the verifier reports is no failure of the schema.
    try:
        catalogue.verify("main", INSTANCE_ID)
    except VerificationError as error:
        assert error.code not in SCHEMA_CODES


def test_unchecked_names_a_check_of_the_baseline(catalogue: Catalogue) -> None:
    _seeded(catalogue)
    with pytest.raises(ValueError):
        catalogue.tamper("main", "unchecked", table="realms")
    with pytest.raises(ValueError):
        catalogue.tamper("main", "data", table="realms", constraint="ck_x")
    if catalogue.backend == "postgres":
        with (
            pytest.raises(KeyError),
            catalogue.tamper("main", "unchecked", table="realms", constraint="ck_none"),
        ):
            pass


def test_schema_changes_the_definition_the_application_cannot(
    catalogue: Catalogue,
) -> None:
    _seeded(catalogue)
    with catalogue.tamper("main", "schema") as connection:
        connection.execute(_DROP_INDEX[connection.backend])
    assert connection.refusals == [
        "definition_changed" if catalogue.backend == "sqlite" else "privilege"
    ]
    assert _code(catalogue) == "catalogue_schema_invalid"


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_value_must_be_of_its_parameters_kind(catalogue: Catalogue) -> None:
    """The server would read a ``str`` sent for a ``bytea`` parameter as a
    ``bytea`` literal, and store other octets than the test wrote."""
    _seeded(catalogue)
    by_hash = "SELECT count(*) FROM audit_heads WHERE last_hash = ?"
    by_body = "SELECT count(*) FROM facts WHERE body = ?"
    by_kind = "SELECT count(*) FROM audit_heads WHERE chain_kind = ?"
    with catalogue.tamper("main") as connection:
        assert connection.execute(by_hash, (ZEROS,)).fetchone() is not None
        assert connection.execute(by_body, (tamper.utf8("x"),)).fetchone() == (0,)
        assert connection.execute(by_kind, ("realm",)).fetchone() == (1,)
        assert connection.execute(by_kind, (None,)).fetchone() == (0,)
        assert connection.execute(by_hash, (memoryview(ZEROS),)).fetchone() is not None
        for statement, value in (
            (by_hash, "00"),
            (by_body, "x"),
            (by_kind, b"realm"),
            (by_kind, bytearray(b"realm")),
            (by_kind, memoryview(b"realm")),
            (by_kind, tamper.utf8("realm")),
        ):
            with pytest.raises(TypeError):
                connection.execute(statement, (value,))
        with pytest.raises(TypeError):
            connection.execute(by_kind, ())


def test_utf8_text_is_text_on_both_backends(catalogue: Catalogue) -> None:
    _seeded(catalogue)
    with catalogue.tamper("main") as connection:
        assert connection.execute(
            "SELECT count(*) FROM facts WHERE body = ?", (tamper.utf8("x"),)
        ).fetchone() == (0,)
    assert tamper.text_of(b"caf\xc3\xa9") == tamper.text_of("café") == "café"


def test_the_baseline_text_of_every_check_is_found() -> None:
    assert len(tamper.baseline_checks()) == 172


@pytest.mark.postgres
def test_every_check_forged_back_leaves_the_pinned_digest_and_sound_flags(
    postgres_database: PostgresDatabase, postgres_leases: Leases
) -> None:
    """Each CHECK is dropped and added back unvalidated from the baseline's
    text with its flag forged. The digest is the pinned one, no constraint
    is left unvalidated, and the state flags hold for cairn_app."""
    initialise_instance(postgres_database.owner.login(), INSTANCE_ID, NOW)
    with tamper.connect(postgres_database.conninfo()) as connection:
        for table, name in sorted(tamper.baseline_checks()):
            tamper.drop_check(connection, table, name)
            tamper.forge(connection, table, name)
    with tamper.connect(postgres_database.conninfo()) as connection:
        assert definition_digest(connection) == _pinned()
        unvalidated = connection.execute(
            "SELECT count(*) FROM pg_catalog.pg_constraint WHERE NOT convalidated"
        ).fetchone()
        assert unvalidated == (0,)
    store = PostgresStore(
        postgres_database.app.login(),
        lease=postgres_leases.lease(postgres_database.app.login()),
    )
    try:
        assert verify_store(store, INSTANCE_ID).event_count == 0
    finally:
        store.close()


@pytest.mark.postgres
def test_a_row_written_past_a_forged_check_is_read_and_reported_logically(
    postgres_database: PostgresDatabase, postgres_leases: Leases
) -> None:
    """The violating row is there for cairn_app's own reads: the planner
    does not conclude from the validated constraint that no such row
    exists. The engine checks pass, and the logical check of the catalogue
    format is what refuses the catalogue."""
    initialise_instance(postgres_database.owner.login(), INSTANCE_ID, NOW)
    with tamper.connect(postgres_database.conninfo()) as connection:
        connection.execute("SET LOCAL session_replication_role = replica")
        connection.execute(
            "ALTER TABLE cairn.catalogue_metadata "
            "DROP CONSTRAINT ck_catalogue_metadata_format"
        )
        connection.execute("UPDATE cairn.catalogue_metadata SET format = 'forged'")
        connection.execute(
            "ALTER TABLE cairn.catalogue_metadata ADD CONSTRAINT "
            "ck_catalogue_metadata_format "
            + tamper.baseline_checks()[
                "catalogue_metadata", "ck_catalogue_metadata_format"
            ]
            + " NOT VALID"
        )
        forged = connection.execute(
            "UPDATE pg_catalog.pg_constraint SET convalidated = true "
            "WHERE conname = 'ck_catalogue_metadata_format'"
        )
        assert forged.rowcount == 1
    store = PostgresStore(
        postgres_database.app.login(),
        lease=postgres_leases.lease(postgres_database.app.login()),
    )
    try:
        with store.read() as connection:
            rows = connection.execute(
                "SELECT format, instance_id, created_at FROM catalogue_metadata"
            ).fetchall()
        assert [row[0] for row in rows] == ["forged"]
        with postgres_verifier._engine_transaction(store) as raw:
            assert definition_digest(raw) == _pinned()
            assert (
                postgres_verifier._engine_code(
                    raw, postgres_verifier._packaged().triggers
                )
                == ""
            )
            # With the constraint in the predicate the planner could prove
            # no row matches, were it to trust a validated CHECK for a
            # plain table; it does not, and the row is found.
            assert raw.execute(
                "SELECT count(*) FROM cairn.catalogue_metadata "
                "WHERE format <> 'cairn.catalogue/v1'"
            ).fetchone() == (1,)
        with pytest.raises(VerificationError) as caught:
            verify_store(store, INSTANCE_ID)
        assert caught.value.code == "catalogue_identity_invalid"
    finally:
        store.close()


@pytest.mark.postgres
def test_a_check_left_not_valid_without_the_forgery_is_postgres_integrity_failed(
    postgres_database: PostgresDatabase, postgres_leases: Leases
) -> None:
    """The control: the same steps without setting the flag, and the full
    verifier refuses the catalogue for what it admits about itself."""
    initialise_instance(postgres_database.owner.login(), INSTANCE_ID, NOW)
    with tamper.connect(postgres_database.conninfo()) as connection:
        connection.execute(
            "ALTER TABLE cairn.catalogue_metadata "
            "DROP CONSTRAINT ck_catalogue_metadata_format"
        )
        connection.execute(
            "ALTER TABLE cairn.catalogue_metadata ADD CONSTRAINT "
            "ck_catalogue_metadata_format "
            + tamper.baseline_checks()[
                "catalogue_metadata", "ck_catalogue_metadata_format"
            ]
            + " NOT VALID"
        )
    store = PostgresStore(
        postgres_database.app.login(),
        lease=postgres_leases.lease(postgres_database.app.login()),
    )
    try:
        with pytest.raises(VerificationError) as caught:
            verify_store(store, INSTANCE_ID)
        assert caught.value.code == "postgres_integrity_failed"
    finally:
        store.close()


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_no_failure_of_a_block_shows_a_password(catalogue: Catalogue) -> None:
    """The security review's cases, with every frame's locals as ``-l``
    prints them: a statement that fails in a ``data`` block, the fixture's
    own type check, and a connect that fails."""
    _seeded(catalogue)
    database = catalogue.database("main")
    secrets = {database.password, database.app.password}
    texts: list[str] = []

    def failed(body: object) -> None:
        try:
            body()  # type: ignore[operator]
        except Exception as error:
            texts.append(
                "".join(
                    traceback.TracebackException.from_exception(
                        error, capture_locals=True
                    ).format()
                )
            )
        else:
            raise AssertionError("no failure")

    def typo() -> None:
        with catalogue.tamper("main", "data") as connection:
            connection.execute("UPDATE audit_events SET action_code = 'x' WHER 1")

    def wrong_type() -> None:
        with catalogue.tamper("main") as connection:
            connection.execute(
                "SELECT count(*) FROM audit_heads WHERE last_hash = ?", ("00",)
            )

    def no_database() -> None:
        tamper.connect(replace(database.app, dbname="no_such_database").conninfo())

    for body in (typo, wrong_type, no_database):
        failed(body)
    assert "tamper: no connection:" in texts[-1]
    for text in texts:
        assert not any(secret in text for secret in secrets)
