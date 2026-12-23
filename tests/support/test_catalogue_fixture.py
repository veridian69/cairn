"""PostgreSQL catalogue fixture checks."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from cairn.catalogue import postgres_store
from cairn.catalogue.audit import (
    ZERO_HASH,
    ActionKind,
    AuditDraft,
    ChainKind,
    Outcome,
    Scope,
    ScopeSegment,
)
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import CatalogueTransactions
from cairn.catalogue.verification import VerificationError
from support.catalogue_fixture import (
    REBUILD_WRITE_IDLE_MS,
    STATEMENT_LOG_ENV,
    Catalogue,
    CheckedStore,
    _CheckedResult,
    is_octets_call,
    octets_columns,
    select_items,
    statement_log_directory,
)
from support.pg_catalogue import Leases
from support.store import Unregistered, catalogue_store
from support.tamper import connect as pg_connect

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)


def _draft(reason_code: str) -> AuditDraft:
    return AuditDraft(
        chain_kind=ChainKind.INSTANCE,
        chain_identity=str(INSTANCE_ID),
        principal_id=None,
        credential_verifier_id=None,
        grant_id=None,
        action_kind=ActionKind.SYSTEM,
        action_code="catalogue-check",
        source_scope=None,
        requested_scope=None,
        target_scope=None,
        outcome=Outcome.ALLOW,
        reason_code=reason_code,
        affected_assertion_ids=(),
        affected_fact_ids=(),
        affected_evidence_ids=(),
        affected_grant_ids=(),
        classification_transition=None,
        trust_transition=None,
        evidence_reference=None,
        evidence_digest=None,
        correlation_id=UUID("22222222-2222-4222-8222-222222222222"),
        idempotency_key=None,
        mutation_id=None,
        command_digest=None,
        replay_of_mutation_id=None,
        safe_request_fingerprint=None,
    )


def _populate(catalogue: Catalogue, name: str) -> None:
    store = catalogue.store(name)
    with store.write() as connection:
        connection.execute(
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)",
            ("local", canonical_timestamp(NOW)),
        )
        connection.execute(
            "INSERT INTO audit_heads "
            "(chain_kind, chain_identity, last_sequence, last_hash) "
            "VALUES ('realm', ?, 0, ?)",
            ("local", ZERO_HASH),
        )
        connection.commit()
    ids: Iterator[UUID] = iter(
        UUID(f"3333333{n}-3333-4333-8333-333333333333") for n in range(10)
    )
    transactions = CatalogueTransactions(
        catalogue_store(catalogue.path(name)),
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=lambda: next(ids),
    )
    transactions.append_audit(_draft("first_check"))
    transactions.append_audit(
        replace(
            _draft("realm_check"),
            chain_kind=ChainKind.REALM,
            chain_identity="local",
            source_scope=Scope(realm="local", segments=()),
            requested_scope=Scope(
                realm="local",
                segments=(ScopeSegment(kind="job", identifier="job/1"),),
            ),
        )
    )


def test_create_store_and_verify(catalogue: Catalogue) -> None:
    catalogue.create("main", INSTANCE_ID, NOW)
    store = catalogue.store("main")
    assert catalogue.store("main") is store
    assert catalogue_store(catalogue.path("main")) is store
    identity = store.describe()
    assert (identity.backend, identity.instance_id) == (
        "postgres",
        str(INSTANCE_ID),
    )
    assert catalogue.verify("main", INSTANCE_ID).event_count == 0


def test_the_path_helper_gets_the_fixtures_store_before_anything_asked_for_it(
    catalogue: Catalogue,
) -> None:
    """The path resolves before the fixture is asked for its store."""
    catalogue.create("main", INSTANCE_ID, NOW)
    found = catalogue_store(catalogue.path("main"))
    assert found.describe().instance_id == str(INSTANCE_ID)
    assert catalogue.store("main") is found


def _at_once[T](ask: Callable[[], T], threads: int = 4) -> list[T]:
    """What ``ask`` gives each of ``threads`` threads that call it together."""
    barrier = threading.Barrier(threads)

    def together() -> T:
        barrier.wait(timeout=30)
        return ask()

    with ThreadPoolExecutor(threads) as pool:
        asked = [pool.submit(together) for _ in range(threads)]
        return [one.result() for one in asked]


@pytest.mark.postgres
def test_threads_that_ask_first_together_get_one_store(catalogue: Catalogue) -> None:
    catalogue.create("main", INSTANCE_ID, NOW)
    path = catalogue.path("main")
    stores = _at_once(lambda: catalogue_store(path))
    assert {id(store) for store in stores} == {id(catalogue.store("main"))}
    assert stores[0].describe().instance_id == str(INSTANCE_ID)


@pytest.mark.postgres
def test_no_other_thread_builds_a_store_while_a_lease_is_released(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One built between the close and the release would hold a lost lease."""
    catalogue.create("main", INSTANCE_ID, NOW)
    catalogue.store("main")
    release = catalogue._leases.release
    entered: list[bool] = []

    def try_the_lock() -> None:
        # What ``store`` holds while it builds, asked for by another thread.
        entered.append(catalogue._building.acquire(blocking=False))
        if entered[-1]:
            catalogue._building.release()

    def released(login: Any) -> None:
        other = threading.Thread(target=try_the_lock)
        other.start()
        other.join()
        release(login)

    monkeypatch.setattr(catalogue._leases, "release", released)
    catalogue.reopen("main")
    assert entered == [False]


