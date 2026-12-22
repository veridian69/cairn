"""Catalogue row and runtime admission checks for the PostgreSQL fixture."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import xml.etree.ElementTree as ElementTree
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID

import pytest

from support import (
    backend_faults,
    catalogue_fixture,
    catalogue_rows,
    pg_inventory,
    tamper,
)
from support.catalogue_fixture import Catalogue, FileOpenRefused, admission_problem
from support.catalogue_rows import utf8
from support.pg_catalogue import UTF8_BYTES_COLUMNS
from support.postgres import REQUIRE_ENV, RUN_ID_ENV
from support.store import Unregistered, catalogue_store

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


def test_the_path_identifies_a_fixture_catalogue(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    path = tmp_path / "data"
    catalogue_rows.create_at(path, INSTANCE_ID, NOW)
    assert list(path.iterdir()) == []
    assert catalogue_store(path).describe().backend == "postgres"
    tables = catalogue_rows.tables(path)
    assert {"facts", "audit_events", "grants"} <= set(tables)
    assert "instance_gate" in tables
    assert tables == sorted(tables)


@pytest.mark.postgres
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
def test_a_bytea_result_with_no_origin_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A ``UNION`` of one of the seven reports no origin, so its value
    cannot be decoded by provenance. Plain columns keep their type."""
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
def test_a_helper_requires_a_registered_catalogue(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    path = tmp_path / "data"
    catalogue_rows.create_at(path, INSTANCE_ID, NOW)
    _seed(path)
    assert catalogue_rows.rows(path, "SELECT body FROM facts") == [(BODY,)]

    missing = tmp_path / "unregistered"
    missing.mkdir()
    with pytest.raises(Unregistered):
        catalogue_rows.rows(missing, "SELECT 1")
    with pytest.raises(Unregistered), catalogue_rows.write(missing):
        pytest.fail("an unregistered write was admitted")
    with pytest.raises(Unregistered):
        catalogue_store(missing)

    catalogue.release(str(path.resolve()))
    with pytest.raises(Unregistered):
        catalogue_rows.rows(path, "SELECT 1")


def test_a_transient_file_under_a_scoped_directory_is_refused(tmp_path: Path) -> None:
    """``opens``: a file created, written and unlinked under the directory
    leaves it empty, which the old after-the-fact check accepted; each open
    is refused where it is made, in its own thread, and recorded though the
    opener swallowed the failure. Test path and descriptor-relative opens.
    A sibling directory remains usable."""
    data, beside = tmp_path / "data", tmp_path / "beside"
    data.mkdir()
    beside.mkdir()
    failures: list[BaseException] = []

    def by_descriptor() -> Any:
        directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return os.fdopen(
                os.open(
                    "data/scratch", os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=directory
                ),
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

    with FileOpenRefused(data) as refusal:
        thread = threading.Thread(target=transient)
        thread.start()
        thread.join()
        (beside / "allowed").write_text("x")
    assert [type(f) for f in failures] == [pytest.fail.Exception] * 2
    assert len(refusal.refused) == 2
    assert refusal.refused == [str(data / "scratch")] * 2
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
    with FileOpenRefused(root / "data") as refusal:
        failures = _through(root, "data/scratch")
    assert [type(f) for f in failures] == [pytest.fail.Exception]
    assert refusal.refused == [str(root / "data" / "scratch")]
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
    with FileOpenRefused(here / "data") as refusal:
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
    with FileOpenRefused(root / "data") as refusal:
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
    with FileOpenRefused(here / "data") as refusal:
        assert _through(here, "link/../data/allowed") == []
    assert refusal.refused == []
    assert list((here / "data").iterdir()) == []


def test_os_open_is_wrapped_only_while_a_scoped_guard_is_entered() -> None:
    """The last scoped guard restores the original descriptor-relative open."""
    original = os.open
    with FileOpenRefused(Path("/nonexistent-a")):
        wrapped = os.open
        assert wrapped is not original
        with FileOpenRefused(Path("/nonexistent-b")):
            assert os.open is wrapped
        assert os.open is wrapped
    assert os.open is original


# --- The run-time check, through the fixture, on real converted tests ------

# One converted test of a checked package, its PostgreSQL case.
CONVERTED = (
    "tests/authority/test_gate.py::"
    "test_root_grant_manage_finds_the_live_realm_root_grant"
)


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
            catalogue_fixture.CAPTURE_MISSES_ENV,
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


class Counts(NamedTuple):
    """The counts of one inner run's JUnit report. A case that fails and
    then errors in its teardown counts as two tests. One that passes and
    then errors counts as one, as an error in set-up does: the error's own
    text, "failed on teardown", tells the two apart."""

    tests: int
    failures: int
    errors: int
    skipped: int = 0


PASSED = Counts(tests=1, failures=0, errors=0)
ONE_ERROR = Counts(tests=1, failures=0, errors=1)
SKIPPED = Counts(tests=1, failures=0, errors=0, skipped=1)
SKIPPED_AND_ERROR = Counts(tests=1, failures=0, errors=1, skipped=1)
FAILED_AND_ERROR = Counts(tests=2, failures=1, errors=1)


def _inner(
    node: str, tmp_path: Path, extra: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], Counts, str]:
    """One inner pytest run of ``node`` with ``support.backend_faults``
    loaded, as the suite loads its plugins, and its PostgreSQL server of
    its own, in ``_inner_environment(extra)``. Returns the run, its counts
    and the text of every failure and error it reports, both from its JUnit
    report: the summary line also counts warnings, a dependency's among
    them."""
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
    (suite,) = ElementTree.parse(report).getroot().iter("testsuite")
    counts = Counts(**{name: int(suite.attrib[name]) for name in Counts._fields})
    reported = " ".join(
        f"{child.get('message', '')} {child.text or ''}"
        for case in suite.iter("testcase")
        for child in case
        if child.tag in ("failure", "error", "skipped")
    )
    return completed, counts, reported


# The PostgreSQL server fixture is asked for so that this test skips, or
# fails under the gate, as every PostgreSQL test does when Docker is
# missing; the inner run starts a server of its own.
@pytest.mark.postgres
@pytest.mark.parametrize(
    ("fault", "expected_counts", "said", "unsaid"),
    [
        (None, PASSED, [], []),
        (
            "fallback",
            FAILED_AND_ERROR,
            ["outside every active PostgreSQL fixture", "sent nothing"],
            [],
        ),
        (
            "skip-body",
            ONE_ERROR,
            ["failed on teardown", "sent nothing through the store it was handed"],
            [],
        ),
        (
            "skip-late",
            SKIPPED_AND_ERROR,
            ["failed on teardown", "it was handed a PostgreSQL catalogue and skipped"],
            ["sent nothing"],
        ),
        (
            "xfail-late",
            SKIPPED_AND_ERROR,
            ["failed on teardown", "it was handed a PostgreSQL catalogue and skipped"],
            ["sent nothing"],
        ),
        (
            "xfail-mark-late",
            SKIPPED_AND_ERROR,
            ["failed on teardown", "it was handed a PostgreSQL catalogue and skipped"],
            ["sent nothing"],
        ),
        (
            "skip-setup",
            SKIPPED_AND_ERROR,
            ["failed on teardown", "it was handed a PostgreSQL catalogue and skipped"],
            ["sent nothing"],
        ),
    ],
    ids=[
        "no fault",
        "fallback",
        "skip-body",
        "skip-late",
        "xfail-late",
        "xfail-mark-late",
        "skip-setup",
    ],
)
def test_the_fixture_fails_a_converted_test_that_falls_back_or_sends_nothing(
    postgres_server: object,
    tmp_path: Path,
    fault: str | None,
    expected_counts: Counts,
    said: list[str],
    unsaid: list[str],
) -> None:
    """Exercise the actual fixture, an unregistered path, and an unused store."""
    completed, counts, reported = _inner(
        CONVERTED, tmp_path, {} if fault is None else {backend_faults.FAULT_ENV: fault}
    )
    output = completed.stdout + completed.stderr
    expected = pytest.ExitCode.OK if fault is None else pytest.ExitCode.TESTS_FAILED
    assert completed.returncode == expected, output
    assert counts == expected_counts, output
    assert all(text in reported for text in said), reported
    assert not any(text in reported for text in unsaid), reported
    if fault is None:
        assert reported == "", reported


@pytest.mark.parametrize("required", [False, True], ids=["free", "required"])
def test_a_converted_test_without_docker_skips_and_is_not_judged(
    tmp_path: Path, required: bool
) -> None:
    """Without a server the fixture itself skips, before it hands anything
    over: the rule against a skip does not reach that case. Where PostgreSQL
    is required the fixture fails instead."""
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text("#!/bin/sh\nexit 1\n")
    docker.chmod(0o700)
    extra = {"PATH": f"{docker.parent}{os.pathsep}{os.environ['PATH']}"}
    completed, counts, reported = _inner(
        CONVERTED, tmp_path, extra | ({REQUIRE_ENV: "1"} if required else {})
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode == (1 if required else 0), output
    assert counts == (ONE_ERROR if required else SKIPPED), output
    assert "unavailable: docker_unavailable" in reported
    assert "was handed" not in reported and "on teardown" not in reported


# One converted conformance scenario, its PostgreSQL case on one transport:
# it serves, so its server owns the database (``support.served``).
SERVED = (
    "tests/conformance/test_auth_scenarios.py::"
    "test_auth_01_valid_credential_and_matching_grant_permit[rest]"
)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("fault", "expected_counts", "said", "unsaid"),
    [
        (None, PASSED, [], []),
        (
            "unserved",
            FAILED_AND_ERROR,
            ["under a guarded directory"],
            [],
        ),
        (
            "undriven",
            ONE_ERROR,
            [
                "failed on teardown",
                "entered no block of its PostgreSQL store on the test's behalf",
            ],
            [],
        ),
    ],
    ids=["no fault", "unserved", "undriven"],
)
def test_the_fixture_fails_a_served_test_that_opens_data_or_is_not_driven(
    postgres_server: object,
    tmp_path: Path,
    fault: str | None,
    expected_counts: Counts,
    said: list[str],
    unsaid: list[str],
) -> None:
    """Exercise the serving data-path check and application admission check."""
    completed, counts, reported = _inner(
        SERVED, tmp_path, {} if fault is None else {backend_faults.FAULT_ENV: fault}
    )
    output = completed.stdout + completed.stderr
    expected = pytest.ExitCode.OK if fault is None else pytest.ExitCode.TESTS_FAILED
    assert completed.returncode == expected, output
    assert counts == expected_counts, output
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
@pytest.mark.parametrize("relabelled", [False, True], ids=["postgres", "store-free"])
def test_a_test_relabelled_store_free_cannot_acquire_postgres(
    postgres_server: object, tmp_path: Path, relabelled: bool
) -> None:
    """The store-free guard covers fixture setup in the actual test runner."""
    inventory = tmp_path / "inventory.txt"
    lines = catalogue_fixture.INVENTORY.read_text(encoding="utf-8").splitlines()
    assert f"{CONVERTED} postgres" in lines
    if relabelled:
        lines = [
            f"{CONVERTED} store-free" if line == f"{CONVERTED} postgres" else line
            for line in lines
        ]
    inventory.write_text("\n".join(lines) + "\n", encoding="utf-8")
    completed, counts, reported = _inner(
        CONVERTED, tmp_path, {backend_faults.INVENTORY_ENV: str(inventory)}
    )
    expected = pytest.ExitCode.TESTS_FAILED if relabelled else pytest.ExitCode.OK
    assert completed.returncode == expected, completed.stdout + completed.stderr
    if relabelled:
        assert "store use is refused by the store-free inventory entry" in reported
    else:
        assert counts == PASSED and reported == ""
