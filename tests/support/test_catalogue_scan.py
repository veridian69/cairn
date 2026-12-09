"""``support.catalogue_scan``, proven on both backends before the leak proofs
rely on it (plan slice 4, PR C, "What the logical scan proves")."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from cairn.catalogue import postgres_store, sqlite_store
from cairn.catalogue.pg_statements import packaged_registry
from cairn.catalogue.sql_scan import to_numbered
from cairn.catalogue.sqlite import CATALOGUE_FILENAME
from cairn.catalogue.store import StoreConstraintViolation, StoreError
from support import catalogue_rows, catalogue_scan, pg_custody, tamper
from support.catalogue_fixture import Catalogue
from support.catalogue_scan import (
    FaultError,
    ScanError,
    backend_of,
    disconnecting_at,
    discover,
    failing_at,
    matches,
    recording,
    replacing_at,
    scan,
    sqlite_file_bytes,
)
from support.store import catalogue_store

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)
TS = "2026-08-05T12:00:00.000000Z"
PRINCIPAL = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
CREDENTIAL = "aaaaaaaa-bbbb-4aaa-8aaa-aaaaaaaaaaaa"
CANARY = "canary-7f3e9b21"
READ = "SELECT label FROM principals WHERE label = ?"
SITE = "tests/support/test_catalogue_scan.py"
_ACCENTED = "canary-\u00e9-r\u00e9sum\u00e9"
# From the second byte of the first 'é': not UTF-8 on its own.
_SPLIT = _ACCENTED.encode()[8:-2]


def _created(catalogue: Catalogue) -> Path:
    catalogue.create("scanned", INSTANCE_ID, NOW)
    return catalogue.path("scanned")


def _plant(path: Path, label: str, verifier: bytes) -> None:
    with catalogue_rows.write(path) as connection:
        connection.execute(
            "INSERT INTO principals (principal_id, kind, label, created_at) "
            "VALUES (?, 'workload', ?, ?)",
            (PRINCIPAL, label, TS),
        )
        connection.execute(
            "INSERT INTO credentials "
            "(credential_id, principal_id, verifier, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (CREDENTIAL, PRINCIPAL, verifier, TS),
        )


def _independent_columns(
    catalogue: Catalogue, path: Path
) -> dict[tuple[str, str], tuple[str, ...]]:
    """Every table and its columns, found without the scan's own filter:
    on SQLite every table of the schema, SQLite's own told apart here in
    Python by its rule, and each table's ``PRAGMA table_xinfo``; on
    PostgreSQL the information schema, as the application role sees it."""
    if catalogue.backend == "sqlite":
        raw = sqlite3.connect(path / CATALOGUE_FILENAME)
        try:
            names = [
                name
                for (name,) in raw.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
                if not name.lower().startswith("sqlite_")
            ]
            return {
                ("main", name): tuple(
                    row[1]
                    for row in raw.execute(
                        "PRAGMA table_xinfo(" + catalogue_scan._quoted(name) + ")"
                    )
                )
                for name in names
            }
        finally:
            raw.close()
    # The relation kinds the scan covers: base tables (plain and
    # partitioned) from the information schema, and materialised views,
    # which it does not list, from pg_matviews; never an ordinary view.
    found: dict[tuple[str, str], list[str]] = {
        (str(schema), str(table)): []
        for schema, table in catalogue_rows.rows(
            path,
            "SELECT table_schema::text, table_name::text "
            "FROM information_schema.tables "
            "WHERE table_schema IN ('cairn', 'cairn_index') "
            "AND table_type = 'BASE TABLE'",
        )
    }
    for schema, table, column in catalogue_rows.rows(
        path,
        "SELECT c.table_schema::text, c.table_name::text, c.column_name::text "
        "FROM information_schema.columns c "
        "JOIN information_schema.tables t ON t.table_schema = c.table_schema "
        "AND t.table_name = c.table_name AND t.table_type = 'BASE TABLE' "
        "WHERE c.table_schema IN ('cairn', 'cairn_index') "
        "ORDER BY c.table_schema, c.table_name, c.ordinal_position",
    ):
        found[str(schema), str(table)].append(str(column))
    for schema, view in catalogue_rows.rows(
        path,
        "SELECT schemaname::text, matviewname::text FROM pg_catalog.pg_matviews "
        "WHERE schemaname IN ('cairn', 'cairn_index')",
    ):
        found[str(schema), str(view)] = [
            str(column)
            for (column,) in catalogue_rows.rows(
                path,
                "SELECT attname::text FROM pg_catalog.pg_attribute "
                "WHERE attrelid = ?::pg_catalog.regclass AND attnum > 0 "
                "AND NOT attisdropped ORDER BY attnum",
                (f"{catalogue_scan._quoted(schema)}.{catalogue_scan._quoted(view)}",),
            )
        ]
    return {key: tuple(columns) for key, columns in found.items()}


def test_discovery_is_the_databases_own_and_covers_every_table(
    catalogue: Catalogue,
) -> None:
    path = _created(catalogue)
    tables = discover(path)
    assert tables == _independent_columns(catalogue, path)
    names = {table for _, table in tables}
    assert {"audit_events", "projection_outbox", "principals"} <= names
    assert all(tables.values())


def _drift(catalogue: Catalogue, *statements: str) -> None:
    """The definition changed, as its owner may change it: on PostgreSQL
    DDL as ``cairn_owner``; on SQLite on the file."""
    with catalogue.tamper("scanned", "schema") as connection:
        for statement in statements:
            connection.execute(statement)


def _readable(catalogue: Catalogue, table: str) -> str:
    """On PostgreSQL, SELECT on a table the drift made, for the
    application role, whose session the scan reads in."""
    role = catalogue.database("scanned").app.user
    return f'GRANT SELECT ON {table} TO "{role}"'


def test_a_generated_column_is_read(catalogue: Catalogue) -> None:
    path = _created(catalogue)
    _plant(path, CANARY, bytes(32))
    if catalogue.backend == "sqlite":
        _drift(
            catalogue,
            "ALTER TABLE principals ADD COLUMN shout TEXT "
            "GENERATED ALWAYS AS (upper(label)) VIRTUAL",
        )
    else:
        _drift(
            catalogue,
            "ALTER TABLE cairn.principals ADD COLUMN shout text "
            "GENERATED ALWAYS AS (upper(label)) STORED",
        )
    schema = "main" if catalogue.backend == "sqlite" else "cairn"
    assert "shout" in discover(path)[schema, "principals"]
    # Only the generated column holds the canary's upper case.
    assert scan(path).find(CANARY.upper()) == [f"{schema}.principals.shout: text"]


def test_a_table_whose_name_begins_like_sqlites_own_is_read(
    catalogue: Catalogue,
) -> None:
    """``sqliteproof`` is no name SQLite reserves, though ``LIKE
    'sqlite_%'`` matches it. On PostgreSQL the table is made in
    ``cairn_index``, so that a real row there is found by the scan."""
    path = _created(catalogue)
    if catalogue.backend == "sqlite":
        where = "main.sqliteproof"
        _drift(
            catalogue,
            "CREATE TABLE sqliteproof (v TEXT)",
            f"INSERT INTO sqliteproof (v) VALUES ('{CANARY}')",
        )
    else:
        where = "cairn_index.sqliteproof"
        _drift(
            catalogue,
            "CREATE TABLE cairn_index.sqliteproof (v text)",
            _readable(catalogue, "cairn_index.sqliteproof"),
            f"INSERT INTO cairn_index.sqliteproof (v) VALUES ('{CANARY}')",
        )
    assert scan(path).find(CANARY) == [f"{where}.v: text"]


def test_a_table_with_no_column_is_discovered_and_refused(
    catalogue: Catalogue,
) -> None:
    path = _created(catalogue)
    if catalogue.backend == "sqlite":
        # SQLite cannot hold the drift: a table has at least one column.
        with pytest.raises(sqlite3.OperationalError):
            _drift(catalogue, "CREATE TABLE hollow ()")
        assert ("main", "hollow") not in discover(path)
        return
    _drift(
        catalogue,
        "CREATE TABLE cairn.hollow ()",
        _readable(catalogue, "cairn.hollow"),
    )
    assert discover(path)["cairn", "hollow"] == ()
    with pytest.raises(ScanError, match=r"a table with no column: \['cairn.hollow'\]"):
        scan(path)


def test_an_array_of_a_type_the_scan_does_not_know_fails_it(
    catalogue: Catalogue,
) -> None:
    if catalogue.backend == "sqlite":
        pytest.skip("SQLite has no array type and no UUID type to hold one")
    path = _created(catalogue)
    _drift(
        catalogue,
        "CREATE TABLE cairn.drifted (identities uuid[])",
        _readable(catalogue, "cairn.drifted"),
        f"INSERT INTO cairn.drifted (identities) VALUES (ARRAY['{PRINCIPAL}']::uuid[])",
    )
    with pytest.raises(ScanError, match="type UUID is not known"):
        scan(path)


def test_a_needle_that_is_not_utf8_is_found_inside_a_character(
    catalogue: Catalogue,
) -> None:
    """The needle begins with the second byte of the UTF-8 of an 'é', so
    it is no UTF-8 of its own. On
    PostgreSQL the row is in one of the seven ``bytea`` columns, which the
    scan must read as their bytes; it is planted past the foreign keys, as
    no fact exists to invalidate."""
    path = _created(catalogue)
    _plant(path, "planted", bytes(32))
    with catalogue.tamper("scanned", "data") as connection:
        connection.execute(
            "INSERT INTO fact_invalidations "
            "(fact_id, invalidated_at, principal_id, superseded_by, reason) "
            "VALUES (?, ?, ?, NULL, ?)",
            (CREDENTIAL, TS, PRINCIPAL, tamper.utf8(_ACCENTED)),
        )
    found = scan(path)
    if catalogue.backend == "sqlite":
        assert found.find(_SPLIT) == ["main.fact_invalidations.reason: text"]
    else:
        assert found.find(_SPLIT) == [
            "cairn.fact_invalidations.reason: bytes",
            "cairn.fact_invalidations.reason: decoded text",
        ]
        (stored,) = (
            value
            for where, column, value in found.values
            if (where, column) == ("cairn.fact_invalidations", "reason")
        )
        assert stored == _ACCENTED.encode()


def test_a_view_is_neither_scanned_nor_a_discovery_error(
    catalogue: Catalogue,
) -> None:
    """Ordinary views are the scan's stated limit: no rows of their own.
    On PostgreSQL a materialised view, which holds rows, is scanned."""
    path = _created(catalogue)
    _plant(path, CANARY, bytes(32))
    if catalogue.backend == "sqlite":
        _drift(
            catalogue,
            "CREATE VIEW drifted_view AS SELECT upper(label) AS shout FROM principals",
        )
        views, held = [("main", "drifted_view")], []
    else:
        _drift(
            catalogue,
            "CREATE VIEW cairn.drifted_view AS "
            "SELECT upper(label) AS shout FROM cairn.principals",
            _readable(catalogue, "cairn.drifted_view"),
            "CREATE MATERIALIZED VIEW cairn.drifted_copy AS "
            "SELECT upper(label) AS copied FROM cairn.principals",
            _readable(catalogue, "cairn.drifted_copy"),
        )
        views, held = [("cairn", "drifted_view")], ["cairn.drifted_copy.copied: text"]
    tables = discover(path)
    assert tables == _independent_columns(catalogue, path)
    assert not set(views) & tables.keys()
    assert scan(path).find(CANARY.upper()) == held


def _stray_or_missing(catalogue: Catalogue, tmp_path: Path) -> tuple[Path, str]:
    """On PostgreSQL a registered path with a stray SQLite catalogue file in
    it; on SQLite, where a path cannot be registered, one that holds no
    catalogue at all."""
    if catalogue.backend == "sqlite":
        return tmp_path / "nowhere", "holds no catalogue"
    path = _created(catalogue)
    (path / CATALOGUE_FILENAME).write_bytes(b"")
    return path, "ambiguous"


def test_an_ambiguous_or_missing_backend_is_refused_everywhere(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    path, why = _stray_or_missing(catalogue, tmp_path)
    for attempt in (
        lambda: backend_of(path),
        lambda: discover(path),
        lambda: scan(path),
        lambda: sqlite_file_bytes(path),
    ):
        with pytest.raises(ScanError, match=why):
            attempt()
    with pytest.raises(ScanError, match=why):
        with recording(path):
            pass


def test_a_recorder_that_heard_nothing_while_the_store_ran_fails(
    catalogue: Catalogue,
) -> None:
    """The recorder's own patches are taken back inside the block, so the
    store's read goes unrecorded: closing the block fails, so a silent
    recorder cannot pass a leak proof."""
    path = _created(catalogue)
    catalogue.extend([READ], SITE)
    store = catalogue_store(path)
    originals = [
        (postgres_store, "_send", postgres_store._send),
        (sqlite_store._Connection, "execute", sqlite_store._Connection.execute),
        (
            sqlite_store._WriteConnection,
            "executemany",
            sqlite_store._WriteConnection.executemany,
        ),
    ] + [
        # The names the SQLite store opens its connections by, in its module.
        (sqlite_store, opener, getattr(sqlite_store, opener))
        for opener in ("read_connection", "_open_write_connection")
    ]
    with pytest.raises(ScanError, match="recorded nothing"):
        with recording(path) as sent:
            with pytest.MonkeyPatch.context() as silence:
                for owner, name, original in originals:
                    silence.setattr(owner, name, original)
                with store.read() as connection:
                    connection.execute(READ, (CANARY,)).fetchall()
    assert sent.statements == []
    # The same when the block ends by the exception its test expects: the
    # silent recorder is what the test then sees, not that exception.
    with pytest.raises(ScanError, match="recorded nothing"):
        with recording(path) as sent:
            with pytest.MonkeyPatch.context() as silence:
                for owner, name, original in originals:
                    silence.setattr(owner, name, original)
                with store.read() as connection:
                    connection.execute(READ, (CANARY,)).fetchall()
            raise LookupError("what the body's test expected")
    assert sent.statements == []
    # An interrupt or an exit is not replaced: it leaves as itself.
    for leaving in (KeyboardInterrupt, SystemExit):
        with pytest.raises(leaving):
            with recording(path) as sent:
                with pytest.MonkeyPatch.context() as silence:
                    for owner, name, original in originals:
                        silence.setattr(owner, name, original)
                    with store.read() as connection:
                        connection.execute(READ, (CANARY,)).fetchall()
                raise leaving()
        assert sent.statements == []


def test_a_planted_canary_is_found_in_text_and_in_raw_bytes(
    catalogue: Catalogue,
) -> None:
    path = _created(catalogue)
    assert scan(path).find(CANARY) == []
    _plant(path, CANARY, b"\x01" + CANARY.encode() + b"\xff" * 16)
    schema = "main" if catalogue.backend == "sqlite" else "cairn"
    assert sorted(scan(path).find(CANARY)) == [
        f"{schema}.credentials.verifier: bytes",
        f"{schema}.principals.label: text",
    ]


def test_a_value_is_searched_raw_decoded_and_as_a_structure() -> None:
    assert matches('{"k":"\\u0063anary"}', "canary") == ["structure"]
    assert matches(b'{"canary":1}', "canary") == [
        "bytes",
        "decoded text",
        "decoded structure",
    ]
    assert matches({"a": ["x", "the canary"]}, "canary") == ["element text"]
    assert matches(b"\xffcanary", "canary") == ["bytes"]
    assert matches(["x", ["the canary"]], "canary") == ["element text"]
    assert matches((b"canary", 1, None), "canary") == [
        "element bytes",
        "element decoded text",
    ]
    # A needle that is not UTF-8 is searched as bytes, in text too.
    assert matches("r\u00e9sum\u00e9", b"\xa9") == ["text"]
    assert matches("résumé".encode(), b"\xa9") == ["bytes", "decoded text"]
    assert matches(b"\xc3", b"\xa9") == []
    assert matches(None, "canary") == matches(7, "canary") == []
    assert matches("no such thing", "canary") == []


@pytest.mark.parametrize(
    "value",
    [
        "the r\u00e9sum\u00e9 of caf\u00e9",
        "caf\u00e9".encode(),
        '{"reason":"caf\\u00e9"}',
        b'{"reason":"caf\\u00e9"}',
    ],
    ids=["text", "bytes", "json-text", "json-bytes"],
)
def test_an_element_is_searched_as_the_same_scalar_is(value: str | bytes) -> None:
    """One matching function: a value inside an array, a tuple or a
    document, as a value or as a key, is found in every way it is found on
    its own (raw bytes, text, decoded text, JSON with an escaped
    spelling)."""
    alone = matches(value, "caf\u00e9")
    assert alone
    inside = [f"element {how}" for how in alone]
    assert matches([value], "caf\u00e9") == inside
    assert matches([["x", value]], "caf\u00e9") == inside
    assert matches((1, value), "caf\u00e9") == inside
    assert matches({"k": value}, "caf\u00e9") == inside
    assert matches({value: None}, "caf\u00e9") == inside


@pytest.mark.parametrize(
    "value",
    [
        object(),
        Decimal("1.5"),
        datetime.now(UTC),
        UUID(PRINCIPAL),
        [UUID(PRINCIPAL)],
        ["canary", [Decimal("1.5")]],
        {"canary": {"deeper": (object(),)}},
        {UUID(PRINCIPAL): "canary"},
    ],
)
def test_a_value_of_an_unknown_type_fails_the_scan(value: object) -> None:
    """At any depth, and even once the needle has been found."""
    with pytest.raises(ScanError, match="not known"):
        matches(value, "canary")


def test_an_empty_discovery_fails_the_scan(catalogue: Catalogue) -> None:
    path = _created(catalogue)
    with pytest.raises(ScanError, match="discovery found no table"):
        scan(path, columns={})
    with pytest.raises(ScanError, match="discovery found no table"):
        scan(path, columns={("cairn", "principals"): ()})
    with pytest.raises(ScanError, match="no needle"):
        scan(path).find()


def test_an_unreadable_table_fails_the_scan(catalogue: Catalogue) -> None:
    path = _created(catalogue)
    schema = "main" if catalogue.backend == "sqlite" else "cairn"
    with pytest.raises(ScanError, match="could not be read"):
        scan(path, columns={(schema, "no_such_table"): ("x",)})


def test_the_recording_keeps_text_and_bound_values(catalogue: Catalogue) -> None:
    path = _created(catalogue)
    _plant(path, CANARY, bytes(32))
    catalogue.extend([READ], SITE)
    with recording(path) as sent:
        with catalogue_store(path).read() as connection:
            assert connection.execute(READ, (CANARY,)).fetchall() == [(CANARY,)]
    found = sent.find(CANARY)
    assert found and all(READ[:40] in place for place in found)
    assert sent.find("absent-needle") == []
    assert sent.carrying(CANARY) and all(
        text.startswith("SELECT label FROM principals WHERE label = ")
        for text in sent.carrying(CANARY)
    )
    assert any(
        CANARY.encode()
        in b"".join(
            value if isinstance(value, bytes) else str(value).encode()
            for value in values
            if value is not None
        )
        for _, values in sent.statements
    )


def test_the_recording_finds_a_hexadecimal_spelling(catalogue: Catalogue) -> None:
    path = _created(catalogue)
    catalogue.extend([READ], SITE)
    with recording(path) as sent:
        with catalogue_store(path).read() as connection:
            connection.execute(READ, (CANARY.encode().hex(),)).fetchall()
    assert sent.find(CANARY) != []


def test_an_empty_recording_fails(catalogue: Catalogue) -> None:
    path = _created(catalogue)
    with recording(path) as sent:
        pass
    with pytest.raises(ScanError, match="nothing was recorded"):
        sent.find(CANARY)


def test_the_file_bytes_are_sqlites_alone(catalogue: Catalogue) -> None:
    path = _created(catalogue)
    _plant(path, CANARY, bytes(32))
    if catalogue.backend == "sqlite":
        assert CANARY.encode() in sqlite_file_bytes(path)
    else:
        with pytest.raises(ScanError, match="no SQLite catalogue file"):
            sqlite_file_bytes(path)


def test_the_sidecars_are_every_file_named_after_the_catalogue(
    catalogue: Catalogue,
) -> None:
    """An empty copy counts as much as a journal does: the name decides."""
    path = _created(catalogue)
    if catalogue.backend == "postgres":
        with pytest.raises(ScanError, match="no SQLite catalogue file"):
            catalogue_scan.sqlite_sidecars(path)
        return
    assert catalogue_scan.sqlite_sidecars(path) == []
    (path / (CATALOGUE_FILENAME + ".bak")).write_bytes(b"")
    (path / "unrelated").write_bytes(b"")
    assert catalogue_scan.sqlite_sidecars(path) == [CATALOGUE_FILENAME + ".bak"]


# --- failing_at --------------------------------------------------------------------

# A product statement (CairnAdministration.create_principal) whose second
# parameter, ``kind``, one CHECK of the baseline holds to two values.
INSERT_PRINCIPAL = (
    "INSERT INTO principals (principal_id, kind, label, created_at) VALUES (?, ?, ?, ?)"
)
INSERT_PRINCIPAL_SENT = (
    "INSERT INTO principals (principal_id, kind, label, created_at) "
    "VALUES ($1, $2, $3, $4)"
)
KIND = "ck_principals_kind"
OTHER = "bbbbbbbb-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _insert_principal(path: Path, principal_id: str, label: str) -> None:
    with catalogue_store(path).write() as connection:
        connection.execute(INSERT_PRINCIPAL, (principal_id, "workload", label, TS))
        connection.commit()


def _kinds(path: Path) -> list[tuple[object, ...]]:
    return catalogue_rows.rows(
        path, "SELECT principal_id, kind FROM principals ORDER BY principal_id"
    )


@pytest.mark.parametrize(
    "text",
    [
        INSERT_PRINCIPAL[:-1],
        INSERT_PRINCIPAL + " ",
        INSERT_PRINCIPAL.lower(),
        "INSERT INTO principals",
        READ,
    ],
    ids=["prefix", "trailing-space", "case", "pattern", "unregistered"],
)
def test_the_injection_refuses_a_text_that_is_not_one_registered_statement(
    catalogue: Catalogue, text: str
) -> None:
    """On both backends, before anything is patched; the test's own READ,
    registered for it here, is not the product's."""
    path = _created(catalogue)
    catalogue.extend([READ], SITE)
    send = postgres_store._send
    with pytest.raises(LookupError) as raised:
        with failing_at(path, text, 2, b"invalid", KIND):
            pass
    assert type(raised.value) is LookupError
    assert postgres_store._send is send