@pytest.mark.postgres
def test_threads_that_ask_first_together_get_one_lease(
    catalogue: Catalogue, postgres_leases: Leases
) -> None:
    """Without the store's own lock above it: ``timed`` and the rebuild ask
    for the lease directly."""
    catalogue.create("main", INSTANCE_ID, NOW)
    login = catalogue.database("main").app.login()
    leases = _at_once(lambda: postgres_leases.lease(login))
    assert len({id(lease) for lease in leases}) == 1
    leases[0].check()


def test_the_path_helper_survives_a_copy(catalogue: Catalogue) -> None:
    """Copying closes the source's store; both paths still give a store of
    the fixture, the copy's before ``store()`` was called on it."""
    catalogue.create("main", INSTANCE_ID, NOW)
    _populate(catalogue, "main")
    before = catalogue_store(catalogue.path("main"))
    catalogue.copy("main", "second")
    for name in ("second", "main"):
        found = catalogue_store(catalogue.path(name))
        assert found.describe().instance_id == str(INSTANCE_ID)
        assert catalogue.store(name) is found
    assert catalogue.store("main") is not before
    catalogue.release("second")
    # A released path no longer resolves.
    with pytest.raises(Unregistered):
        catalogue_store(catalogue.path("second"))


@pytest.mark.postgres
def test_the_verifier_and_the_rebuild_read_under_the_rule(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the verifier reads passes the per-column rule like any other
    read: its statements reach the checking result."""
    catalogue.create("main", INSTANCE_ID, NOW)
    _populate(catalogue, "main")
    checked: list[str] = []
    real = _CheckedResult.__init__

    def recording(self: Any, result: Any, sql: str, blobs: Any) -> None:
        checked.append(sql)
        real(self, result, sql, blobs)

    monkeypatch.setattr(_CheckedResult, "__init__", recording)
    history = "SELECT version, name, sql_sha256 FROM schema_migrations ORDER BY version"
    catalogue.verify("main", INSTANCE_ID)
    assert history in checked and len(checked) > 10
    checked.clear()
    catalogue.rebuild_scope_index("main", INSTANCE_ID)
    assert history in checked and "DELETE FROM audit_scope_index" in checked


def test_copy_of_a_populated_catalogue_verifies_clean(catalogue: Catalogue) -> None:
    catalogue.create("source", INSTANCE_ID, NOW)
    _populate(catalogue, "source")
    catalogue.copy("source", "copy")
    assert catalogue.verify("copy", INSTANCE_ID).event_count == 2
    assert catalogue.verify("source", INSTANCE_ID).event_count == 2
    assert catalogue.store("copy") is not catalogue.store("source")


def test_rebuild_scope_index(catalogue: Catalogue) -> None:
    catalogue.create("main", INSTANCE_ID, NOW)
    _populate(catalogue, "main")
    with catalogue.store("main").write() as connection:
        connection.execute("DELETE FROM audit_scope_index")
        connection.commit()
    with pytest.raises(VerificationError) as caught:
        catalogue.verify("main", INSTANCE_ID)
    assert caught.value.code == "scope_index_invalid"
    assert catalogue.rebuild_scope_index("main", INSTANCE_ID).event_count == 2
    assert catalogue.verify("main", INSTANCE_ID).event_count == 2


@pytest.mark.postgres
def test_the_rebuild_runs_with_a_write_idle_allowance(
    catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebuild re-verifies the whole catalogue inside its write
    transaction: its store asks the server for the offline allowance, while
    the store the tests write through keeps the wait bound."""
    catalogue.create("main", INSTANCE_ID, NOW)
    _populate(catalogue, "main")
    writes: list[str] = []
    real = postgres_store._send

    def recording(pgconn: Any, text: bytes, *rest: Any) -> list[Any]:
        if text.startswith(b"BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE"):
            writes.append(text.decode())
        return real(pgconn, text, *rest)

    monkeypatch.setattr(postgres_store, "_send", recording)
    assert catalogue.rebuild_scope_index("main", INSTANCE_ID).event_count == 2
    with catalogue.store("main").write():
        pass
    idle = "idle_in_transaction_session_timeout = "
    assert [text.split(idle)[1].split(";")[0] for text in writes] == [
        str(REBUILD_WRITE_IDLE_MS),
        "6000",
    ]


def test_an_unmarked_case_gets_no_catalogue(request: pytest.FixtureRequest) -> None:
    """A dynamic fixture request without the marker fails before a server starts."""
    with pytest.raises(pytest.fail.Exception, match="requires a postgres-marked case"):
        request.getfixturevalue("catalogue")


@pytest.mark.postgres
def test_a_postgres_store_is_really_cairn_app(catalogue: Catalogue) -> None:
    catalogue.create("main", INSTANCE_ID, NOW)
    store = catalogue.store("main")
    database = catalogue.database("main")
    with store.read() as connection:
        connection.execute("SELECT instance_id FROM catalogue_metadata").fetchall()
        with pg_connect(database.conninfo()) as probe:
            users = probe.execute(
                "SELECT usename::text FROM pg_catalog.pg_stat_activity "
                "WHERE datname = %s AND backend_type = 'client backend' "
                "AND pid <> pg_catalog.pg_backend_pid()",
                (database.dbname,),
            ).fetchall()
    assert users and {user for (user,) in users} == {"cairn_app"}


@pytest.mark.postgres
def test_the_wrapper_admits_a_blob_column_by_provenance(catalogue: Catalogue) -> None:
    catalogue.create("main", INSTANCE_ID, NOW)
    store = catalogue.store("main")
    assert isinstance(store, CheckedStore)
    with store.read() as connection:
        rows = connection.execute(
            "SELECT version, name, sql_sha256 FROM schema_migrations ORDER BY version"
        ).fetchall()
    assert len(rows) == 4 and type(rows[0][2]) is bytes
    # The 27 binary columns exclude the seven UTF-8 text columns.
    assert len(catalogue._blobs["main"]) == 27


class _PgResult:
    def __init__(self, provenance: list[tuple[int, int]]) -> None:
        self._provenance = provenance
        self.nfields = len(provenance)

    def ftable(self, index: int) -> int:
        return self._provenance[index][0]

    def ftablecol(self, index: int) -> int:
        return self._provenance[index][1]


class _Result:
    rowcount = 1
    description = None

    def __init__(self, rows: list[tuple[Any, ...]], provenance: list[tuple[int, int]]):
        self._rows = rows
        self._result = _PgResult(provenance)

    def fetchone(self) -> Any:
        return self._rows[0]

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._rows)


