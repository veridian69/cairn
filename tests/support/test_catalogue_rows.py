"""``support.catalogue_rows`` and the catalogue fixture's run-time check,
proven before the converted packages rely on them (plan slice 4, PR C,
"Rules for the conversion")."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import warnings
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import connect
from typing import Any
from uuid import UUID

import pytest

from cairn.catalogue.migration import migrate_catalogue
from cairn.catalogue.sqlite import CATALOGUE_FILENAME, read_connection
from cairn.catalogue.sqlite_store import SqliteStore
from support import (
    backend_faults,
    catalogue_fixture,
    catalogue_rows,
    pg_inventory,
    sql_shapes,
    tamper,
)
from support.catalogue_fixture import Catalogue, SqliteRefused, admission_problem
from support.catalogue_rows import utf8
from support.pg_catalogue import UTF8_BYTES_COLUMNS
from support.postgres import REQUIRE_ENV, RUN_ID_ENV
from support.store import catalogue_store

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)
TS = "2026-08-05T12:00:00.000000Z"
PRINCIPAL = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ASSERTION = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
FACT = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
# Text a bytea column must carry: a raw U+0000 and characters outside ASCII.
BODY = "nul \x00 and é✓ after it"
HASH = bytes(range(32))


def _seed(path: Path) -> None:
    with catalogue_rows.write(path) as connection:
        connection.execute(
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)", ("acme", TS)
        )
        connection.execute(
            "INSERT INTO audit_heads (chain_kind, chain_identity, last_sequence, "
            "last_hash) VALUES ('realm', ?, 0, ?)",
            ("acme", HASH),
        )
        connection.execute(
            "INSERT INTO principals (principal_id, kind, label, created_at) "
            "VALUES (?, 'workload', ?, ?)",
            (PRINCIPAL, "agent", TS),
        )
        connection.execute(
            "INSERT INTO assertions (assertion_id, realm_id, scope_segments, "
            "classification, source_type, principal_id, observed_at, metadata, "
            "recorded_at) VALUES (?, 'acme', '[]', 'internal', 'agent-claim', ?, "
            "NULL, NULL, ?)",
            (ASSERTION, PRINCIPAL, TS),
        )
        connection.execute(
            "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
            "classification, assertion_id, recorded_at) "
            "VALUES (?, 'acme', ?, ?, 'candidate', 'internal', ?, ?)",
            (FACT, "[]", utf8(BODY), ASSERTION, TS),
        )


def test_text_and_binary_values_make_the_round_trip(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """One of the seven columns and a BLOB column, in one row: the text
    comes back as the same text, the bytes as the same bytes, on both
    backends."""
    path = tmp_path / "data"
    catalogue_rows.create_at(path, INSTANCE_ID, NOW)
    _seed(path)
    assert catalogue_rows.rows(
        path,
        "SELECT f.body, h.last_hash, f.fact_id FROM facts f, audit_heads h "
        "WHERE h.chain_identity = ?",
        ("acme",),
    ) == [(BODY, HASH, FACT)]
    with catalogue_rows.write(path) as connection:
        found = connection.execute("SELECT body FROM facts").fetchone()
    assert found == (BODY,)


def test_the_catalogue_is_the_fixtures_on_postgres_and_a_file_on_sqlite(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    path = tmp_path / "data"
    catalogue_rows.create_at(path, INSTANCE_ID, NOW)
    assert (path / CATALOGUE_FILENAME).exists() == (catalogue.backend == "sqlite")
    assert catalogue_store(path).describe().backend == catalogue.backend
    tables = catalogue_rows.tables(path)
    assert {"facts", "audit_events", "grants"} <= set(tables)
    assert ("instance_gate" in tables) == (catalogue.backend == "postgres")
    assert tables == sorted(tables)


def test_a_path_outside_any_fixture_is_sqlites(tmp_path: Path) -> None:
    catalogue_rows.create_at(tmp_path, INSTANCE_ID, NOW)
    _seed(tmp_path)
    assert (tmp_path / CATALOGUE_FILENAME).is_file()
    assert catalogue_rows.rows(tmp_path, "SELECT body FROM facts") == [(BODY,)]


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_wrong_bind_is_refused(catalogue: Catalogue, tmp_path: Path) -> None:
    """Text for a ``bytea`` column outside the seven, bytes for a text
    column, ``utf8()`` for a text column and ``utf8()`` for a ``bytea``
    column outside the seven, the verifier's 32 octets as text, are
    refused before anything is sent, and the block leaves nothing. So is
    ``utf8()`` for one of the seven in a statement outside the one form."""
    path = tmp_path / "data"
    catalogue_rows.create_at(path, INSTANCE_ID, NOW)
    _seed(path)
    credential = (
        "INSERT INTO credentials (credential_id, principal_id, verifier, "
        "created_at, expires_at) VALUES (?, ?, ?, ?, NULL)"
    )
    identifier = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    for parameters in (
        (identifier, PRINCIPAL, "not bytes", TS),
        (identifier, PRINCIPAL.encode(), bytes(32), TS),
        (identifier, utf8(PRINCIPAL), bytes(32), TS),
        (identifier, PRINCIPAL, utf8("x" * 32), TS),
    ):
        with pytest.raises(TypeError, match="parameter"):
            with catalogue_rows.write(path) as connection:
                connection.execute(credential, parameters)
    assert catalogue_rows.rows(path, "SELECT * FROM credentials") == []
    with pytest.raises(TypeError, match="utf8.. in a statement that is not"):
        with catalogue_rows.write(path) as connection:
            connection.execute("UPDATE facts SET body = ?", (utf8("changed"),))
    assert catalogue_rows.rows(path, "SELECT body FROM facts") == [(BODY,)]


class _Recording:
    """A tamper connection that sends nothing and records each statement
    it is given, beside the column lookup ``_Decoding`` makes first."""

    backend = "postgres"

    def __init__(self) -> None:
        self.refusals: list[str] = []
        self.sent: list[str] = []

    def execute(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
        /,
        *,
        accept: tamper.Accept | None = None,
    ) -> tamper.Result:
        if sql == catalogue_rows._COLUMNS:
            return tamper.Result(
                tuple(
                    (oid, 1, table, column)
                    for oid, (table, column) in enumerate(sorted(UTF8_BYTES_COLUMNS), 1)
                ),
                0,
            )
        self.sent.append(sql)
        return tamper.Result((), 0)


# Each is outside the one form: refused with a utf8() parameter, and sent
# untouched without one.
OUTSIDE_THE_FORM = (
    "INSERT INTO facts (body) VALUES (?) RETURNING fact_id",
    "INSERT INTO facts (body) VALUES (?) -- a comment",
    "INSERT INTO facts (body) /* a comment */ VALUES (?)",
    'INSERT INTO facts ("body") VALUES (?)',
    "INSERT INTO cairn.facts (body) VALUES (?)",
    "INSERT INTO facts (body) VALUES (?::bytea)",
    "INSERT INTO facts (body) VALUES (CAST(? AS bytea))",
    "INSERT INTO facts (body) VALUES (?), (?)",
    "INSERT INTO facts (body) VALUES (lower(?))",
    "INSERT INTO facts (body, trust) VALUES (?, 'a' || 'b')",
    "INSERT INTO facts (body, trust) VALUES (?, 'a,b')",
    "INSERT INTO facts (body, scope_segments) VALUES (?, '[]')",
    "INSERT INTO facts (body) VALUES (?) ON CONFLICT DO NOTHING",
    "INSERT INTO facts (body, trust) VALUES (?)",
    " INSERT INTO facts (body) VALUES (?)",
    "INSERT INTO facts (body) VALUES (?);",
    "UPDATE facts SET body = ?",
)


def test_a_utf8_parameter_is_taken_only_in_the_one_form() -> None:
    """The one form of "Values", whole: each ``?`` has its column, and a
    statement of it is sent. Every other statement with a ``utf8()``
    parameter is refused before anything is sent; without one it is sent
    as it is. A count that differs and a ``utf8()`` for a column outside
    the seven are refused too."""
    accepted = (
        "INSERT INTO facts (fact_id, body, trust, valid_from, n) "
        "VALUES (?, ?, 'candidate', NULL, -12)"
    )
    assert catalogue_rows.utf8_columns(accepted) == {
        0: ("facts", "fact_id"),
        1: ("facts", "body"),
    }
    spaced = "insert  into\tFacts(fact_id ,BODY)values( ? ,\n? )"
    assert catalogue_rows.utf8_columns(spaced) == {
        0: ("facts", "fact_id"),
        1: ("facts", "body"),
    }
    recording = _Recording()
    decoding = catalogue_rows._Decoding(recording)
    for statement in (accepted, spaced):
        decoding.execute(statement, (FACT, utf8("x")))
    assert recording.sent == [accepted, spaced]
    for statement in OUTSIDE_THE_FORM:
        assert catalogue_rows.utf8_columns(statement) is None, statement
        recording.sent.clear()
        plain = ("x",) * statement.count("?")
        with pytest.raises(TypeError, match="not, as a whole"):
            decoding.execute(statement, (utf8("x"), *plain[1:]))
        assert recording.sent == [], statement
        decoding.execute(statement, plain)
        assert recording.sent == [statement], statement
    recording.sent.clear()
    # Space, tab, LF and CRLF separate tokens; a bare carriage return, a
    # form feed and a vertical tab do not, and are refused before a send.
    crlf = "INSERT INTO facts (fact_id,\r\n body) VALUES (?, ?)"
    assert catalogue_rows.utf8_columns(crlf) is not None
    for character in ("\r", "\f", "\v"):
        odd = f"INSERT INTO facts (fact_id,{character}body) VALUES (?, ?)"
        assert catalogue_rows.utf8_columns(odd) is None, repr(character)
        with pytest.raises(TypeError, match="not, as a whole"):
            decoding.execute(odd, (FACT, utf8("x")))
    assert recording.sent == []
    recording.sent.clear()
    for parameters, refusal in (
        ((utf8("x"),), "2 placeholders, 1 parameters"),
        ((utf8(FACT), utf8("x")), "parameter 1: utf8.. for facts.fact_id"),
    ):
        with pytest.raises(TypeError, match=refusal):
            decoding.execute(accepted, parameters)
    assert recording.sent == []


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_bytea_result_with_no_origin_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A ``UNION`` of one of the seven reports no origin, so its value
    would come back as bytes here and as text on SQLite: refused. The
    column selected plainly is text, and a ``bytea`` column outside the
    seven with an origin stays bytes."""
    path = tmp_path / "data"
    catalogue_rows.create_at(path, INSTANCE_ID, NOW)
    _seed(path)
    with pytest.raises(TypeError, match="select the column plainly"):
        catalogue_rows.rows(
            path, "SELECT body FROM facts UNION ALL SELECT body FROM facts"
        )
    assert catalogue_rows.rows(path, "SELECT body FROM facts") == [(BODY,)]
    assert catalogue_rows.rows(
        path, "SELECT last_hash FROM audit_heads WHERE chain_identity = ?", ("acme",)
    ) == [(HASH,)]


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_refused_result_takes_its_statement_back(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Both refusals of a result are made inside the statement's own
    savepoint: an ``INSERT ... RETURNING`` of a ``bytea`` expression with
    no origin, and one whose ``RETURNING`` reads malformed bytes back from
    one of the seven, each refused and caught inside ``write()``. The
    block still commits, a row written after them is there, and neither
    refused row is."""
    path = tmp_path / "data"
    catalogue_rows.create_at(path, INSTANCE_ID, NOW)
    _seed(path)
    malformed = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    with catalogue_rows.write(path) as connection:
        with pytest.raises(TypeError, match="select the column plainly"):
            connection.execute(
                "INSERT INTO realms (realm_id, created_at) VALUES (?, ?) "
                "RETURNING pg_catalog.convert_to(realm_id, 'UTF8')",
                ("beta", TS),
            )
        # Raw bytes for one of the seven pass the bind check, as any bytes
        # for a bytea parameter do; only the read back refuses them.
        with pytest.raises(UnicodeDecodeError):
            connection.execute(
                "INSERT INTO facts (fact_id, realm_id, scope_segments, body, "
                "trust, classification, assertion_id, recorded_at) "
                "VALUES (?, 'acme', ?, ?, 'candidate', 'internal', ?, ?) "
                "RETURNING body",
                (malformed, "[]", b"\xff\xfe", ASSERTION, TS),
            )
        connection.execute(
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)", ("gamma", TS)
        )
        connection.execute(
            "INSERT INTO audit_heads (chain_kind, chain_identity, last_sequence, "
            "last_hash) VALUES ('realm', ?, 0, ?)",
            ("gamma", HASH),
        )
    assert (
        catalogue_rows.rows(path, "SELECT realm_id FROM realms ORDER BY realm_id"),
        catalogue_rows.rows(path, "SELECT fact_id FROM facts"),
    ) == ([("acme",), ("gamma",)], [(FACT,)])


def test_a_read_decodes_by_column_and_strictly() -> None:
    assert catalogue_rows.decoded((b"text", b"\xff", None), frozenset({0, 2})) == (
        "text",
        b"\xff",
        None,
    )
    with pytest.raises(UnicodeDecodeError):
        catalogue_rows.decoded((b"\xff",), frozenset({0}))


# --- The run-time check ----------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_the_fixtures_own_set_up_is_no_admission(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Creating catalogues, building their stores, copying one and every
    helper write and read leave the count at nothing; one read through the
    store counts."""
    path = tmp_path / "data"
    catalogue_rows.create_at(path, INSTANCE_ID, NOW)
    catalogue.create("named", INSTANCE_ID, NOW)
    _seed(path)
    catalogue_rows.rows(path, "SELECT * FROM facts")
    catalogue_rows.tables(path)
    with catalogue.tamper("named", "ordinary") as connection:
        connection.execute("SELECT * FROM realms")
    catalogue_store(path)
    catalogue.store("named")
    catalogue.copy("named", "copied")
    catalogue.store("copied")
    assert catalogue.admissions == 0
    catalogue_store(path).describe()
    assert catalogue.admissions == 1


def test_a_table_is_sqlites_own_by_its_exact_prefix_only() -> None:
    """``tables`` leaves out what SQLite keeps for itself and nothing an
    application could name: ``sqliteproof`` is an application's table."""
    connection = sqlite3.connect(":memory:")
    try:
        for name in ("sqliteproof", "facts"):
            connection.execute(f"CREATE TABLE {name} (x)")
        # AUTOINCREMENT makes SQLite's own sqlite_sequence.
        connection.execute("CREATE TABLE t (x INTEGER PRIMARY KEY AUTOINCREMENT)")
        every = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        names = [row[0] for row in connection.execute(catalogue_rows._SQLITE_TABLES)]
    finally:
        connection.close()
    assert "sqlite_sequence" in every
    assert names == ["facts", "sqliteproof", "t"]


def test_a_case_that_sends_nothing_fails_unless_the_inventory_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression 3's rule: no admission fails the case, unless the
    inventory marks it ``sends-nothing``; then any admission fails it."""
    name = "tests/authority/test_x.py::test_y"
    assert "sent nothing" in str(admission_problem(name, 0))
    assert admission_problem(name, 2) is None
    monkeypatch.setattr(catalogue_fixture, "_sends_nothing", lambda: frozenset({name}))
    assert admission_problem(name, 0) is None
    assert "admitted 2 times" in str(admission_problem(name, 2))


def test_the_check_governs_the_three_packages_and_two_modules_only() -> None:
    root = catalogue_fixture.ROOT
    assert catalogue_fixture.checked(root / "tests/authority/test_gate.py")
    assert catalogue_fixture.checked(root / "tests/conformance/test_x.py")
    assert catalogue_fixture.checked(root / "tests/evidence/test_delivery.py")
    assert catalogue_fixture.checked(root / "tests/evidence/test_reconciliation.py")
    assert not catalogue_fixture.checked(root / "tests/evidence/test_attic.py")
    assert not catalogue_fixture.checked(root / "tests/evidence/test_delivery.pyc")
    assert not catalogue_fixture.checked(
        root / "tests/evidence/test_delivery.py/test_nested.py"
    )
    assert not catalogue_fixture.checked(root / "tests/authority")
    # The inventory's names are held to the same rule (test_backend_split).
    assert catalogue_fixture.in_checked("tests/evidence/test_reconciliation.py")
    assert catalogue_fixture.in_checked("tests/administration/test_commands.py")
    assert not catalogue_fixture.in_checked("tests/evidence/test_delivery.py/x.py")
    assert not catalogue_fixture.in_checked("tests/evidence/test_delivery.pyi")
    assert not catalogue_fixture.in_checked("tests/authority_x/test_y.py")
    assert not catalogue_fixture.checked(root / "tests/catalogue/test_audit.py")
    assert not catalogue_fixture.checked(root / "tests/authority_x/test_y.py")


@pytest.mark.postgres
@pytest.mark.parametrize("store_backend", ["postgres"])
def test_a_helper_that_falls_back_to_sqlite_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Regression 2's rule: inside a PostgreSQL case, a helper handed a
    path that is no catalogue of the fixture's, here a SQLite catalogue
    beside it, reaches SQLite, and each way it does so fails where it
    happens and is kept for teardown."""
    path = tmp_path / "data"
    catalogue_rows.create_at(path, INSTANCE_ID, NOW)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    migrate_catalogue(catalogue_fixture._config(elsewhere, INSTANCE_ID), lambda: NOW)
    with SqliteRefused([tmp_path]) as refusal:
        _seed(path)
        assert catalogue_rows.rows(path, "SELECT body FROM facts") == [(BODY,)]
        with pytest.raises(pytest.fail.Exception, match="sqlite3.connect"):
            catalogue_rows.rows(elsewhere, "SELECT 1")
        # Refused before any connect: the write path opens the file itself.
        with pytest.raises(pytest.fail.Exception, match="named as the catalogue"):
            with catalogue_rows.write(elsewhere):
                pass
        with pytest.raises(pytest.fail.Exception, match="SqliteStore"):
            catalogue_store(elsewhere)
        assert catalogue_store(path).describe().backend == "postgres"
    assert len(refusal.refused) == 3
    # Undone with the block.
    catalogue_store(elsewhere)


def _swallowed(open_it: Callable[[], object]) -> None:
    try:
        opened = open_it()
    except pytest.fail.Exception:
        return
    close = getattr(opened, "close", None)
    if close is not None:
        close()
    raise AssertionError("not refused")


def _positional_uri(database: str) -> sqlite3.Connection:
    """``uri=True`` as the eighth positional argument, deprecated."""
    with warnings.catch_warnings(action="ignore", category=DeprecationWarning):
        return sqlite3.connect(
            database, 5.0, 0, None, True, sqlite3.Connection, 128, True
        )


def test_every_way_of_opening_sqlite_is_refused(tmp_path: Path) -> None:
    """The bypasses of the attribute patch the refusal was: each is
    refused at the operation and recorded, a swallowed one too. Only
    exactly ``""`` and ``":memory:"`` are in memory, and a file outside the
    guarded directories that is not named as the catalogue is opened.
    Every ``file:`` URI is refused by its prefix, a pathlib path's and an
    in-memory one's too, and so is a name of any other type than exactly
    ``str``, ``bytes`` or a pathlib path, without calling it."""
    data = tmp_path / "data"
    data.mkdir()
    migrate_catalogue(catalogue_fixture._config(data, INSTANCE_ID), lambda: NOW)
    file = data / CATALOGUE_FILENAME
    other = tmp_path / "other.db"
    calls: list[str] = []

    class Stateful:
        """A path-like object that names a scratch file to the hook it
        is asked first by, and the guarded file afterwards."""

        def __fspath__(self) -> str:
            calls.append("__fspath__")
            return ":memory:" if len(calls) == 1 else str(other)

        def __repr__(self) -> str:
            calls.append("__repr__")
            return "Stateful()"

        def __str__(self) -> str:
            calls.append("__str__")
            return ":memory:"

    class Name(str):
        def __repr__(self) -> str:
            calls.append("Name.__repr__")
            return "Name()"

    # In memory and outside every guard, but for the URI prefix.
    by_prefix: list[Callable[[], object]] = [
        lambda: sqlite3.connect("file::memory:?cache=shared", uri=True),
        lambda: sqlite3.connect("file:anything?mode=memory", uri=True),
        lambda: sqlite3.connect(Path("file::memory:?cache=shared"), uri=True),
        lambda: sqlite3.connect("file:/elsewhere/x.db?mode%0A=memory", uri=True),
        lambda: sqlite3.connect(b"FiLe::memory:", uri=True),
    ]
    by_type: list[Callable[[], object]] = [
        lambda: sqlite3.connect(Stateful()),
        lambda: sqlite3.connect(Name(":memory:")),
    ]
    refused: list[Callable[[], object]] = [
        *by_prefix,
        *by_type,
        lambda: connect(other),
        lambda: sqlite3.dbapi2.connect(other),
        lambda: sqlite3.Connection(str(other)),
        lambda: sqlite3.connect(os.fsencode(other)),
        lambda: _positional_uri(f"file:{other}"),
        lambda: sqlite3.connect(f"FILE:{other}?vfs=unix&note=mode%3Dmemory", uri=True),
        lambda: sqlite3.connect(f"file:{other}?mode=memory&mode=rwc", uri=True),
        lambda: SqliteStore(data_path=data),
        lambda: read_connection(data).__enter__(),
    ]
    with SqliteRefused([tmp_path]) as refusal:
        for open_it in refused:
            _swallowed(open_it)
        for memory in (":memory:", "", b":memory:", Path(":memory:")):
            sqlite3.connect(memory, uri=True).close()
        assert not refusal.guards(Path("/elsewhere/other.db"))
        assert refusal.guards(Path("/elsewhere") / CATALOGUE_FILENAME)
    assert len(refusal.refused) == len(refused), refusal.refused
    assert sum("named as the catalogue" in r for r in refusal.refused) == 1
    assert all(
        r.endswith(", a file: URI") for r in refusal.refused[: len(by_prefix)]
    ), refusal.refused
    assert refusal.refused[len(by_prefix) : len(by_prefix) + len(by_type)] == [
        f"sqlite3.connect() of a {kind}, which is not exactly str, bytes or a "
        "pathlib path"
        for kind in ("Stateful", "Name")
    ]
    assert calls == []
    assert refusal.refused[-2].startswith("SqliteStore(data_path=")
    # Undone with the block, and the hook stays quiet.
    connect(other).close()
    assert len(refusal.refused) == len(refused)
    assert file.is_file()


def test_an_open_in_another_thread_is_refused_and_recorded(tmp_path: Path) -> None:
    failures: list[BaseException] = []

    def opening() -> None:
        try:
            sqlite3.connect(tmp_path / "x.db").close()
        except BaseException as error:  # noqa: BLE001 - the refusal is the point
            failures.append(error)

    with SqliteRefused([tmp_path]) as refusal:
        thread = threading.Thread(target=opening)
        thread.start()
        thread.join()
    assert [type(f) for f in failures] == [pytest.fail.Exception]
    assert len(refusal.refused) == 1


def test_a_transient_file_under_a_scoped_directory_is_refused(tmp_path: Path) -> None:
    """``opens``: a file created, written and unlinked under the directory
    leaves it empty, which the old after-the-fact check accepted; each open
    is refused where it is made, in its own thread, and recorded though the
    opener swallowed the failure. By path and by directory descriptor, as
    ``SqliteAttic`` opens its file. Outside the directory nothing changes."""
    data, beside = tmp_path / "data", tmp_path / "beside"
    data.mkdir()
    beside.mkdir()
    failures: list[BaseException] = []

    def by_descriptor() -> Any:
        directory = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return os.fdopen(
                os.open("scratch", os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=directory),
                "w",
            )
        finally:
            os.close(directory)

    def by_path() -> Any:
        return open(data / "scratch", "w")  # noqa: SIM115 - closed by the caller

    def transient() -> None:
        for create in (by_path, by_descriptor):
            try:
                with create() as handle:
                    handle.write("x")
            except BaseException as error:  # noqa: BLE001 - the refusal is the point
                failures.append(error)
            (data / "scratch").unlink(missing_ok=True)

    with SqliteRefused([], opens=[data]) as refusal:
        thread = threading.Thread(target=transient)
        thread.start()
        thread.join()
        (beside / "allowed").write_text("x")
    assert [type(f) for f in failures] == [pytest.fail.Exception] * 2
    assert len(refusal.refused) == 2
    assert all(
        "under a directory no file may be opened in" in r for r in refusal.refused
    )
    assert list(data.iterdir()) == []
    # Undone with the block.
    (data / "after").write_text("x")


def _through(parent: Path, name: str) -> list[BaseException]:
    """Create, write and unlink ``name`` relative to a descriptor of
    ``parent``; what was raised, the refusal swallowed as a server would."""
    failures: list[BaseException] = []
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        written = os.open(name, os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=directory)
        os.write(written, b"x")
        os.close(written)
        os.unlink(name, dir_fd=directory)
    except BaseException as error:  # noqa: BLE001 - the refusal is the point
        failures.append(error)
    finally:
        os.close(directory)
    return failures


def test_a_name_relative_to_an_allowed_parent_is_judged_by_its_real_target(
    tmp_path: Path,
) -> None:
    """``data/scratch`` opened against a descriptor of the guarded
    directory's allowed parent: the ``open`` event names only the relative
    name, which from the working directory lies outside the guard; its real
    target is inside, and it is refused and recorded."""
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    with SqliteRefused([], opens=[root / "data"]) as refusal:
        failures = _through(root, "data/scratch")
    assert [type(f) for f in failures] == [pytest.fail.Exception]
    assert refusal.refused == [
        f"open({str(root / 'data' / 'scratch')!r}), under a directory no file "
        "may be opened in"
    ]
    assert list((root / "data").iterdir()) == []


def test_a_name_relative_to_an_outside_parent_is_not_refused_by_its_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``data/allowed`` opened against a descriptor of a directory outside
    the guard, from a working directory under which the same spelling
    would name the guarded directory: its real target is outside, so it is
    allowed; a plain ``open`` of the same relative name is still refused,
    the working directory being its real base."""
    here, outside = tmp_path / "here", tmp_path / "outside"
    (here / "data").mkdir(parents=True)
    (outside / "data").mkdir(parents=True)
    monkeypatch.chdir(here)
    with SqliteRefused([], opens=[here / "data"]) as refusal:
        assert _through(outside, "data/allowed") == []
        with pytest.raises(pytest.fail.Exception):
            open("data/plain", "w").close()  # noqa: SIM115 - refused before it opens
    assert len(refusal.refused) == 1 and "data/plain" in refusal.refused[0]


def test_a_link_then_parent_into_the_guarded_directory_is_refused(
    tmp_path: Path,
) -> None:
    """``link/../scratch`` against the allowed parent, where ``link`` points
    to a directory inside the guard: the file system follows the link before
    it goes up, so the target is inside. Folding ``link/..`` away as text
    would name the parent's own ``scratch`` and miss it."""
    root = tmp_path / "root"
    (root / "data" / "inner").mkdir(parents=True)
    (root / "link").symlink_to(root / "data" / "inner")
    with SqliteRefused([], opens=[root / "data"]) as refusal:
        failures = _through(root, "link/../scratch")
    assert [type(f) for f in failures] == [pytest.fail.Exception]
    assert len(refusal.refused) == 1 and "link/../scratch" in refusal.refused[0]
    assert [p.name for p in (root / "data").iterdir()] == ["inner"]


def test_a_link_then_parent_out_of_the_guarded_spelling_is_allowed(
    tmp_path: Path,
) -> None:
    """``link/../data/allowed`` against the guarded directory's parent, where
    ``link`` points into another tree: the real target is that tree's
    ``data``, outside the guard, so it is allowed. Folded as text it would
    read as the guarded ``data`` and be refused."""
    here, outside = tmp_path / "here", tmp_path / "outside"
    (here / "data").mkdir(parents=True)
    (outside / "deep").mkdir(parents=True)
    (outside / "data").mkdir()
    (here / "link").symlink_to(outside / "deep")
    with SqliteRefused([], opens=[here / "data"]) as refusal:
        assert _through(here, "link/../data/allowed") == []
    assert refusal.refused == []
    assert list((here / "data").iterdir()) == []


def test_os_open_is_wrapped_only_while_a_scoped_guard_is_entered() -> None:
    """The descriptor resolution costs nothing outside a guard with
    ``opens``: a guard without them leaves ``os.open`` alone, and the last
    scoped guard to leave restores the very original."""
    original = os.open
    with SqliteRefused([]):
        assert os.open is original
    with SqliteRefused([], opens=[Path("/nonexistent-a")]):
        wrapped = os.open
        assert wrapped is not original
        with SqliteRefused([], opens=[Path("/nonexistent-b")]):
            assert os.open is wrapped
        assert os.open is wrapped
    assert os.open is original


# --- The run-time check, through the fixture, on real converted tests ------

# One converted test of a checked package, its PostgreSQL case.
CONVERTED = (
    "tests/authority/test_gate.py::"
    "test_root_grant_manage_finds_the_live_realm_root_grant[postgres]"
)
# A test not converted yet, which still writes its rows to SQLite.
# The same test, by its inventory identity, and its SQLite case.
IDENTITY = CONVERTED.split("[", 1)[0]
ON_SQLITE = f"{IDENTITY}[sqlite]"


def _inner_environment(extra: dict[str, str]) -> dict[str, str]:
    """This run's environment with ``extra`` merged in, less what must not
    reach an inner run: the PostgreSQL gate, the shape log, the collection
    record, xdist's and coverage's variables, and the run identity, taken
    out after the merge, so that the inner run starts a server of its own
    whatever ``extra`` holds."""
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PYTEST_", "COV_CORE_"))
        and key
        not in (
            REQUIRE_ENV,
            sql_shapes.LOG_ENV,
            catalogue_fixture.COLLECTED_ENV,
            catalogue_fixture.STATEMENT_LOG_ENV,
            backend_faults.FAULT_ENV,
            backend_faults.INVENTORY_ENV,
        )
    } | extra
    # An inner run of one conformance scenario is no conformance run.
    environment[pg_inventory.REPORT_ENV] = "off"
    environment.pop(RUN_ID_ENV, None)
    return environment