@pytest.mark.parametrize("position", [0, 5, -1, True, "2"])
def test_the_injection_refuses_a_position_the_statement_lacks(
    catalogue: Catalogue, position: object
) -> None:
    path = _created(catalogue)
    with pytest.raises(IndexError, match="no parameter"):
        with failing_at(path, INSERT_PRINCIPAL, position, b"invalid", KIND):  # type: ignore[arg-type]
            pass


def test_the_injection_refuses_a_value_that_is_not_texts_wire_form(
    catalogue: Catalogue,
) -> None:
    path = _created(catalogue)
    credential = (
        "INSERT INTO credentials (credential_id, principal_id, verifier, "
        "created_at, expires_at) VALUES (?, ?, ?, ?, ?)"
    )
    with pytest.raises(TypeError, match="bytea, not text"):
        with failing_at(path, credential, 3, b"invalid", "ck_credentials_verifier"):
            pass
    for value in ("invalid", None, bytearray(b"invalid")):
        with pytest.raises(TypeError, match="wire form"):
            with failing_at(path, INSERT_PRINCIPAL, 2, value, KIND):  # type: ignore[arg-type]
                pass
    with pytest.raises(UnicodeDecodeError):
        with failing_at(path, INSERT_PRINCIPAL, 2, b"\xff", KIND):
            pass