_BLOB = (1000, 3)
_TEXT = (1000, 2)


def _checked(sql: str, row: tuple[Any, ...], provenance: list[tuple[int, int]]) -> Any:
    return _CheckedResult(
        _Result([row], provenance), sql, frozenset({_BLOB})
    ).fetchall()


def test_the_wrapper_refuses_a_stray_bytes_value() -> None:
    with pytest.raises(pytest.fail.Exception, match="bytes read from column 0"):
        _checked("SELECT body || x FROM facts", (b"x",), [(0, 0)])
    with pytest.raises(pytest.fail.Exception):
        _checked("SELECT body FROM facts", (b"x",), [_TEXT])


def test_the_wrapper_admits_a_blob_column_and_an_octets_column() -> None:
    assert _checked("SELECT digest FROM t", (b"d",), [_BLOB]) == [(b"d",)]
    assert _checked("SELECT cairn.octets(body) AS b FROM t", (b"x",), [(0, 0)]) == [
        (b"x",)
    ]


def test_one_admitted_column_does_not_excuse_another() -> None:
    sql = "SELECT cairn.octets(body), cairn.octets(a) || b FROM t"
    with pytest.raises(pytest.fail.Exception, match="column 1"):
        _checked(sql, (b"x", b"y"), [(0, 0), (0, 0)])
    with pytest.raises(pytest.fail.Exception, match="column 0"):
        _checked("SELECT body, digest FROM t", (b"x", b"d"), [_TEXT, _BLOB])