def test_an_inner_run_has_a_run_identity_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(RUN_ID_ENV, "0123456789abcdef")
    environment = _inner_environment({RUN_ID_ENV: "fedcba9876543210", "KEPT": "1"})
    # Booleans only: a failing comparison would print the environment.
    present, kept = RUN_ID_ENV in environment, environment.get("KEPT") == "1"
    assert (present, kept) == (False, True)


def _inner(
    node: str, tmp_path: Path, extra: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], str]:
    """One inner pytest run of ``node`` with ``support.backend_faults``
    loaded, as the suite loads its plugins, and its PostgreSQL server of
    its own, in ``_inner_environment(extra)``. Returns the run and the
    text of every failure and error it reports."""
    report = tmp_path / "report.xml"
    environment = _inner_environment(extra)
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--no-cov",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "support.backend_faults",
            "-c",
            str(catalogue_fixture.ROOT / "pyproject.toml"),
            "--rootdir",
            str(catalogue_fixture.ROOT),
            f"--junitxml={report}",
            node,
        ],
        cwd=catalogue_fixture.ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    reported = " ".join(
        f"{child.get('message', '')} {child.text or ''}"
        for case in ElementTree.parse(report).getroot().iter("testcase")
        for child in case
        if child.tag in ("failure", "error", "skipped")
    )
    return completed, reported