@pytest.mark.parametrize("store_backend", ["sqlite"])
def test_the_injection_is_refused_on_sqlite(catalogue: Catalogue) -> None:
    path = _created(catalogue)
    with pytest.raises(TypeError, match="PostgreSQL's"):
        with failing_at(path, INSERT_PRINCIPAL, 2, b"invalid", KIND):
            pass


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_the_injected_send_is_refused_by_the_named_check(catalogue: Catalogue) -> None:
    """The statement goes out as registered, in the store's own
    transaction, with one bound value replaced; the server's result is
    the evidence, judged when the block ends, outside ``pytest.raises``."""
    path = _created(catalogue)
    with failing_at(path, INSERT_PRINCIPAL, 2, b"invalid", KIND) as fault:
        with pytest.raises(StoreConstraintViolation) as raised:
            _insert_principal(path, PRINCIPAL, "scanned")
    assert type(raised.value) is StoreConstraintViolation
    assert raised.value.name == KIND
    assert fault.matched == 1
    assert fault.evidence == [("FATAL_ERROR", "23514", KIND)]
    assert [text for text, _ in fault.before()][0].startswith("BEGIN ")
    assert fault.index is not None
    assert fault.trace[fault.index] == (INSERT_PRINCIPAL_SENT, ("FATAL_ERROR",))
    assert [text for text, _ in fault.after()][0] == "ROLLBACK"
    assert "COMMIT" not in [text for text, _ in fault.trace]
    # What went out is recorded as sent: the replaced value, not the bound one.
    assert fault.sent.find("invalid") and not fault.sent.find("workload")
    assert _kinds(path) == []


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_block_that_ends_without_the_injection_firing_fails(
    catalogue: Catalogue,
) -> None:
    """A send of another statement through the store, and a principal
    written outside the store, do not fire it: the block fails when it
    ends."""
    path = _created(catalogue)
    catalogue.extend([READ], SITE)
    with pytest.raises(FaultError, match="did not fire"):
        with failing_at(path, INSERT_PRINCIPAL, 2, b"invalid", KIND):
            with catalogue_store(path).read() as connection:
                connection.execute(READ, (CANARY,)).fetchall()
            _plant(path, CANARY, bytes(32))
    assert _kinds(path) == [(PRINCIPAL, "workload")]


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_second_matching_send_is_not_altered(catalogue: Catalogue) -> None:
    """The first send is refused; the second goes out as the store bound
    it and lands; the block then fails, since exactly one send must
    match."""
    path = _created(catalogue)
    with pytest.raises(FaultError, match="2 sends matched"):
        with failing_at(path, INSERT_PRINCIPAL, 2, b"invalid", KIND) as fault:
            with pytest.raises(StoreConstraintViolation):
                _insert_principal(path, PRINCIPAL, "scanned")
            _insert_principal(path, OTHER, "other")
    assert fault.evidence == [("FATAL_ERROR", "23514", KIND)]
    assert _kinds(path) == [(OTHER, "workload")]


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_block_that_raises_fails_whatever_it_raised(catalogue: Catalogue) -> None:
    """``pytest.raises`` around the block would judge the fault inside it."""
    path = _created(catalogue)
    with pytest.raises(FaultError, match="the block raised") as raised:
        with failing_at(path, INSERT_PRINCIPAL, 2, b"invalid", KIND):
            _insert_principal(path, PRINCIPAL, "scanned")
    assert isinstance(raised.value.__cause__, StoreConstraintViolation)


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_refusal_by_another_constraint_is_no_evidence(
    catalogue: Catalogue,
) -> None:
    """The injection fired and the server refused, but not by the named
    CHECK: a generic constraint error proves nothing."""
    path = _created(catalogue)
    with pytest.raises(FaultError, match="results were"):
        with failing_at(path, INSERT_PRINCIPAL, 2, b"invalid", "ck_principals_label"):
            with pytest.raises(StoreConstraintViolation):
                _insert_principal(path, PRINCIPAL, "scanned")