def test_an_octets_item_after_an_expanding_item_is_placed_by_the_results_width() -> (
    None
):
    star = ["m.*", "cairn.octets(m.body) AS raw"]
    # m.* is two columns here: the octets item is result column 2, not 1.
    assert octets_columns(star, 3) == {2}
    assert octets_columns(["cairn.octets(a)", "*", "cairn.octets(b)"], 5) == {0, 4}
    assert octets_columns(["a", "cairn.octets(b)"], 2) == {1}
    # Unknown or impossible widths and two expansions admit nothing.
    assert octets_columns(star, None) == frozenset()
    assert octets_columns(star, 0) == frozenset()
    assert octets_columns(["a.*", "b.*", "cairn.octets(c)"], 9) == frozenset()
    assert octets_columns(["a", "cairn.octets(b)"], 3) == frozenset()
    assert octets_columns(None, 2) == frozenset()


def test_an_octets_item_does_not_excuse_a_column_of_an_expanded_item() -> None:
    """``m.*`` gives two columns, the second bytes that are no BLOB; the
    octets item after it is the third column and excuses only itself."""
    sql = "SELECT m.*, cairn.octets(m.body) AS raw FROM m"
    with pytest.raises(pytest.fail.Exception, match="bytes read from column 1"):
        _checked(sql, ("a", b"stray", b"raw"), [_TEXT, (0, 0), (0, 0)])
    assert _checked(sql, ("a", "text", b"raw"), [_TEXT, _TEXT, (0, 0)])


def test_the_select_list_splitter() -> None:
    assert select_items("SELECT a, valid_from, from_b, c FROM t") == [
        "a",
        "valid_from",
        "from_b",
        "c",
    ]
    assert select_items("SELECT a, f(b, c), 'x,y' FROM t WHERE d = ','") == [
        "a",
        "f(b, c)",
        "'x,y'",
    ]
    assert select_items("INSERT INTO t VALUES (1)") is None
    assert is_octets_call("cairn.octets(body)")
    assert is_octets_call("cairn.octets(p.body) AS body")
    assert not is_octets_call("cairn.octets(a)=cairn.octets(b)")
    assert not is_octets_call("octets(body)")