# The PostgreSQL server fixture is asked for so that this test skips, or
# fails under the gate, as every PostgreSQL test does when Docker is
# missing; the inner run starts a server of its own.
@pytest.mark.postgres
@pytest.mark.parametrize(
    ("fault", "summary", "said", "unsaid"),
    [
        (None, "1 passed", [], []),
        (
            "fallback",
            "1 failed, 1 error",
            # The helper's fallback reaches SQLite through the owner factory,
            # whose first act on a catalogue is to build its store.
            ["SqliteStore(PosixPath('", "this test may not reach SQLite"],
            ["sent nothing"],
        ),
        (
            "prebound",
            "1 passed, 1 error",
            [
                "failed on teardown",
                "sqlite3.connect(PosixPath('",
                "/catalogue.sqlite3')",
            ],
            ["sent nothing", "named as the catalogue"],
        ),
        (
            "skip-body",
            "1 passed, 1 error",
            ["failed on teardown", "sent nothing through the store it was handed"],
            ["may not reach SQLite"],
        ),
    ],
)
def test_the_fixture_fails_a_converted_test_that_falls_back_or_sends_nothing(
    postgres_server: object,
    tmp_path: Path,
    fault: str | None,
    summary: str,
    said: list[str],
    unsaid: list[str],
) -> None:
    """Regressions 2 and 3, through the real fixture: one converted test of
    ``tests/authority``, its PostgreSQL case, in an inner run. With no
    fault it passes. With its helper falling back to SQLite it fails on the
    refused open, where it is made and again at teardown; with a pre-bound
    ``connect`` opening a catalogue file in its directory after a body
    that ran and was admitted, the refusal swallowed, it fails at
    teardown; with its body not run it fails as one that sent nothing."""
    assert CATALOGUE_FILENAME == "catalogue.sqlite3"
    completed, reported = _inner(
        CONVERTED, tmp_path, {} if fault is None else {backend_faults.FAULT_ENV: fault}
    )
    output = completed.stdout + completed.stderr
    expected = pytest.ExitCode.OK if fault is None else pytest.ExitCode.TESTS_FAILED
    assert completed.returncode == expected, output
    assert summary in completed.stdout, output
    assert all(text in reported for text in said), reported
    assert not any(text in reported for text in unsaid), reported
    if fault is None:
        assert reported == "", reported