# --- failing_at with a foreign key ---------------------------------------------

INSERT_CREDENTIAL = (
    "INSERT INTO credentials (credential_id, principal_id, verifier, "
    "created_at, expires_at) VALUES (?, ?, ?, ?, ?)"
)


@pytest.mark.parametrize("sqlstate", ["23505", "23Q01", "", 23503, None])
def test_the_injection_refuses_a_sqlstate_outside_its_two(
    catalogue: Catalogue, sqlstate: object
) -> None:
    path = _created(catalogue)
    with pytest.raises(TypeError, match="SQLSTATE is one of"):
        with failing_at(
            path,
            INSERT_PRINCIPAL,
            2,
            b"invalid",
            KIND,
            sqlstate=sqlstate,  # type: ignore[arg-type]
        ):
            pass


def _insert_credential(path: Path) -> None:
    with catalogue_store(path).write() as connection:
        connection.execute(
            INSERT_CREDENTIAL, (CREDENTIAL, PRINCIPAL, bytes(32), TS, None)
        )
        connection.commit()


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_the_injected_send_is_refused_by_the_named_foreign_key(
    catalogue: Catalogue,
) -> None:
    """A principal that exists is replaced by one that does not: the key
    refuses the row, and the block judges it by 23503 and the key's name."""
    path = _created(catalogue)
    _insert_principal(path, PRINCIPAL, "scanned")
    key = "fk_credentials_principal"
    with failing_at(
        path, INSERT_CREDENTIAL, 2, OTHER.encode(), key, sqlstate="23503"
    ) as fault:
        with pytest.raises(StoreConstraintViolation) as raised:
            _insert_credential(path)
    assert raised.value.name == key
    assert fault.evidence == [("FATAL_ERROR", "23503", key)]


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_foreign_key_refusal_judged_as_a_check_fails_the_block(
    catalogue: Catalogue,
) -> None:
    path = _created(catalogue)
    _insert_principal(path, PRINCIPAL, "scanned")
    with pytest.raises(FaultError, match="not \\[\\('FATAL_ERROR', '23514'"):
        with failing_at(
            path, INSERT_CREDENTIAL, 2, OTHER.encode(), "fk_credentials_principal"
        ):
            with pytest.raises(StoreConstraintViolation):
                _insert_credential(path)