@pytest.mark.postgres
def test_the_wrapper_keeps_the_producer_in_the_statement_log(
    catalogue: Catalogue, tmp_path: Any
) -> None:
    """The fixture's wrapper sits between a producer and the store; the
    statement log must still name the producer under src/cairn."""
    import json

    log = tmp_path / "statement-log"
    log.mkdir(mode=0o700)
    catalogue.statement_log = log
    catalogue.create("main", INSTANCE_ID, NOW)
    _populate(catalogue, "main")
    catalogue.store("main").close()
    lines = [
        json.loads(line)
        for path in log.glob("pg-statements-*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    producers = {entry["frames"][0][0] for entry in lines if entry["frames"]}
    assert "src/cairn/catalogue/transactions.py" in producers
    assert all(entry["frames"] for entry in lines if "audit_events" in entry["text"])


@pytest.mark.postgres
def test_the_fixture_honours_the_statement_log_variable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, pytestconfig: pytest.Config
) -> None:
    """With ``CAIRN_TEST_PG_STATEMENT_LOG`` set, a store the fixture builds
    logs what it executes inside a directory of its own under it; unset,
    there is none."""
    import json

    from support.postgres import server_for

    monkeypatch.delenv(STATEMENT_LOG_ENV, raising=False)
    assert statement_log_directory() is None
    parent = tmp_path / "log-parent"
    monkeypatch.setenv(STATEMENT_LOG_ENV, str(parent))
    directory = statement_log_directory()
    assert directory is not None and directory.parent == parent
    assert directory.stat().st_mode & 0o777 == 0o700
    root = tmp_path / "catalogues"
    root.mkdir()
    built = Catalogue(
        root,
        statement_log=directory,
        server=server_for(pytestconfig, "catalogue"),
    )
    try:
        built.create("main", INSTANCE_ID, NOW)
        with built.store("main").read() as connection:
            connection.execute("SELECT instance_id FROM catalogue_metadata").fetchone()
    finally:
        built.close()
    lines = [
        json.loads(line)
        for path in directory.glob("pg-statements-*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(lines) == 1
    assert "catalogue_metadata" in lines[0]["text"]


class _RecordingServer:
    """The real server, whose drops are recorded and fail for the databases
    in ``failing``."""

    def __init__(self, server: Any) -> None:
        self._server = server
        self.failing: set[str] = set()
        self.asked: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._server, name)

    def drop_database(self, name: str) -> None:
        self.asked.append(name)
        if name in self.failing:
            raise RuntimeError(f"cannot drop {name}")
        self._server.drop_database(name)


@pytest.mark.postgres
def test_close_attempts_every_drop_and_raises_the_first_failure(
    pytestconfig: pytest.Config, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drop that fails, or a store that does not close, leaves no other
    database behind; what could not be dropped is dropped by a later close."""
    from support.postgres import server_for

    root = tmp_path / "catalogues"
    root.mkdir()
    server = _RecordingServer(server_for(pytestconfig, "catalogue"))
    built = Catalogue(root, server=server)
    names = ["a", "b", "c", "d"]
    for name in names:
        built.create(name, INSTANCE_ID, NOW)
    databases = [built.database(name).dbname for name in names]
    try:
        server.failing = {databases[0], databases[2]}
        with pytest.raises(RuntimeError) as raised:
            built.close()
        assert server.asked == databases
        assert str(raised.value) == f"cannot drop {databases[0]}"
        assert raised.value.__notes__ == [
            f"also failed in clean-up: RuntimeError: cannot drop {databases[2]}"
        ]

        server.failing.clear()
        server.asked.clear()
        store = built.store("a")
        close = store.close

        def then_fails() -> None:
            close()
            raise RuntimeError("the store did not close")

        monkeypatch.setattr(store, "close", then_fails)
        with pytest.raises(RuntimeError, match="^the store did not close$"):
            built.close()
        assert server.asked == [databases[0], databases[2]]

        built.create("e", INSTANCE_ID, NOW)
        databases.append(built.database("e").dbname)
        root.rename(tmp_path / "gone")
        with pytest.raises(FileNotFoundError):
            built.close()
        assert server.asked[-1] == databases[-1]
        root.mkdir()
    finally:
        server.failing.clear()
        built.close()
    with pg_connect(server.public().conninfo()) as admin:
        left = admin.execute(
            "SELECT datname FROM pg_database WHERE datname = ANY(%s)", (databases,)
        ).fetchall()
    assert left == []