# One converted conformance scenario, its PostgreSQL case on one transport:
# it serves, so its server owns the database (``support.served``).
SERVED = (
    "tests/conformance/test_auth_scenarios.py::"
    "test_auth_01_valid_credential_and_matching_grant_permit[rest-postgres]"
)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("fault", "summary", "said", "unsaid"),
    [
        (None, "1 passed", [], []),
        (
            "unserved",
            "1 failed, 1 error",
            ["under a directory no file may be opened in"],
            ["SqliteStore(PosixPath('"],
        ),
        (
            "undriven",
            "1 passed, 1 error",
            [
                "failed on teardown",
                "entered no block of its PostgreSQL store on the test's behalf",
            ],
            ["may not reach SQLite"],
        ),
    ],
)
def test_the_fixture_fails_a_served_test_composed_on_sqlite_or_not_driven(
    postgres_server: object,
    tmp_path: Path,
    fault: str | None,
    summary: str,
    said: list[str],
    unsaid: list[str],
) -> None:
    """The run-time check for a test that serves, through the real fixture
    and a real conformance scenario in an inner run. With no fault it
    passes. With its server composed without the ``store:`` block it fails
    where that server first opens its data directory, before any SQLite
    store is built (``served.nothing_opened_under``, which ``serve`` enters
    on PostgreSQL), and again at teardown, as an application that was
    never driven. With
    nothing marked as the test's, so that the blocks its server entered
    count for nobody, it passes its body and fails at teardown as one whose
    application was not driven."""
    completed, reported = _inner(
        SERVED, tmp_path, {} if fault is None else {backend_faults.FAULT_ENV: fault}
    )
    output = completed.stdout + completed.stderr
    expected = pytest.ExitCode.OK if fault is None else pytest.ExitCode.TESTS_FAILED
    assert completed.returncode == expected, output
    # Part by part: the inner run's summary also counts a warning of a
    # dependency's.
    assert all(part in completed.stdout for part in summary.split(", ")), output
    assert all(text in reported for text in said), reported
    assert not any(text in reported for text in unsaid), reported
    if fault is None:
        assert reported == "", reported