# --- replacing_at and disconnecting_at -----------------------------------------

# Delivery's retry record on PostgreSQL: text, text, text, text, bigint.
RETRY = (
    "UPDATE evidence_outbox SET attempts = attempts + 1, last_attempt_at = ?, "
    "last_failure_code = ? WHERE work_id = ? AND evidence_id = ? AND attempts = ? "
    "RETURNING work_id"
)


def _retry(world: Any, work_id: str, attempts: int) -> Any:
    return world.transactions.execute_compound(
        lambda tx: tx.query(
            RETRY, (TS, "attic_unavailable", work_id, str(pg_custody.EXACT), attempts)
        )
    )


def test_an_aliased_or_listed_statement_is_no_target() -> None:
    """Matched as the registry writes the text: the numbered wire form is
    no alias, and a statement with an IN list has no one text."""
    numbered = to_numbered(RETRY)[0]
    with pytest.raises(LookupError, match="exactly this text"):
        catalogue_scan._registered(numbered)
    listed = next(s for s in packaged_registry("postgres").statements if s.shape.lists)
    with pytest.raises(LookupError, match="IN list"):
        catalogue_scan._registered("".join(listed.shape.segments))


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_replacement_proves_only_a_changed_value_matching_no_row(
    catalogue: Catalogue,
) -> None:
    world = pg_custody.world_for(catalogue)
    work_id = world.enqueue(1, pg_custody.PAYLOAD)
    path = catalogue.path("main")
    with pytest.raises(TypeError, match="UPDATE or a DELETE"):
        with replacing_at(
            path, "SELECT 1 FROM evidence_outbox WHERE evidence_id = ? LIMIT 1", 1, "x"
        ):
            pass
    # The value the store bound, sent unchanged.
    with pytest.raises(FaultError, match="the value the store bound"):
        with replacing_at(path, RETRY, 4, str(pg_custody.EXACT)):
            assert _retry(world, work_id, 0) == ((work_id,),)
    # A different code, which the predicate does not read: a row changed.
    with pytest.raises(FaultError, match="UPDATE 1"):
        with replacing_at(path, RETRY, 2, "other_code"):
            assert _retry(world, work_id, 1) == ((work_id,),)
    # An ordinary exception from the body fails the proof.
    with pytest.raises(FaultError, match="the block raised"):
        with replacing_at(path, RETRY, 3, OTHER):
            raise ValueError("the body failed")
    # The proof: a different identity reached the server and matched nothing.
    with replacing_at(path, RETRY, 4, OTHER) as fault:
        assert _retry(world, work_id, 2) == ()
    assert fault.evidence == [("TUPLES_OK", "UPDATE 0", None)]


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_disconnect_is_proved_at_its_send(catalogue: Catalogue) -> None:
    world = pg_custody.world_for(catalogue)
    work_id = world.enqueue(1, pg_custody.PAYLOAD)
    path = catalogue.path("main")
    with pytest.raises(LookupError):
        with disconnecting_at(path, to_numbered(RETRY)[0]):
            pass
    with pytest.raises(FaultError, match="0 sends matched"):
        with disconnecting_at(path, RETRY):
            pass
    with disconnecting_at(path, RETRY) as fault:
        with pytest.raises(StoreError):
            _retry(world, work_id, 0)
    ((sent, pid, what),) = fault.evidence
    assert (sent, what) == ("sent", "lost") and int(str(pid)) > 0
    # The termination took effect where it was aimed: the entry is unchanged.
    assert world.entries()[0][2] == 0


@pytest.mark.parametrize("store_backend", ["sqlite"])
def test_the_interceptions_are_refused_on_sqlite(catalogue: Catalogue) -> None:
    path = _created(catalogue)
    with pytest.raises(TypeError, match="PostgreSQL's"):
        with disconnecting_at(path, RETRY):
            pass
    with pytest.raises(TypeError, match="PostgreSQL's"):
        with replacing_at(path, RETRY, 4, OTHER):
            pass