def test_a_served_case_is_judged_by_its_applications_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The served rule, application by application: each must have entered
    a block for the test, whatever the fixture's own stores were admitted
    for; in a test the inventory marks ``sends-nothing`` none may have,
    one driven beside one idle included."""
    name = "tests/conformance/test_x.py::test_y"
    driven, idle = ("a", True), ("b", False)
    assert admission_problem(name, 0, [driven]) is None
    assert "['b'] entered no block" in str(admission_problem(name, 7, [driven, idle]))
    assert "on the test's behalf" in str(admission_problem(name, 7, [idle]))
    monkeypatch.setattr(catalogue_fixture, "_sends_nothing", lambda: frozenset({name}))
    assert admission_problem(name, 0, [idle]) is None
    assert "['a'] entered a store block" in str(admission_problem(name, 0, [driven]))
    assert "['a'] entered a store block" in str(
        admission_problem(name, 0, [driven, idle])
    )


@pytest.mark.postgres
@pytest.mark.parametrize("relabelled", [False, True], ids=["both", "store-free"])
def test_a_test_relabelled_store_free_that_opens_sqlite_fails(
    postgres_server: object, tmp_path: Path, relabelled: bool
) -> None:
    """The store-free check, through the real fixture: the SQLite case
    of a converted test writes its rows to SQLite and passes. In an
    inventory that calls the test store-free, it fails on the refused
    open. A converted test is used, not a pending one, so that the proof
    outlives the conversions."""
    inventory = tmp_path / "inventory.txt"
    lines = catalogue_fixture.INVENTORY.read_text(encoding="utf-8").splitlines()
    assert f"{IDENTITY} both" in lines
    if relabelled:
        lines = [
            f"{IDENTITY} store-free" if line == f"{IDENTITY} both" else line
            for line in lines
        ]
    inventory.write_text("\n".join(lines) + "\n", encoding="utf-8")
    completed, reported = _inner(
        ON_SQLITE, tmp_path, {backend_faults.INVENTORY_ENV: str(inventory)}
    )
    output = completed.stdout + completed.stderr
    if not relabelled:
        assert completed.returncode == 0, output
        assert "1 passed" in completed.stdout and reported == "", output
        return
    assert completed.returncode == pytest.ExitCode.TESTS_FAILED, output
    assert "this test may not reach SQLite" in reported, reported
    assert "the inventory marks this test store-free" in reported, reported
