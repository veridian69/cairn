"""The server on its owned store (plan slice 4, PR D, Steps 3 and 7; design
note, section 3 with G3, G4, C2, C3 and C4).

On PostgreSQL, a server composed from a ``store:`` config: it starts,
serves an authenticated write and read, refuses a second server, refuses
to start on each kind of start-up refusal, stops on a lost lease, and
releases its lease at shutdown whatever the pool does. Every server here
logs in as ``cairn_app``. The catalogue is provisioned and bootstrapped
offline first; each offline command takes and releases its own lease, so
none is held when the server takes its own.

The tests cover the admission probe, single-use lifespan, lease release
under cancellation and how each transport renders a closed server handle (C4).
"""

from __future__ import annotations

import asyncio
import gc
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, redirect_stderr
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import anyio
import httpx
import httpx2
import psycopg
import pytest
import uvloop
import yaml
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient, Response
from psycopg import sql
from support import catalogue_rows, served
from support.catalogue_fixture import Catalogue
from support.pg_custody import canary_in, diagnostics_probe
from support.pg_tools import postgres_tools
from support.postgres import MAINTENANCE_DB, PostgresDatabase, PostgresLogin
from support.served import lease_free
from support.tamper import connect as pg_connect

import cairn.projection.embedding as embedding_module
import cairn.projection.pg_index as pg_index_module
import cairn.runtime.composition as composition
from cairn.authority import recall_pipeline
from cairn.bootstrap.procedures import bootstrap_realm, recover_realm
from cairn.catalogue import pg_migration, postgres_store
from cairn.catalogue.audit import Classification, Scope, ScopeSegment
from cairn.catalogue.migration_common import Current
from cairn.catalogue.pg_lease import PostgresLease
from cairn.catalogue.pg_migration import LEASE_KEY, initialise_instance
from cairn.catalogue.pg_privileges import apply_privileges
from cairn.catalogue.pg_statements import packaged_registry
from cairn.catalogue.postgres_store import PostgresStore
from cairn.catalogue.store import StoreError, StoreFenced
from cairn.catalogue.transactions import CatalogueTransactions
from cairn.catalogue.verification import VerificationError, verify_store
from cairn.client import ConnectionStatus, DiagnosticEmbeddingDrift, MemoryClient
from cairn.evidence.delivery import deliver_evidence_outbox
from cairn.evidence.pg_attic import PostgresAttic
from cairn.operations import derive_descriptors
from cairn.operations.metrics import Metrics
from cairn.projection import semantic_evidence
from cairn.projection.adapter import FactProjected, ProjectedFactState, ProjectionFailed
from cairn.projection.embedding import EMBEDDING_CANARIES, EmbeddingError, Forbidden
from cairn.projection.memory import MemoryIndex
from cairn.projection.models import resolve_embedding_recipe
from cairn.projection.pg_index import (
    DeterministicEmbedder,
    PostgresIndex,
    deterministic_vector,
)
from cairn.runtime import cli, delivery, dreaming, dreaming_statements, ownership
from cairn.runtime.config import (
    CairnConfig,
    DeliveryConfig,
    DescriptorProviderConfig,
    DreamingConfig,
    DreamingStatementsConfig,
    HttpConfig,
    PathConfig,
    SemanticConfig,
    StoreConfig,
)
from cairn.runtime.delivery import run_delivery_loop
from cairn.runtime.lease import LeaseError
from cairn.runtime.logging import configure_logging
from cairn.runtime.ownership import Owned, ServingStore
from cairn.transports.mcp.mount import running_session_manager
from cairn.transports.mcp.server import IDEMPOTENCY_KEY_ARGUMENT
from cairn.transports.v1.paths import MCP_MOUNT_PATH

INSTANCE = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
REALM = "acme"
SCOPE = {"realm": REALM, "segments": [{"kind": "repository", "identifier": "r1"}]}
FACT = "The deploy pipeline uses kaniko."
MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --- Recorders ------------------------------------------------------------------


class Recorded:
    """The handles built, the log lines, the delivery loop's life."""

    def __init__(self) -> None:
        self.handles: list[ServingStore] = []
        self.log = StringIO()
        self.delivery: list[str] = []

    def events(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.getvalue().splitlines()]

    def named(self, event: str) -> list[dict[str, Any]]:
        return [line for line in self.events() if line["event"] == event]


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> Recorded:
    found = Recorded()
    logger = configure_logging(found.log)

    class Handle(ServingStore):
        def __init__(self) -> None:
            super().__init__()
            found.handles.append(self)

    async def delivery_loop(*arguments: object, **options: object) -> None:
        found.delivery.append("started")
        try:
            await anyio.sleep_forever()
        except anyio.get_cancelled_exc_class():
            found.delivery.append("cancelled")
            raise

    monkeypatch.setattr(composition, "ServingStore", Handle)
    monkeypatch.setattr(composition, "configure_logging", lambda stream: logger)
    monkeypatch.setattr(composition, "run_delivery_loop", delivery_loop)
    return found


@asynccontextmanager
async def _client(application: Any) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        yield client


async def _ingest(client: AsyncClient, token: str) -> Response:
    return await client.post(
        "/v1/ingest",
        content=json.dumps(
            {
                "scope": SCOPE,
                "classification": "internal",
                "source_type": "agent-claim",
                "facts": [{"body": FACT}],
            }
        ),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )


async def _instance(client: AsyncClient, token: str) -> Response:
    return await client.get(
        "/v1/instance", headers={"Authorization": f"Bearer {token}"}
    )


async def _mcp_ingest(client: AsyncClient, token: str) -> Response:
    return await client.post(
        MCP_MOUNT_PATH,
        content=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ingest",
                    "arguments": {
                        "scope": SCOPE,
                        "classification": "internal",
                        "source_type": "agent-claim",
                        "facts": [{"body": FACT}],
                        IDEMPOTENCY_KEY_ARGUMENT: str(uuid.uuid4()),
                    },
                },
            }
        ),
        headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
    )


def _bootstrap(config: CairnConfig, database: PostgresDatabase) -> str:
    """Bootstraps under the procedure's own lease and returns once that
    lease is free: the next owner takes it with a try-lock."""
    token = bootstrap_realm(
        config,
        realm_id=REALM,
        label="operator",
        clock=lambda: NOW,
        uuid_factory=uuid.uuid4,
        entropy=secrets.token_bytes,
    ).token
    lease_free(database)
    return token


def _internal_error(response: Response, retry: str = "never") -> None:
    """Foundation's correlated failure for an outcome that is not known."""
    body = response.json()
    failure = body["failure"]
    assert failure["code"] == "internal_error", body
    assert failure["retry"] == retry, body


def _unavailable(response: Response) -> None:
    """The correlated failure for a store that is not open (v2.0.2): the
    instance that restarts may serve the retry."""
    body = response.json()
    failure = body["failure"]
    assert failure["code"] == "dependency_unavailable", body
    assert failure["retry"] == "after-delay", body


# --- PostgreSQL -------------------------------------------------------------------


@pytest.fixture
def database(postgres_database: PostgresDatabase) -> PostgresDatabase:
    initialise_instance(postgres_database.owner.login(), INSTANCE, NOW)
    return postgres_database


@pytest.fixture
def admin(database: PostgresDatabase) -> Iterator[psycopg.Connection[Any]]:
    with pg_connect(database.conninfo(), autocommit=True) as connection:
        yield connection


def _config(tmp_path: Path, login: PostgresLogin) -> CairnConfig:
    root = tmp_path / f"config-{uuid.uuid4().hex[:8]}"
    (root / "data").mkdir(parents=True)
    password = root / "store-password"
    password.write_text(login.password + "\n", encoding="utf-8")
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=root / "data", credentials=root / "credentials"),
        store=StoreConfig(
            host=login.host,
            port=login.port,
            database=login.dbname,
            user=login.user,
            password_file=password,
            sslmode="disable",
        ),
    )


def _epoch(admin: psycopg.Connection[Any]) -> int:
    row = admin.execute("SELECT epoch FROM cairn.instance_gate").fetchone()
    assert row is not None
    return int(row[0])


def _lease_backend(admin: psycopg.Connection[Any]) -> int | None:
    row = admin.execute(
        "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted "
        "AND database = (SELECT oid FROM pg_database "
        "WHERE datname = current_database()) "
        "AND classid = %s::oid AND objid = %s::oid AND objsubid = 2",
        LEASE_KEY,
    ).fetchone()
    return None if row is None else int(row[0])


def _free(database: PostgresDatabase) -> None:
    """Once the last owner's session has ended nobody holds the lease:
    another can be taken at once."""
    lease_free(database)
    rival = PostgresLease(database.app.login(), run_id=uuid.uuid4())
    try:
        rival.acquire()
    finally:
        rival.release()


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_server_on_postgres_serves_an_authenticated_write_and_read(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    recorded: Recorded,
) -> None:
    config = _config(tmp_path, database.app)
    token = _bootstrap(config, database)
    before = _epoch(admin)
    application = composition.build_application(config)
    async with LifespanManager(application), _client(application) as client:
        assert _epoch(admin) == before + 1
        assert _lease_backend(admin) is not None
        ready = await client.get("/health/ready")
        written = await _ingest(client, token)
        read = await _instance(client, token)
        recalled = await _call(client, token, "rest", "recall", _recall("kaniko"))
        assert recorded.delivery == ["started"]
    assert ready.status_code == 200
    assert len(recalled["hits"]) == 1, recalled
    # Semantic search is off: no request reached the query-vector wait.
    (recall_line,) = _completed(recorded, "memory_recall")
    assert set(recall_line) == _REQUEST_FIELDS
    assert written.status_code == 200, written.text
    assert written.json()["outcome"] == "committed"
    assert read.status_code == 200, read.text
    assert str(INSTANCE) in read.text
    assert recorded.delivery == ["started", "cancelled"]
    assert [line["event"] for line in recorded.events()][-1] == "runtime_stopped"
    assert list(config.paths.data.iterdir()) == []
    _free(database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_second_server_on_the_same_database_is_already_locked(
    tmp_path: Path, database: PostgresDatabase, recorded: Recorded
) -> None:
    first = composition.build_application(_config(tmp_path, database.app))
    second = composition.build_application(_config(tmp_path, database.app))
    async with LifespanManager(first):
        with pytest.raises(LeaseError) as caught:
            async with LifespanManager(second):
                pass
    assert caught.value.code == "already_locked"
    assert [
        line["failure_code"] for line in recorded.named("runtime_start_failed")
    ] == ["already_locked"]


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_lost_lease_closes_the_handle_stops_delivery_and_asks_to_exit(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lease backend terminated by the superuser: at the next beat the
    handle is closed, so every later store call through the graph is
    store_not_open before any SQL, a block obtained before and entered
    after included; the runtime is stopping; the delivery worker alone is
    cancelled; lease_lost is logged; request_exit is called. The process
    stays up until uvicorn exits, and the shutdown still runs."""
    monkeypatch.setattr(composition, "HEARTBEAT_INTERVAL_S", 0.05)
    config = _config(tmp_path, database.app)
    token = _bootstrap(config, database)
    asked = anyio.Event()
    application = composition.build_application(config, request_exit=asked.set)
    async with LifespanManager(application), _client(application) as client:
        (handle,) = recorded.handles
        early: AbstractContextManager[Any] = handle.write()
        written = await _ingest(client, token)
        assert written.status_code == 200, written.text
        pid = _lease_backend(admin)
        assert pid is not None
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        with anyio.fail_after(15):
            await asked.wait()
        assert recorded.delivery == ["started", "cancelled"]
        with pytest.raises(StoreError, match="^store_not_open$"):
            handle.describe()
        with pytest.raises(StoreError, match="^store_not_open$"):
            with early:
                pass
        ready = await client.get("/health/ready")
        refused = await _ingest(client, token)
        framed = await _mcp_ingest(client, token)
    assert ready.status_code == 503
    assert refused.status_code == 503
    _unavailable(refused)
    assert refused.headers.get("X-Correlation-ID") or refused.json()["failure"].get(
        "correlation_id"
    )
    # Frame authentication reads the store first: HTTP 503 there too.
    assert framed.status_code == 503
    _unavailable(framed)
    lost = recorded.named("lease_lost")
    assert lost == [
        {
            "event": "lease_lost",
            "instance_id": str(INSTANCE),
            "time": lost[0]["time"],
        }
    ]
    _free(database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_readiness_answers_not_ready_while_the_store_cannot_be_reached(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    recorded: Recorded,
) -> None:
    """Found on the v2.0.1 release candidate: with the server gone,
    /health/ready answered 200 until the heartbeat noticed. The store's
    pooled connections are ended and no new one is let in, while the lease
    connection is kept, so only the readiness probe can tell: not-ready,
    with the same body as any other, within the probe's bound; live stays
    200; once connections are let in again, ready again."""
    config = _config(tmp_path, database.app)
    application = composition.build_application(config)
    allow = sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS {}")
    name = database.app.login().dbname

    # From another database: a session cannot shut its own database.
    maintenance = pg_connect(database.conninfo(MAINTENANCE_DB), autocommit=True)

    def connections(allowed: bool) -> None:
        maintenance.execute(
            allow.format(
                sql.Identifier(name),
                sql.SQL("true" if allowed else "false"),
            )
        )

    try:
        async with LifespanManager(application), _client(application) as client:
            assert (await client.get("/health/ready")).status_code == 200
            lease_pid = _lease_backend(admin)
            assert lease_pid is not None
            connections(False)
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> %s AND pid <> pg_backend_pid()",
                (name, lease_pid),
            )
            # The first probe finds a pooled connection ended, the second
            # finds none and waits for the pool: both within the bound.
            for _ in range(2):
                started = time.monotonic()
                ready = await client.get("/health/ready")
                assert time.monotonic() - started < 2.5
                assert ready.status_code == 503
                assert ready.json() == {"status": "not-ready"}
            assert (await client.get("/health/live")).status_code == 200
            assert _lease_backend(admin) == lease_pid
            connections(True)
            # The pool reconnects on its own backoff.
            with anyio.fail_after(30):
                while (await client.get("/health/ready")).status_code != 200:  # noqa: ASYNC110 - an HTTP answer, not an event
                    await anyio.sleep(0.2)
    finally:
        connections(True)
        maintenance.close()
    assert recorded.named("lease_lost") == []
    _free(database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_shutdown_releases_the_lease_when_the_pool_close_raises(
    tmp_path: Path,
    database: PostgresDatabase,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_close = postgres_store.PostgresStore.close

    def failing_close(self: postgres_store.PostgresStore) -> None:
        real_close(self)
        raise StoreError("store_close_failed")

    monkeypatch.setattr(postgres_store.PostgresStore, "close", failing_close)
    application = composition.build_application(_config(tmp_path, database.app))
    async with LifespanManager(application):
        pass
    _free(database)
    failed = recorded.named("store_release_failed")
    assert [line["exception_type"] for line in failed] == ["StoreError"]
    assert recorded.named("runtime_stopped") == []


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fault", "detail"),
    [
        # A preflight refusal; since slice 6 the extension's metadata is
        # checked before the catalogue, so a dropped pgvector is named.
        ("DROP EXTENSION vector CASCADE", "store_extension_invalid"),
        (
            "ALTER TABLE cairn.realms ADD COLUMN probe integer",
            "catalogue_definition_mismatch",
        ),
        (None, "store_role_mismatch"),
    ],
    ids=["preflight", "drifted-definition", "role-at-the-lease"],
)
async def test_a_start_refusal_is_store_invalid_and_publishes_nothing(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    recorded: Recorded,
    fault: str | None,
    detail: str,
) -> None:
    """A preflight refusal, a drifted definition and a server configured
    as another role than the application role (here the owner role, at
    the lease): each refuses the start with its closed code as the
    refusal's detail, logs store_invalid, leaves the epoch as it was and
    the lease free, and binds no handle."""
    before = _epoch(admin)
    if fault is not None:
        admin.execute(fault)
        login = database.app
    else:
        login = database.owner
    application = composition.build_application(_config(tmp_path, login))
    with pytest.raises(LeaseError) as caught:
        async with LifespanManager(application):
            pass
    assert (caught.value.code, caught.value.detail) == ("data_unavailable", detail)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    (failed,) = recorded.named("runtime_start_failed")
    # The closed code is on the log line, and recorded for serve to print.
    assert (failed["failure_code"], failed["detail"]) == ("store_invalid", detail)
    assert application.state.start_refusal == composition.StartRefusal(
        caught.value.code, detail
    )
    assert _epoch(admin) == before
    (handle,) = recorded.handles
    with pytest.raises(StoreError, match="^store_not_open$"):
        handle.describe()
    assert recorded.delivery == []
    _free(database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_start_on_another_instances_database_publishes_nothing(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    recorded: Recorded,
) -> None:
    """I-41: a server configured with another instance
    identifier than the database holds is refused ``instance_mismatch``,
    as before, and now before the publication: the epoch is as it was."""
    before = _epoch(admin)
    config = _config(tmp_path, database.app).model_copy(
        update={"instance_id": uuid.uuid4()}
    )
    application = composition.build_application(config)
    with pytest.raises(LeaseError) as caught:
        async with LifespanManager(application):
            pass
    assert (caught.value.code, caught.value.detail) == ("instance_mismatch", None)
    (failed,) = recorded.named("runtime_start_failed")
    assert (failed["failure_code"], failed["dependency"]) == (
        "instance_mismatch",
        "catalogue",
    )
    assert application.state.start_refusal == composition.StartRefusal(
        "instance_mismatch", None
    )
    assert _epoch(admin) == before
    assert recorded.delivery == []
    _free(database)


# --- Admission and lifespan reuse --------------------------------------------------


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_failed_postgres_probe_before_admission_refuses_the_start(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_check = Owned.check
    terminated: list[int] = []

    def check(self: Owned) -> None:
        pid = _lease_backend(admin)
        assert pid is not None
        assert admin.execute(
            "SELECT pg_terminate_backend(%s, 5000)", (pid,)
        ).fetchone() == (True,)
        terminated.append(pid)
        real_check(self)

    monkeypatch.setattr(Owned, "check", check)
    application = composition.build_application(_config(tmp_path, database.app))
    with pytest.raises(LeaseError) as caught:
        async with LifespanManager(application):
            pytest.fail("The failed probe admitted the application")
    assert caught.value.code == "data_unavailable"
    assert len(terminated) == 1
    assert recorded.delivery == []
    assert recorded.named("runtime_started") == []
    assert [
        line["failure_code"] for line in recorded.named("runtime_start_failed")
    ] == ["data_unavailable"]
    async with _client(application) as client:
        assert (await client.get("/health/ready")).status_code == 503
    _free(database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_second_postgres_lifespan_run_is_refused_before_any_acquisition(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = composition.build_application(_config(tmp_path, database.app))
    async with LifespanManager(application), _client(application) as client:
        assert (await client.get("/health/ready")).status_code == 200
    epoch = _epoch(admin)

    def unexpected_acquisition(self: ownership.Owner) -> Owned:
        pytest.fail("The second lifespan attempted to acquire the database")

    monkeypatch.setattr(ownership.Owner, "acquire", unexpected_acquisition)
    with pytest.raises(LeaseError) as caught:
        async with LifespanManager(application):
            pytest.fail("The second lifespan was admitted")
    assert caught.value.code == "data_unavailable"
    assert _epoch(admin) == epoch
    _free(database)


# --- The collector frozen for serve (slice 7 speed gate) ---------------------------


def _stub_collector(
    monkeypatch: pytest.MonkeyPatch, recorded: Recorded, failing: str | None = None
) -> list[tuple[str, int]]:
    """``gc.collect``, ``gc.freeze`` and ``gc.unfreeze`` standing in, so that
    no test here freezes this process: each call, with the number of
    ``runtime_started`` lines logged by then. ``failing`` names the one
    that raises."""
    calls: list[tuple[str, int]] = []

    def stub(name: str) -> Any:
        def call(*arguments: object) -> int:
            calls.append((name, len(recorded.named("runtime_started"))))
            if name == failing:
                raise RuntimeError("collector-sentinel")
            return 0

        return call

    for name in ("collect", "freeze", "unfreeze"):
        monkeypatch.setattr(gc, name, stub(name))
    return calls


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_start_for_serve_freezes_the_collector_once_before_any_request(
    tmp_path: Path,
    database: PostgresDatabase,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``freeze_after_start``: one full collection, then the freeze,
    once the start has completed and before the lifespan hands over, so
    before the first request; nothing undone when serving ends. The
    lifespan's own frame, read at the freeze, shows the last start-up
    step done: ``started`` set, the delivery worker released."""
    config = _config(tmp_path, database.app)
    calls = _stub_collector(monkeypatch, recorded)
    stubbed = gc.freeze
    handover: list[tuple[str, bool, bool]] = []

    def freeze() -> None:
        lifespan = sys._getframe(2)  # this stub, then _freeze_collector
        handover.append(
            (
                lifespan.f_code.co_name,
                lifespan.f_locals["started"],
                lifespan.f_locals["delivery_released"].is_set(),
            )
        )
        stubbed()

    monkeypatch.setattr(gc, "freeze", freeze)
    application = composition.build_application(config, freeze_after_start=True)
    async with LifespanManager(application), _client(application) as client:
        calls.append(("request", len(recorded.named("runtime_started"))))
        assert (await client.get("/health/ready")).status_code == 200
    assert calls == [("collect", 1), ("freeze", 1), ("request", 1)]
    assert handover == [("lifespan", True, True)]


@pytest.mark.postgres
@pytest.mark.anyio
async def test_an_application_built_as_the_tests_build_it_never_freezes(
    tmp_path: Path,
    database: PostgresDatabase,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without it, as every test and conformance server is built: a
    process that builds many applications must not pin each one's
    objects for the rest of its life."""
    config = _config(tmp_path, database.app)
    calls = _stub_collector(monkeypatch, recorded)
    application = composition.build_application(config)
    async with LifespanManager(application), _client(application) as client:
        assert (await client.get("/health/ready")).status_code == 200
    assert calls == []


@pytest.mark.postgres
@pytest.mark.anyio
async def test_the_start_logs_a_warning_for_each_store_certificate_found(
    tmp_path: Path,
    database: PostgresDatabase,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each warning ``store_certificate_warnings`` returns is one line
    before ``runtime_started``, with the start's own clock, and the server
    starts and serves as without them."""
    now = datetime(2027, 12, 1, tzinfo=UTC)
    end = datetime(2028, 1, 9, 12, 0, 0, tzinfo=UTC)
    leaf = SimpleNamespace(not_valid_after_utc=end)
    asked: list[datetime] = []

    def warnings(login: Any, moment: datetime) -> list[tuple[str, Any]]:
        asked.append(moment)
        return [("server", leaf), ("ca", None)]

    monkeypatch.setattr(composition, "store_certificate_warnings", warnings)
    config = _config(tmp_path, database.app)
    application = composition.build_application(config, clock=lambda: now)
    async with LifespanManager(application), _client(application) as client:
        assert (await client.get("/health/ready")).status_code == 200
    assert asked == [now]
    events = [line["event"] for line in recorded.events()]
    assert events.index("store_certificate_expiring") < events.index("runtime_started")
    (expiring,) = recorded.named("store_certificate_expiring")
    assert (
        expiring["instance_id"],
        expiring["certificate"],
        expiring["not_after"],
        expiring["days_left"],
    ) == (str(INSTANCE), "server", "2028-01-09T12:00:00Z", 39)
    (unchecked,) = recorded.named("store_certificate_unchecked")
    assert unchecked["certificate"] == "ca"
    assert recorded.named("runtime_start_failed") == []


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("failing", ["collect", "freeze"])
async def test_a_failing_freeze_leaves_the_start_as_it_was(
    tmp_path: Path,
    database: PostgresDatabase,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    """An optimisation: whichever call raises, the server starts, serves
    and logs no failure, and nothing of the exception is shown."""
    config = _config(tmp_path, database.app)
    calls = _stub_collector(monkeypatch, recorded, failing=failing)
    application = composition.build_application(config, freeze_after_start=True)
    async with LifespanManager(application), _client(application) as client:
        assert (await client.get("/health/ready")).status_code == 200
    assert calls[-1] == (failing, 1)
    assert len(recorded.named("runtime_started")) == 1
    assert recorded.named("runtime_start_failed") == []
    assert "collector-sentinel" not in recorded.log.getvalue()


class _ClosingOnWrite(ServingStore):
    """A handle that closes itself when the first write block is asked for,
    after authentication has read through it: the closure a lost lease
    makes, at the point C4 needs it."""

    closing = False

    def write(self) -> AbstractContextManager[Any]:
        if _ClosingOnWrite.closing:
            self.close()
        return super().write()


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_closed_handle_renders_as_each_transport_renders_a_store_failure(
    tmp_path: Path,
    database: PostgresDatabase,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
) -> None:
    """C4 as amended by I-104: a store that is not open, inside a REST
    operation, is a correlated HTTP 503 dependency_unavailable; inside an
    MCP tool handler it is an HTTP 200 tool error of the same code; both
    retry=after-delay, as any unreachable store."""
    config = _config(tmp_path, database.app)
    token = _bootstrap(config, database)
    monkeypatch.setattr(composition, "ServingStore", _ClosingOnWrite)
    monkeypatch.setattr(_ClosingOnWrite, "closing", False)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        monkeypatch.setattr(_ClosingOnWrite, "closing", True)
        if transport == "rest":
            response = await _ingest(client, token)
        else:
            response = await _mcp_ingest(client, token)
    if transport == "rest":
        assert response.status_code == 503
        _unavailable(response)
        return
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    disclosed = json.loads(result["content"][0]["text"])
    assert disclosed["failure"]["code"] == "dependency_unavailable"
    assert disclosed["failure"]["retry"] == "after-delay"


@pytest.mark.postgres
@pytest.mark.anyio
async def test_shutdown_releases_the_postgres_lease_through_native_cancellation(
    tmp_path: Path,
    database: PostgresDatabase,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _shutdown_through_native_cancellation(
        _config(tmp_path, database.app), monkeypatch
    )
    _free(database)


async def _shutdown_through_native_cancellation(
    config: CairnConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G3, the reviewer's reproduction: the shared thread limiter full, and
    the lifespan's task cancelled natively, twice, while the owner's release
    runs. The task ends only once the release has finished, with the
    cancellation the wait caught (the second), not a fresh one; the wait
    woke once per cancellation and once at the end; the lease is free."""
    application = composition.build_application(config)
    gate = threading.Event()
    released: list[str] = []
    real_release = ownership.Owner.release

    loop = asyncio.get_running_loop()
    entered = asyncio.Event()

    def slow_release(self: ownership.Owner) -> None:
        released.append("entered")
        loop.call_soon_threadsafe(entered.set)
        gate.wait(10)
        real_release(self)
        released.append("done")

    monkeypatch.setattr(ownership.Owner, "release", slow_release)
    wakes = _count_wakes(monkeypatch)
    started = asyncio.Event()
    left: list[tuple[Any, ...]] = []

    async def serve() -> None:
        try:
            async with application.router.lifespan_context(application):
                started.set()
                await asyncio.sleep(3600)
        except asyncio.CancelledError as error:
            left.append(error.args)
            raise

    task = asyncio.get_running_loop().create_task(serve())
    with anyio.fail_after(10):
        await started.wait()
    limiter = anyio.to_thread.current_default_thread_limiter()
    borrowers = [object() for _ in range(int(limiter.total_tokens))]
    for borrower in borrowers:
        limiter.acquire_on_behalf_of_nowait(borrower)
    try:
        task.cancel("first")
        with anyio.fail_after(5):
            await entered.wait()
        task.cancel("second")
        await asyncio.sleep(0.2)
        assert not task.done()
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        gate.set()
        for borrower in borrowers:
            limiter.release_on_behalf_of(borrower)
    assert released == ["entered", "done"]
    assert left == [("second",)]
    assert wakes == ["wait", "wait"]


def _count_wakes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """One entry per wake-up of the shutdown's wait."""
    real = composition._wait_shielded
    wakes: list[str] = []

    async def counted(task: Any) -> None:
        wakes.append("wait")
        await real(task)

    monkeypatch.setattr(composition, "_wait_shielded", counted)
    return wakes


@pytest.mark.postgres
@pytest.mark.anyio
async def test_shutdown_under_an_anyio_scope_cancellation_releases_the_postgres_lease(
    tmp_path: Path,
    database: PostgresDatabase,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _shutdown_under_anyio_cancellation(
        _config(tmp_path, database.app), monkeypatch
    )
    _free(database)


async def _shutdown_under_anyio_cancellation(
    config: CairnConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An enclosing AnyIO scope cancelled while the lease is being released:
    the release finishes, the wait does not spin under AnyIO's repeated
    cancellation (one wake-up), and the cancellation that leaves is AnyIO's
    own, absorbed by the scope that issued it."""
    application = composition.build_application(config)
    released: list[str] = []
    real_release = ownership.Owner.release

    def slow_release(self: ownership.Owner) -> None:
        released.append("entered")
        time.sleep(0.3)
        real_release(self)
        released.append("done")

    monkeypatch.setattr(ownership.Owner, "release", slow_release)
    wakes = _count_wakes(monkeypatch)
    with anyio.CancelScope() as scope:
        async with application.router.lifespan_context(application):
            scope.cancel()
            await anyio.sleep_forever()
    assert scope.cancelled_caught
    assert released == ["entered", "done"]
    assert wakes == ["wait"]


# --- _settled: a worker thread outlives no cancellation -----------------------


_LOOPS = pytest.mark.parametrize(
    "anyio_backend",
    [
        pytest.param("asyncio", id="asyncio"),
        pytest.param(("asyncio", {"use_uvloop": True}), id="uvloop"),
    ],
)


def _after_completion(action: Any) -> threading.Event:
    """``action`` on the event loop once the worker's completion has
    resolved the helper's wait and before the helper resumes. The one
    worker in flight is the only entry of ``_SETTLING``; its completion
    callbacks run on the worker's thread, which queues the helper's wake-up
    and then this ``action`` for the loop. The returned event is set once
    both are queued: the test holds the loop until then, so that the loop
    cannot run the wake-up and the helper before the action is queued."""
    loop = asyncio.get_running_loop()
    queued = threading.Event()
    (pending,) = composition._SETTLING

    def hook(_: object) -> None:
        loop.call_soon_threadsafe(action)
        queued.set()

    pending.add_done_callback(hook)
    return queued


class _Held:
    """A fake worker for ``_settled`` that the test holds by the hand: it
    says it has started, waits for ``go``, marks itself finished and
    returns or raises. What left the helper is recorded with whether the
    worker had finished by then, and so is each close request."""

    def __init__(self, *, fails: bool = False) -> None:
        self.loop = asyncio.get_running_loop()
        self.started = asyncio.Event()
        self.go = threading.Event()
        self.finished = threading.Event()
        self.fails = fails
        self.calls = 0
        self.limiter = anyio.CapacityLimiter(1)
        self.closes: list[bool] = []
        self.left: list[tuple[object, bool]] = []

    def __call__(self) -> str:
        self.calls += 1
        self.loop.call_soon_threadsafe(self.started.set)
        assert self.go.wait(10)
        self.finished.set()
        if self.fails:
            raise RuntimeError("worker failed")
        return "result"

    def close(self) -> None:
        self.closes.append(self.finished.is_set())

    async def settle(self, on_cancel: Any = None) -> str:
        try:
            value = await composition._settled(
                self, limiter=self.limiter, on_cancel=on_cancel or self.close
            )
        except BaseException as error:
            self.left.append((error, self.finished.is_set()))
            raise
        self.left.append((value, self.finished.is_set()))
        return value

    async def running(self) -> None:
        """The worker has started and holds the token."""
        with anyio.fail_after(5):
            await self.started.wait()
        assert self.limiter.borrowed_tokens == 1

    async def held(self, task: asyncio.Task[Any]) -> None:
        """Cancelled, the helper still waits for the worker, token held."""
        await asyncio.sleep(0.05)
        assert not task.done() and not self.finished.is_set()
        assert self.limiter.borrowed_tokens == 1

    def settled(self) -> None:
        """Once the helper has left: the token is back, no task retained."""
        assert self.limiter.borrowed_tokens == 0
        assert not composition._SETTLING


async def _ended(task: asyncio.Task[Any], within: float = 5.0) -> BaseException | None:
    with anyio.fail_after(within):
        await asyncio.wait((task,))
    return None if task.cancelled() else task.exception()


@pytest.mark.anyio
@_LOOPS
@pytest.mark.parametrize("fails", [False, True])
async def test_settled_without_cancellation_gives_the_worker_outcome_unchanged(
    fails: bool,
) -> None:
    worker = _Held(fails=fails)
    task = asyncio.create_task(worker.settle())
    await worker.running()
    worker.go.set()
    error = await _ended(task)
    ((outcome, finished),) = worker.left
    assert finished and worker.closes == []
    if fails:
        assert isinstance(error, RuntimeError) and outcome is error
        assert str(error) == "worker failed"
    else:
        assert error is None and task.result() == outcome == "result"
    worker.settled()


@pytest.mark.anyio
@_LOOPS
@pytest.mark.parametrize("kind", ["native", "anyio"])
async def test_settled_dispatches_nothing_for_a_caller_already_cancelled(
    kind: str,
) -> None:
    worker = _Held()
    worker.go.set()

    async def cancelled_first() -> bool:
        if kind == "native":
            current = asyncio.current_task()
            assert current is not None
            current.cancel("before")
            await worker.settle()
            return False
        with anyio.CancelScope() as scope:
            scope.cancel()
            await worker.settle()
        return scope.cancelled_caught

    task = asyncio.create_task(cancelled_first())
    error = await _ended(task)
    assert error is None
    assert task.cancelled() if kind == "native" else task.result() is True
    ((outcome, _),) = worker.left
    assert isinstance(outcome, asyncio.CancelledError)
    assert worker.calls == 0 and worker.closes == []
    worker.settled()


@pytest.mark.anyio
@_LOOPS
async def test_settled_dispatches_nothing_when_cancelled_awaiting_the_token() -> None:
    worker = _Held()
    worker.go.set()
    other = object()
    worker.limiter.acquire_on_behalf_of_nowait(other)
    task = asyncio.create_task(worker.settle())
    await asyncio.sleep(0.05)
    task.cancel("waiting")
    await _ended(task)
    worker.limiter.release_on_behalf_of(other)
    await asyncio.sleep(0.05)
    assert task.cancelled() and worker.calls == 0 and worker.closes == []
    worker.settled()


@pytest.mark.anyio
@_LOOPS
@pytest.mark.parametrize("fails", [False, True])
async def test_settled_waits_for_the_worker_then_raises_a_native_cancellation(
    fails: bool,
) -> None:
    worker = _Held(fails=fails)
    task = asyncio.create_task(worker.settle())
    await worker.running()
    task.cancel("native")
    await worker.held(task)
    assert worker.closes == [False]  # asked to close at once, not at the end
    worker.go.set()
    await _ended(task)
    assert task.cancelled()
    ((outcome, finished),) = worker.left
    assert isinstance(outcome, asyncio.CancelledError)
    assert outcome.args == ("native",) and finished
    assert worker.closes == [False]
    worker.settled()


@pytest.mark.anyio
@_LOOPS
@pytest.mark.parametrize("fails", [False, True])
async def test_settled_waits_for_the_worker_then_raises_an_anyio_cancellation(
    fails: bool,
) -> None:
    worker = _Held(fails=fails)
    scope = anyio.CancelScope()

    async def scoped() -> bool:
        with scope:
            await worker.settle()
        return scope.cancelled_caught

    task = asyncio.create_task(scoped())
    await worker.running()
    scope.cancel()
    await worker.held(task)
    assert worker.closes == [False]
    worker.go.set()
    assert await _ended(task) is None
    assert task.result() is True  # absorbed by the scope that issued it
    ((outcome, finished),) = worker.left
    assert isinstance(outcome, asyncio.CancelledError) and finished
    assert worker.closes == [False]
    worker.settled()


@pytest.mark.anyio
@_LOOPS
async def test_settled_keeps_the_first_of_two_native_cancellations() -> None:
    worker = _Held()
    task = asyncio.create_task(worker.settle())
    await worker.running()
    task.cancel("first")
    await worker.held(task)
    task.cancel("second")
    await worker.held(task)
    worker.go.set()
    await _ended(task)
    ((outcome, finished),) = worker.left
    assert isinstance(outcome, asyncio.CancelledError)
    assert outcome.args == ("first",) and finished
    assert worker.closes == [False]
    worker.settled()


@pytest.mark.anyio
@_LOOPS
async def test_settled_keeps_a_native_cancellation_over_a_later_anyio_one() -> None:
    """The native cancellation leaves as itself, past the AnyIO scope, which
    does not absorb a cancellation it did not issue."""
    worker = _Held()
    scope = anyio.CancelScope()

    async def scoped() -> None:
        with scope:
            await worker.settle()

    task = asyncio.create_task(scoped())
    await worker.running()
    task.cancel("native")
    await worker.held(task)
    scope.cancel()
    await worker.held(task)
    worker.go.set()
    await _ended(task)
    assert task.cancelled()
    ((outcome, finished),) = worker.left
    assert isinstance(outcome, asyncio.CancelledError)
    assert outcome.args == ("native",) and finished
    assert worker.closes == [False]
    worker.settled()


@pytest.mark.anyio
@_LOOPS
async def test_settled_keeps_an_anyio_cancellation_over_a_later_native_one() -> None:
    """The first, AnyIO's, is the one raised. The native one is not lost:
    AnyIO's scope does not absorb its own cancellation while the task has a
    native request outstanding (``Task.cancelling()``), so the task still
    ends cancelled."""
    worker = _Held()
    scope = anyio.CancelScope()

    async def scoped() -> str:
        with scope:
            await worker.settle()
        return "went on"

    task = asyncio.create_task(scoped())
    await worker.running()
    scope.cancel()
    await worker.held(task)
    task.cancel("native")
    await worker.held(task)
    worker.go.set()
    await _ended(task)
    assert task.cancelled() and not scope.cancelled_caught
    ((outcome, finished),) = worker.left
    assert isinstance(outcome, asyncio.CancelledError) and outcome.args != ("native",)
    assert finished and worker.closes == [False]
    worker.settled()


@pytest.mark.anyio
@_LOOPS
@pytest.mark.parametrize("kind", ["native", "anyio"])
async def test_settled_raises_a_cancellation_that_lands_after_the_worker_finished(
    kind: str,
) -> None:
    """The worker has returned and the helper's wait has resolved, but the
    helper has not resumed, when the cancellation lands: it is raised, the
    result is dropped, and the close request is made once, though nothing
    is left to stop. AnyIO's scope does not cancel a task whose wait has
    resolved, so the helper must look for it (review 603 r1, finding 1)."""
    worker = _Held()
    scope = anyio.CancelScope()

    async def scoped() -> bool:
        with scope:
            await worker.settle()
        return scope.cancelled_caught

    task = asyncio.create_task(worker.settle() if kind == "native" else scoped())
    await worker.running()
    queued = _after_completion(
        (lambda: task.cancel("late")) if kind == "native" else scope.cancel
    )
    worker.go.set()
    assert queued.wait(5)  # the loop held, deliberately, until both are queued
    await _ended(task)
    if kind == "native":
        assert task.cancelled()
    else:
        assert task.result() is True
    ((outcome, finished),) = worker.left
    assert isinstance(outcome, asyncio.CancelledError) and finished
    if kind == "native":
        assert outcome.args == ("late",)
    assert worker.closes == [True]
    worker.settled()


@pytest.mark.anyio
@_LOOPS
async def test_settled_raises_a_failing_close_request_once_the_worker_finished() -> (
    None
):
    worker = _Held()
    calls: list[bool] = []

    def failing_close() -> None:
        calls.append(worker.finished.is_set())
        raise ValueError("close failed")

    task = asyncio.create_task(worker.settle(on_cancel=failing_close))
    await worker.running()
    task.cancel("native")
    await worker.held(task)
    task.cancel("again")
    await worker.held(task)
    worker.go.set()
    error = await _ended(task)
    assert isinstance(error, ValueError) and str(error) == "close failed"
    assert isinstance(error.__context__, asyncio.CancelledError)
    assert error.__context__.args == ("native",)
    ((outcome, finished),) = worker.left
    assert outcome is error and finished
    assert calls == [False]
    worker.settled()


@pytest.mark.anyio
@_LOOPS
@pytest.mark.parametrize("kind", ["native", "anyio"])
async def test_settled_dispatches_nothing_when_cancelled_as_the_token_is_handed_over(
    kind: str,
) -> None:
    """The limiter hands the helper its token, and in the same step the
    caller is cancelled: nothing is dispatched, no close is requested, the
    token goes back (review 603 r1, finding 1)."""
    worker = _Held()
    worker.go.set()
    other = object()
    worker.limiter.acquire_on_behalf_of_nowait(other)
    scope = anyio.CancelScope()

    async def scoped() -> bool:
        with scope:
            await worker.settle()
        return scope.cancelled_caught

    task = asyncio.create_task(worker.settle() if kind == "native" else scoped())
    await asyncio.sleep(0.05)
    assert not task.done()
    worker.limiter.release_on_behalf_of(other)  # handed to the helper
    if kind == "native":
        task.cancel("handover")
    else:
        scope.cancel()
    await _ended(task)
    if kind == "native":
        assert task.cancelled()
    else:
        assert task.result() is True
    assert worker.calls == 0 and worker.closes == []
    worker.settled()


@pytest.mark.anyio
@_LOOPS
async def test_settled_joins_the_worker_when_the_close_request_raises_a_cancellation() -> (
    None
):
    """``on_cancel`` raises a ``CancelledError`` of its own: the helper still
    waits for the worker, token held, retrieves the worker's error, and then
    raises the callback's (review 603 r1, finding 3)."""
    worker = _Held(fails=True)
    reported: list[str] = []
    worker.loop.set_exception_handler(
        lambda _, context: reported.append(context["message"])
    )

    def close_cancelled() -> None:
        worker.closes.append(worker.finished.is_set())
        raise asyncio.CancelledError("close failed")

    try:
        task = asyncio.create_task(worker.settle(on_cancel=close_cancelled))
        await worker.running()
        task.cancel("caller")
        await worker.held(task)
        worker.go.set()
        await _ended(task)
        assert task.cancelled()
        ((outcome, finished),) = worker.left
        assert isinstance(outcome, asyncio.CancelledError)
        assert outcome.args == ("close failed",) and finished
        assert isinstance(outcome.__context__, asyncio.CancelledError)
        assert outcome.__context__.args == ("caller",)
        assert worker.closes == [False]
        worker.settled()
        gc.collect()
        await asyncio.sleep(0.05)
        assert reported == []
    finally:
        worker.loop.set_exception_handler(None)


def _runner_close(
    loop_factory: Any, *, outcome: str
) -> tuple[list[object], int, BaseException | None]:
    """A caller of ``_settled`` left pending when a real ``asyncio.Runner``
    closes (review 603 r1, finding 2). The runner cancels every pending task at once; the worker is
    let go 0.3 s later. Returns what happened in order, the token count
    after the close, and what the close raised."""
    started = threading.Event()
    go = threading.Event()
    events: list[object] = []
    limiters: list[anyio.CapacityLimiter] = []

    def work() -> str:
        started.set()
        assert go.wait(10)
        events.append("worker done")
        if outcome == "exit":
            raise SystemExit(17)
        return "result"

    async def caller() -> None:
        limiter = anyio.CapacityLimiter(1)
        limiters.append(limiter)
        try:
            await composition._settled(
                work, limiter=limiter, on_cancel=lambda: events.append("close")
            )
        except BaseException as error:
            events.append(("left", type(error).__name__))
            raise
        finally:
            events.append(("teardown", go.is_set(), limiter.borrowed_tokens))

    async def main() -> None:
        tasks.append(asyncio.get_running_loop().create_task(caller()))
        assert await asyncio.to_thread(started.wait, 5)

    tasks: list[asyncio.Task[None]] = []
    raised: BaseException | None = None
    timer = threading.Timer(0.3, go.set)
    try:
        with asyncio.Runner(loop_factory=loop_factory) as runner:
            runner.run(main())
            timer.start()
    except BaseException as error:
        raised = error
    finally:
        go.set()
        timer.cancel()
    return events, limiters[0].borrowed_tokens, raised


@pytest.mark.parametrize("outcome", ["result", "exit"])
@pytest.mark.parametrize(
    "loop_factory",
    [
        pytest.param(asyncio.new_event_loop, id="asyncio"),
        pytest.param(uvloop.new_event_loop, id="uvloop"),
    ],
)
def test_a_runner_close_waits_for_the_settled_worker(
    loop_factory: Any, outcome: str
) -> None:
    """The runner's cancellation of every task reaches the helper: close is
    requested, and the caller's teardown runs only once the worker has
    finished and the token is back. A worker's ``SystemExit`` goes nowhere:
    the caller leaves with the cancellation and the runner closes cleanly."""
    events, tokens, raised = _runner_close(loop_factory, outcome=outcome)
    assert events == [
        "close",
        "worker done",
        ("left", "CancelledError"),
        ("teardown", True, 0),
    ]
    assert tokens == 0 and raised is None
    assert not composition._SETTLING


@pytest.mark.parametrize(
    "loop_factory",
    [
        pytest.param(asyncio.new_event_loop, id="asyncio"),
        pytest.param(uvloop.new_event_loop, id="uvloop"),
    ],
)
def test_an_abandoned_loop_keeps_the_token_and_the_worker_runs_to_its_end(
    loop_factory: Any,
) -> None:
    """The loop closes with the helper still waiting and the coroutine is
    closed (``GeneratorExit``): it can wait no longer. Close is requested,
    the token is not given back, and the worker runs to its end on a
    thread that is not a daemon, so the interpreter waits for it before it
    exits (and before a lease held by the process can end with it)."""
    started = threading.Event()
    go = threading.Event()
    done = threading.Event()
    closes: list[str] = []
    limiters: list[anyio.CapacityLimiter] = []
    threads: list[threading.Thread] = []

    def work() -> str:
        threads.append(threading.current_thread())
        started.set()
        assert go.wait(10)
        done.set()
        return "result"

    async def caller() -> None:
        limiter = anyio.CapacityLimiter(1)
        limiters.append(limiter)
        await composition._settled(
            work, limiter=limiter, on_cancel=lambda: closes.append("close")
        )

    async def until_started() -> None:
        assert await asyncio.to_thread(started.wait, 5)

    loop = loop_factory()
    loop.set_exception_handler(lambda *_: None)
    try:
        task = loop.create_task(caller())
        loop.run_until_complete(until_started())
    finally:
        loop.close()
    try:
        task.get_coro().close()
        assert closes == ["close"]
        assert limiters[0].borrowed_tokens == 1
        ((thread,),) = [threads]
        assert thread.is_alive() and not thread.daemon
    finally:
        go.set()
    assert done.wait(5)
    thread.join(5)
    assert not thread.is_alive()


class _LosingCommit:
    """A write block whose commit is lost, after the handle has been closed:
    the resolver then finds the handle closed before ``resolve()`` enters."""

    def __init__(self, inner: Any, handle: ServingStore) -> None:
        self._inner = inner
        self._handle = handle

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def commit(self) -> None:
        from cairn.catalogue.store import StoreCommitUnknown

        self._inner.rollback()
        self._handle.close()
        raise StoreCommitUnknown("store_commit_unknown")


class _LosingHandle(ServingStore):
    losing = False

    def write(self) -> AbstractContextManager[Any]:
        block = super().write()
        if not _LosingHandle.losing:
            return block
        handle = self

        class Losing:
            def __enter__(self) -> Any:
                return _LosingCommit(block.__enter__(), handle)

            def __exit__(self, *exc: Any) -> Any:
                return block.__exit__(*exc)

        return Losing()


@pytest.mark.postgres
@pytest.mark.anyio
async def test_an_unknown_commit_with_the_handle_closed_is_commit_outcome_unknown(
    tmp_path: Path,
    database: PostgresDatabase,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C4: a commit whose outcome is unknown, the handle closed before the
    resolver's ``resolve()`` is entered: the resolver's closed code is
    ``commit_outcome_unknown``, rendered on REST as the correlated HTTP 500
    ``internal_error``, retry=same-request: the write may be stored."""
    from cairn.catalogue.transactions import (
        CatalogueTransactionError,
        CatalogueTransactions,
    )

    config = _config(tmp_path, database.app)
    token = _bootstrap(config, database)
    codes: list[str] = []
    real = CatalogueTransactions._resolve_commit_ambiguity

    def observed(self: Any, *arguments: Any, **options: Any) -> Any:
        try:
            return real(self, *arguments, **options)
        except CatalogueTransactionError as error:
            codes.append(error.code)
            raise

    monkeypatch.setattr(CatalogueTransactions, "_resolve_commit_ambiguity", observed)
    monkeypatch.setattr(composition, "ServingStore", _LosingHandle)
    monkeypatch.setattr(_LosingHandle, "losing", False)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        monkeypatch.setattr(_LosingHandle, "losing", True)
        response = await _ingest(client, token)
    assert codes == ["commit_outcome_unknown"]
    assert response.status_code == 500
    _internal_error(response, retry="same-request")


# --- A delivery pass paused before its admission (plan slice 4, PR D, Step 7) ----


class _CountingIndex(MemoryIndex):
    """The in-memory index, counting what it was handed."""

    def __init__(self) -> None:
        super().__init__()
        self.projected = 0

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        self.projected += 1
        return super().project(state)


class _Pause:
    """One pause of the delivery pass, immediately before a store
    admission: ``fetch`` is the pass's first, the batch read in its write
    transaction; ``confirm`` is the first after the index has been handed
    the item, the transaction that would take the row off the outbox."""

    def __init__(self, index: _CountingIndex) -> None:
        self.index = index
        self.point: str | None = None
        self.paused = threading.Event()
        self.resume = threading.Event()
        self.done = threading.Event()
        self.raised: BaseException | None = None
        self.entered = False
        self.timed_out = False
        self.held_too_long = False
        # The pass after the refused one: seen when it reaches the store,
        # and held there, outside any admission, until it is let go.
        self.next_seen = threading.Event()
        self.next_go = threading.Event()
        self._lock = threading.Lock()

    def due(self) -> bool:
        with self._lock:
            if self.point is None:
                return False
            if self.point == "confirm" and self.index.projected == 0:
                return False
            self.point = None
            return True

    def hold_the_next_pass(self) -> None:
        """Called before every write block once the paused one is over. A
        hold that ran out is not a release: no block is built, and the
        test, which reads ``held_too_long`` once the worker has stopped,
        fails."""
        if self.done.is_set() and not self.next_go.is_set():
            self.next_seen.set()
            if not self.next_go.wait(60):
                self.held_too_long = True
                raise AssertionError("the next pass was held past its bound")


class _PausedBlock:
    """A write block of the store's that waits to be resumed before it is
    entered, and keeps what entering it raised."""

    def __init__(self, pause: _Pause, block: AbstractContextManager[Any]) -> None:
        self._pause = pause
        self._block = block

    def __enter__(self) -> Any:
        self._pause.paused.set()
        # Bounded: a test that failed before resuming must not hold the
        # worker thread, and with it the shutdown, for ever. A wait that
        # ran out is not a resumption: the block is not entered, so a
        # schedule that stalled cannot pass for the one the test names.
        if not self._pause.resume.wait(60):
            self._pause.timed_out = True
            self._pause.done.set()
            raise AssertionError("the paused pass was never resumed")
        try:
            value = self._block.__enter__()
        except BaseException as error:
            self._pause.raised = error
            raise
        else:
            self._pause.entered = True
            return value
        finally:
            self._pause.done.set()

    def __exit__(self, *exc: Any) -> bool | None:
        return self._block.__exit__(*exc)


class _PausingStore:
    """The server's own store, every call passed on; a write block is held
    at its entry when the pause is due."""

    def __init__(self, inner: Any, pause: _Pause) -> None:
        self._inner = inner
        self._pause = pause

    def describe(self) -> Any:
        return self._inner.describe()

    def read(self) -> Any:
        return self._inner.read()

    def resolve(self) -> Any:
        return self._inner.resolve()

    def write(self) -> Any:
        self._pause.hold_the_next_pass()
        block = self._inner.write()
        return _PausedBlock(self._pause, block) if self._pause.due() else block


_FENCED_TABLES = ("projection_outbox", "audit_events", "audit_heads")


def _rows_of(admin: psycopg.Connection[Any]) -> dict[str, list[str]]:
    """Every row of the tables a delivery pass could change, as text, in a
    stable order."""
    return {
        table: [
            str(row[0])
            for row in admin.execute(
                f"SELECT t::text FROM cairn.{table} AS t ORDER BY 1"
            ).fetchall()
        ]
        for table in _FENCED_TABLES
    }


def _gate(admin: psycopg.Connection[Any]) -> tuple[int, int, str | None]:
    row = admin.execute(
        "SELECT singleton, epoch, run_id FROM cairn.instance_gate"
    ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1]), row[2]


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("point", ["fetch", "confirm"])
@pytest.mark.parametrize(
    "replaced", [False, True], ids=["before-a-replacement", "after-a-replacement"]
)
async def test_a_delivery_pass_paused_before_its_admission_is_fenced_when_resumed(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    point: str,
    replaced: bool,
) -> None:
    """The roadmap's delivery worker: the real loop, paused immediately
    before a store admission, the lease then ended, and the pass resumed
    before a replacement has published and, separately, after one has. In
    both, at both admissions of the pass, entering the write block raises
    ``StoreFenced("store_fenced")`` and nothing of the catalogue changes.

    The heartbeat is put out of the test's reach, so the handle is never
    closed: what refuses is the fence in the database, not ``store_not_open``.
    The schedule is fixed by two holds. The loop is held before its first
    pass, outside the writer gate, until the one fact is ingested and its
    outbox row committed; only then is the pause armed and the loop let go,
    so the pass that pauses is the one that has that row, and no request
    is waiting behind the writer gate the paused pass holds.

    At ``fetch`` the index has been handed nothing when the pass is
    refused. At ``confirm`` it has been handed the item once, successfully:
    the catalogue alone is asserted unchanged, the outbox row still there
    with its attempt count as it was."""
    monkeypatch.setattr(composition, "HEARTBEAT_INTERVAL_S", 3600.0)
    index = _CountingIndex()
    pause = _Pause(index)
    let_go = anyio.Event()
    log = StringIO()
    logger = configure_logging(log)

    def failures() -> list[dict[str, Any]]:
        lines = [json.loads(line) for line in log.getvalue().splitlines()]
        return [line for line in lines if line["event"] == "projection_delivery_failed"]

    async def held_loop(*arguments: Any, **options: Any) -> None:
        await let_go.wait()
        await run_delivery_loop(*arguments, **options)

    class Handle(ServingStore):
        def bind(self, store: Any) -> None:
            super().bind(_PausingStore(store, pause))

    monkeypatch.setattr(composition, "ServingStore", Handle)
    monkeypatch.setattr(composition, "run_delivery_loop", held_loop)
    monkeypatch.setattr(composition, "configure_logging", lambda stream: logger)
    config = _config(tmp_path, database.app)
    # One second between passes, the least there is, so that the pass after
    # the refused one comes within the test's bounds.
    config = config.model_copy(
        update={"delivery": config.delivery.model_copy(update={"interval_seconds": 1})}
    )
    token = _bootstrap(config, database)
    # The bootstrap owned the database and has let it go: seen free before
    # the server asks for it.
    await anyio.to_thread.run_sync(lease_free, database)
    application = composition.build_application(config, index_adapter=index)
    replacement_run = uuid.uuid4()
    replacement = PostgresLease(database.app.login(), run_id=replacement_run)
    async with LifespanManager(application), _client(application) as client:
        try:
            written = await _ingest(client, token)
            assert written.status_code == 200, written.text
            # The baseline, taken before the loop has made any pass: what
            # the fetch of the confirm variant might write would show.
            before = _rows_of(admin)
            owned_gate = _gate(admin)
            assert len(before["projection_outbox"]) == 1
            pause.point = point
            let_go.set()
            assert await anyio.to_thread.run_sync(pause.paused.wait, 30)
            assert _rows_of(admin) == before
            assert _gate(admin) == owned_gate
            assert index.projected == (0 if point == "fetch" else 1)

            pid = _lease_backend(admin)
            assert pid is not None
            admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
            await anyio.to_thread.run_sync(lease_free, database)
            expected_gate: tuple[int, int, str | None]
            if replaced:
                await anyio.to_thread.run_sync(replacement.acquire)
                await anyio.to_thread.run_sync(replacement.publish)
                expected_gate = (1, owned_gate[1] + 1, str(replacement_run))
            else:
                expected_gate = owned_gate
            assert _gate(admin) == expected_gate

            pause.resume.set()
            assert await anyio.to_thread.run_sync(pause.done.wait, 30)
            assert not pause.timed_out
            assert type(pause.raised) is StoreFenced, pause.raised
            assert str(pause.raised) == "store_fenced"
            assert not pause.entered
            # The loop says so, by the exception's type alone, and goes on:
            # its next pass reaches the store, where it is held, outside
            # any admission, while the catalogue is compared.
            assert await anyio.to_thread.run_sync(pause.next_seen.wait, 30)
            assert [line["exception_type"] for line in failures()] == ["StoreFenced"]
            assert _rows_of(admin) == before
            assert _gate(admin) == expected_gate
            assert index.projected == (0 if point == "fetch" else 1)
            # The refused transaction is over: the gate row is not locked.
            with admin.transaction():
                admin.execute("SELECT 1 FROM cairn.instance_gate FOR UPDATE NOWAIT")
        finally:
            # Whatever failed above, the worker thread is let go before the
            # lifespan is torn down, and the replacement's session ended.
            pause.point = None
            pause.resume.set()
            pause.next_go.set()
            let_go.set()
            await anyio.to_thread.run_sync(replacement.release)
    # The lifespan is over, so the worker has stopped: neither hold ran out.
    assert not pause.timed_out
    assert not pause.held_too_long
    lease_free(database)


# --- The Attic on PostgreSQL (slice 5, PR 5.2c; design note 2) --------------------

# The catalogue's name: the leakage probe's server-log control writes on it.
ATTIC_CATALOGUE = "main"
# The site of the read's pending lookup, from the packaged registry.
_PENDING_LOOKUP = packaged_registry().lookup(
    "SELECT 1 FROM evidence_outbox WHERE evidence_id = ? LIMIT 1"
)
assert _PENDING_LOOKUP is not None
(_PENDING_SITE,) = _PENDING_LOOKUP[0].sites
# What a served custody exercise must show ran, by producer site: delivery
# in one transaction, the Attic's statements, and the read's admission,
# pending lookup and fetch.
_CUSTODY_SITES = {
    "src/cairn/evidence/delivery.py::" + site
    for site in (
        "_fetch_identities#1",
        "_deliver_row.<locals>.work#1",
        "_deliver_row.<locals>.work#2",
        "_deliver_row.<locals>.work#5",
        "_remaining_state#1",
    )
} | {
    "src/cairn/evidence/pg_attic.py::record_digest#1",
    "src/cairn/evidence/pg_attic.py::PostgresAttic.store_in#1",
    "src/cairn/evidence/pg_attic.py::PostgresAttic.store_in#2",
    "src/cairn/evidence/pg_attic.py::PostgresAttic.fetch#1",
    "src/cairn/authority/evidence_read.py::_admit_read#3",
    _PENDING_SITE,
}
# The Attic's fetch as the store sends it; delivery's lookup in store_in
# has the same text.
_ATTIC_FETCH = b"SELECT payload, digest FROM attic_payloads WHERE evidence_id"


def _attic_catalogue(catalogue: Catalogue) -> tuple[CairnConfig, str]:
    """A bootstrapped catalogue of the fixture, its ``store:`` configuration
    with the Attic, and the bootstrap's token."""
    catalogue.create(ATTIC_CATALOGUE, INSTANCE, NOW)
    token = served.bootstrap(
        catalogue,
        ATTIC_CATALOGUE,
        INSTANCE,
        realm_id=REALM,
        label="operator",
        clock=lambda: NOW,
        uuid_factory=uuid.uuid4,
        entropy=secrets.token_bytes,
    ).token
    return served.configured(catalogue, ATTIC_CATALOGUE, INSTANCE, attic=True), token


async def _operation(
    client: AsyncClient,
    transport: str,
    token: str,
    tool: str,
    body: dict[str, Any],
    *,
    mutation: bool = False,
) -> dict[str, Any]:
    """One ``/v1`` operation over REST or ``/v1/mcp``, and the document it
    disclosed: a result, an envelope or a failure."""
    if transport == "rest":
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        }
        if mutation:
            headers["Idempotency-Key"] = str(uuid.uuid4())
        response = await client.post(
            f"/v1/{tool}", content=json.dumps(body), headers=headers
        )
        document = response.json()
    else:
        arguments = dict(body)
        if mutation:
            arguments[IDEMPOTENCY_KEY_ARGUMENT] = str(uuid.uuid4())
        frame = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        response = await client.post(
            MCP_MOUNT_PATH,
            content=json.dumps(frame),
            headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
        )
        answer = response.json()
        if "jsonrpc" not in answer:
            document = answer
        elif "error" in answer:
            document = answer["error"]["data"]
        else:
            document = json.loads(answer["result"]["content"][0]["text"])
    assert isinstance(document, dict)
    return document


def _failure(document: dict[str, Any]) -> str | None:
    failure = document.get("failure")
    return None if failure is None else str(failure["code"])


async def _ingest_evidence(
    client: AsyncClient, transport: str, token: str, text: str
) -> str:
    ingested = await _operation(
        client,
        transport,
        token,
        "ingest",
        {
            "scope": SCOPE,
            "classification": "internal",
            "source_type": "agent-claim",
            "facts": [{"body": FACT}],
            "evidence_payload": text,
        },
        mutation=True,
    )
    assert ingested["outcome"] == "committed"
    return str(ingested["result"]["evidence_id"])


async def _read_evidence(
    client: AsyncClient, transport: str, token: str, evidence_id: str
) -> dict[str, Any]:
    return await _operation(
        client,
        transport,
        token,
        "read-evidence",
        {"scope": SCOPE, "evidence_id": evidence_id},
    )


async def _until(condition: Any, what: str) -> None:
    """Poll ``condition`` on a worker thread for up to 25 s, so that a
    stalled schedule fails here with its own name."""
    try:
        with anyio.fail_after(25):
            while not await anyio.to_thread.run_sync(condition):  # noqa: ASYNC110 - rows and counts, not an event
                await anyio.sleep(0.02)
    except TimeoutError:
        raise AssertionError(f"waited 25 s for {what}") from None


def _outbox_empty(path: Path) -> bool:
    return catalogue_rows.rows(path, "SELECT count(*) FROM evidence_outbox") == [(0,)]


async def _custody_lifecycle(
    catalogue: Catalogue,
    config: CairnConfig,
    token: str,
    transport: str,
    payload: bytes,
    seen: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """The useful outcome, run inside the leakage probe: only closed codes
    and booleans leave it, in ``seen``, and codes for a diagnostic that
    held the canary, returned."""
    codes: list[str] = []
    name, path = ATTIC_CATALOGUE, config.paths.data
    canary = payload.split(b" ", 1)[0].decode()
    text = payload.decode()

    # A first generation, its delivery loop held until the read has seen
    # the payload pending.
    let_go = anyio.Event()
    real_loop = run_delivery_loop

    async def held_loop(*arguments: Any, **options: Any) -> None:
        await let_go.wait()
        await real_loop(*arguments, **options)

    monkeypatch.setattr(composition, "run_delivery_loop", held_loop)
    first_log = _runtime_log(monkeypatch)
    first, handle = served.composed(
        catalogue, name, lambda: composition.build_application(config)
    )
    await anyio.to_thread.run_sync(catalogue.hand_over, name)
    try:
        async with LifespanManager(first), _client(first) as client:
            with served.driving(handle):
                evidence_id = await _ingest_evidence(client, transport, token, text)
                pending = await _read_evidence(client, transport, token, evidence_id)
                seen["pending"] = _failure(pending)
                let_go.set()
                await _until(lambda: _outbox_empty(path), "delivery")
                read = await _read_evidence(client, transport, token, evidence_id)
                seen["delivered"] = read.get("payload") == text
    finally:
        let_go.set()
        monkeypatch.setattr(composition, "run_delivery_loop", real_loop)
        await anyio.to_thread.run_sync(catalogue.hand_over, name)
    # The positive control: the bytes the probe looks for are stored.
    stored = catalogue_rows.rows(
        path, "SELECT payload FROM attic_payloads WHERE evidence_id = ?", (evidence_id,)
    )
    seen["stored"] = stored == [(payload,)]

    # A restart on the same database: start-up verification passes on
    # delivered custody, and a fresh application serves a real read.
    second_log = _runtime_log(monkeypatch)
    second, handle = served.composed(
        catalogue, name, lambda: composition.build_application(config)
    )
    await anyio.to_thread.run_sync(catalogue.hand_over, name)
    try:
        async with LifespanManager(second), _client(second) as client:
            with served.driving(handle):
                read = await _read_evidence(client, transport, token, evidence_id)
                seen["restarted"] = read.get("payload") == text
    finally:
        await anyio.to_thread.run_sync(catalogue.hand_over, name)

    # Stopped, the payload is altered offline: one octet, same length.
    altered = payload[:-1] + bytes([payload[-1] ^ 1])
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "UPDATE attic_payloads SET payload = ? WHERE evidence_id = ?",
            (altered, evidence_id),
        )
        seen["tampered"] = connection.refusals

    # ``cairn verify`` takes ownership itself and finds it.
    monkeypatch.setattr(cli, "load_config", lambda path, **__: config)
    printed = StringIO()
    with redirect_stderr(printed):
        status = await anyio.to_thread.run_sync(
            cli.main, ["verify", "--config", "unused.yaml"]
        )
    seen["verify"] = (status, json.loads(printed.getvalue().splitlines()[-1]))
    if canary_in(printed.getvalue(), canary):
        codes.append("canary_in_cli_output")

    # A start is refused before readiness: the start-failure harness, not a
    # served generation (it is not composed through support.served).
    log = _runtime_log(monkeypatch)
    refused = composition.build_application(config)
    await anyio.to_thread.run_sync(catalogue.hand_over, name)
    try:
        async with LifespanManager(refused, startup_timeout=60):
            seen["refused"] = None
    except VerificationError as error:
        seen["refused"] = error.code
    finally:
        await anyio.to_thread.run_sync(catalogue.hand_over, name)
    events = [json.loads(line) for line in log.getvalue().splitlines()]
    seen["start_failed"] = [
        (line["failure_code"], line["dependency"])
        for line in events
        if line["event"] == "runtime_start_failed"
    ]
    seen["started"] = [line for line in events if line["event"] == "runtime_started"]
    seen["start_refusal"] = refused.state.start_refusal
    # The runtime's own log does not reach the root logger: each
    # generation's is captured here and searched, with the delivery it
    # reported as the positive control that the capture is the live one.
    seen["delivery_logged"] = any(
        line["event"] == "evidence_delivery_completed" and line["delivered"] == 1
        for line in map(json.loads, first_log.getvalue().splitlines())
    )
    for captured in (first_log, second_log, log):
        if canary_in(captured.getvalue(), canary):
            codes.append("canary_in_runtime_log")
    return codes


def _runtime_log(monkeypatch: pytest.MonkeyPatch) -> StringIO:
    """The runtime log of the next application built, in a buffer of the
    test's: the composition's ``configure_logging`` patched to it."""
    log = StringIO()
    logger = configure_logging(log)
    monkeypatch.setattr(composition, "configure_logging", lambda stream: logger)
    return log


@pytest.mark.postgres
@pytest.mark.parametrize("transport", ["rest", "mcp"])
def test_the_attic_on_postgres_holds_custody_across_a_restart_and_reports_damage(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    transport: str,
) -> None:
    """The plan's useful outcome (slice 5, PR 5.2, step 7), on a server
    composed from a ``store:`` configuration with the Attic. The delivery
    loop held, as the paused-worker test above holds it: an exact payload of
    valid UTF-8 is ingested and ``read-evidence`` reports it pending; the
    loop let go, the outbox row goes and the read returns the bytes. A
    fresh application, after a lease hand-over, verifies delivered custody
    at start and serves a real read. Stopped, the payload is altered
    offline; ``cairn verify`` exits 4 with ``custody_payload_invalid`` and
    a start is refused before readiness (``catalogue_invalid`` in the log,
    ``custody_payload_invalid`` the refusal).

    Both served generations are recorded with the fixture and each entered
    a store block for the test (``support.served``); the refused start is
    built outside it, since a failed lifespan drives nothing. The whole
    exercise runs with no file opened under the data
    directory (``served.nothing_opened_under``), which stays empty, and
    inside the leakage probe: the delivered canary is in no application
    log, the runtime's own included, which must hold the delivery's
    ``evidence_delivery_completed`` with one delivered; in no line of the
    served owner's statement log, which must show delivery's and the
    read's sites; and in no line the PostgreSQL server logged meanwhile.
    The stored payload is the positive control for the canary itself
    (``support.pg_custody.diagnostics_probe``)."""
    config, token = _attic_catalogue(catalogue)
    statements = tmp_path / "owner-statements"
    statements.mkdir()
    served.owner_statement_log(monkeypatch, statements)
    seen: dict[str, Any] = {}

    def act(payload: bytes) -> list[str]:
        return anyio.run(
            _custody_lifecycle,
            catalogue,
            config,
            token,
            transport,
            payload,
            seen,
            monkeypatch,
        )

    with served.nothing_opened_under(config.paths.data):
        codes = diagnostics_probe(catalogue, capfd, act, _CUSTODY_SITES, statements)
    assert codes == []
    assert seen["pending"] == "evidence_pending"
    assert seen["delivered"] and seen["stored"] and seen["restarted"]
    assert seen["delivery_logged"]
    assert seen["tampered"] == ["refused:23Q01"]
    assert seen["verify"] == (4, {"status": "error", "code": "custody_payload_invalid"})
    assert seen["refused"] == "custody_payload_invalid"
    assert seen["start_failed"] == [("catalogue_invalid", "catalogue")]
    assert seen["started"] == []
    assert seen["start_refusal"] == composition.StartRefusal(
        "custody_payload_invalid", None
    )
    assert catalogue.applications == [
        (ATTIC_CATALOGUE, True),
        (ATTIC_CATALOGUE, True),
    ]
    assert list(config.paths.data.iterdir()) == []


class _Slots:
    """The server's pool, counted at the hand-over of a connection: one is
    occupied from the moment the pool's ``getconn`` returns it to the
    store's checkout until the moment before the store's checkin gives it
    back by ``putconn``, so that a waiter handed the connection is counted
    after its previous holder is not. And a latch on the Attic's fetch
    inside an acquired slot: once armed, the first ``capacity`` sends of
    the fetch's text wait, holding their connection, until released. Every
    wait is bounded, and a latched send whose thread held no connection is
    counted, so that a latch outside the slot cannot pass for one in it."""

    def __init__(self, dbname: str, capacity: int) -> None:
        self.dbname = dbname
        self.capacity = capacity
        self.lock = threading.Lock()
        self.store: Any = None
        self.occupied = 0
        self.peak = 0
        self.armed = False
        self.latched = 0
        self.held = 0
        self.outside = 0
        self.timed_out = False
        self._gate = threading.Semaphore(0)
        self._mine = threading.local()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        checkout = PostgresStore._checkout
        send = postgres_store._send

        def counted_checkout(store: PostgresStore) -> Any:
            raw = checkout(store)
            if store.login.dbname == self.dbname:
                with self.lock:
                    if self.store is None:
                        self.store = store
                        self._count_returns(monkeypatch, store._pool)
                    self.occupied += 1
                    self.peak = max(self.peak, self.occupied)
                self._mine.count = getattr(self._mine, "count", 0) + 1
            return raw

        def latched_send(pgconn: Any, text: bytes, *rest: Any) -> Any:
            if bytes(text).startswith(_ATTIC_FETCH):
                self._pause()
            return send(pgconn, text, *rest)

        monkeypatch.setattr(PostgresStore, "_checkout", counted_checkout)
        monkeypatch.setattr(postgres_store, "_send", latched_send)

    def _count_returns(self, monkeypatch: pytest.MonkeyPatch, pool: Any) -> None:
        """The server's pool's ``putconn``, which only the store's checkin
        calls, counting the slot free before the pool can hand it on."""
        putconn = pool.putconn

        def counted_putconn(raw: Any) -> None:
            with self.lock:
                self.occupied -= 1
            self._mine.count -= 1
            putconn(raw)

        monkeypatch.setattr(pool, "putconn", counted_putconn)

    def _pause(self) -> None:
        with self.lock:
            if not self.armed or self.latched >= self.capacity:
                return
            self.latched += 1
            self.held += 1
            if getattr(self._mine, "count", 0) < 1:
                self.outside += 1
        acquired = self._gate.acquire(timeout=45)
        with self.lock:
            self.held -= 1
            self.timed_out = self.timed_out or not acquired

    def release(self, count: int) -> None:
        self._gate.release(count)

    def release_all(self) -> None:
        with self.lock:
            self.armed = False
        self._gate.release(self.capacity)

    def waiting(self) -> int:
        store = self.store
        return (
            0
            if store is None
            else int(store._pool.get_stats().get("requests_waiting", 0))
        )


async def _actor_without_grants(client: AsyncClient, token: str) -> str:
    """A principal of the realm with a credential and no grant, made over
    the wire by the bootstrap's manager; its token."""
    created = await _operation(
        client,
        "rest",
        token,
        "create-principal",
        {"realm_id": REALM, "kind": "human", "label": "without-grants"},
        mutation=True,
    )
    issued = await _operation(
        client,
        "rest",
        token,
        "issue-credential",
        {"realm_id": REALM, "principal_id": created["result"]["principal_id"]},
        mutation=True,
    )
    return str(issued["result"]["plaintext"])


def _drain_once(handle: Any) -> None:
    """One delivery through the served handle, as the conformance
    instance's ``drain_evidence`` makes one: under the server's lease and
    fence, the delivery loop held."""
    transactions = CatalogueTransactions(
        handle,
        writer_gate=threading.Lock(),
        clock=lambda: datetime.now(UTC),
        uuid_factory=uuid.uuid4,
    )
    report = deliver_evidence_outbox(
        transactions, PostgresAttic(transactions), clock=lambda: datetime.now(UTC)
    )
    assert (report.delivered, report.remaining) == (1, 0)


async def _hold_the_pool(
    client: AsyncClient,
    token: str,
    handle: Any,
    slots: _Slots,
    readers: list[dict[str, Any]],
    let_go: anyio.Event,
    path: Path,
) -> dict[str, Any]:
    """The schedule of the saturation test; what it observed."""
    delivered = await _ingest_evidence(client, "rest", token, "the delivered evidence")
    await anyio.to_thread.run_sync(_drain_once, handle)
    await _ingest_evidence(client, "rest", token, "the pending evidence")
    denied = await _actor_without_grants(client, token)
    refusal: dict[str, Any] = {}

    async def read() -> None:
        readers.append(await _read_evidence(client, "rest", token, delivered))

    async def deny() -> None:
        refusal.update(await _read_evidence(client, "rest", denied, delivered))

    async with anyio.create_task_group() as group:
        # Released on any exit of the body, before the group joins the
        # latched readers, so that a failure here does not wait out their
        # 45 s bound.
        try:
            with slots.lock:
                slots.armed = True
            for _ in range(10):
                group.start_soon(read)
            await _until(lambda: slots.held == 10 and slots.occupied == 10, "ten held")
            group.start_soon(read)
            await _until(lambda: slots.waiting() >= 1, "a pool waiter")
            waiting = slots.held == 10
            # While the read load is active: delivery, and the denied actor.
            let_go.set()
            group.start_soon(deny)
            await _until(
                lambda: slots.waiting() >= 3, "delivery and the denial waiting"
            )
            slots.release(3)
            await _until(
                lambda: _delivered(path) and _denials(path) == 1, "both committed"
            )
            outstanding = slots.held
        finally:
            slots.release_all()
    return {
        "waiting": waiting,
        "outstanding": outstanding,
        "refusal": _failure(refusal),
    }


def _denials(path: Path) -> int:
    ((found,),) = catalogue_rows.rows(
        path,
        "SELECT count(*) FROM audit_events "
        "WHERE outcome = 'deny' AND reason_code = 'retrieve_grant_not_held'",
    )
    return int(found)


def _delivered(path: Path) -> bool:
    return _outbox_empty(path) and catalogue_rows.rows(
        path, "SELECT count(*) FROM attic_payloads"
    ) == [(2,)]


@pytest.mark.postgres
@pytest.mark.anyio
async def test_delivery_and_a_denial_commit_while_ten_attic_reads_hold_the_pool(
    catalogue: Catalogue,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Any,
) -> None:
    """Design note 2, "Connections", and build condition 2, on the server's
    real pool of ten. Ten ``read-evidence`` requests are held inside the
    Attic's fetch, each after its connection was checked out and before it
    is checked in, until the ten slots are occupied; an eleventh request is
    seen waiting in the pool. With that load active, the delivery loop is
    let go for a pending payload and an authenticated actor without a
    retrieve grant asks to read. Three reads are released: delivery commits
    the payload and the denial its audit while seven reads are still held.
    Then every read is released and every result asserted. One wall-clock
    bound covers the run, apart from the pool's own 30 s checkout timeout;
    every latch is released on any exit."""
    config, token = _attic_catalogue(catalogue)
    path = config.paths.data
    slots = _Slots(catalogue.database(ATTIC_CATALOGUE).dbname, capacity=10)
    let_go = anyio.Event()
    real_loop = run_delivery_loop

    async def held_loop(*arguments: Any, **options: Any) -> None:
        await let_go.wait()
        await real_loop(*arguments, **options)

    monkeypatch.setattr(composition, "run_delivery_loop", held_loop)
    application, handle = served.composed(
        catalogue, ATTIC_CATALOGUE, lambda: composition.build_application(config)
    )
    slots.install(monkeypatch)
    readers: list[dict[str, Any]] = []
    await anyio.to_thread.run_sync(catalogue.hand_over, ATTIC_CATALOGUE)
    try:
        with anyio.fail_after(90), served.nothing_opened_under(path):
            async with LifespanManager(application), _client(application) as client:
                with served.driving(handle):
                    held = await _hold_the_pool(
                        client, token, handle, slots, readers, let_go, path
                    )
    finally:
        slots.release_all()
        let_go.set()
        await anyio.to_thread.run_sync(catalogue.hand_over, ATTIC_CATALOGUE)
    record_property("peak_occupancy", slots.peak)
    assert held == {
        "waiting": True,
        "outstanding": 7,
        "refusal": "authorisation_denied",
    }
    assert slots.peak == 10
    assert slots.outside == 0 and not slots.timed_out
    assert len(readers) == 11
    assert all(read.get("payload") == "the delivered evidence" for read in readers)
    assert _denials(path) == 1
    assert catalogue.applications == [(ATTIC_CATALOGUE, True)]


# --- The memory transport on PostgreSQL ------------------------------------------

MEMORY_SCOPE = {
    "realm": REALM,
    "segments": [{"kind": "repository", "identifier": "r1"}],
}


async def _memory(
    client: AsyncClient,
    token: str,
    name: str,
    body: dict[str, Any],
    *,
    mutation: bool = False,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if mutation:
        headers["Idempotency-Key"] = str(uuid.uuid4())
    response = await client.post(f"/memory/v2/{name}", json=body, headers=headers)
    answer = response.json()
    assert isinstance(answer, dict)
    return answer


@pytest.mark.postgres
@pytest.mark.anyio
async def test_the_memory_transport_remembers_recalls_and_diagnoses_on_postgres(
    tmp_path: Path, database: PostgresDatabase
) -> None:
    """The memory surface end to end on a server composed from a ``store:``
    block, with no index and no Attic: two facts remembered, recalled by
    the lexical path with and without ``relevant_only``, one read back by
    its history, and the diagnostic service's snapshot read (the one
    producer site of slice 4 that no other test on PostgreSQL reaches)."""
    config = _config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = composition.build_application(config)
    async with LifespanManager(application), _client(application) as client:
        first = await _memory(
            client,
            token,
            "remember",
            {
                "scope": MEMORY_SCOPE,
                "classification": "internal",
                "facts": [{"body": "The staging cluster runs PostgreSQL 17."}],
            },
            mutation=True,
        )
        second = await _memory(
            client,
            token,
            "remember",
            {
                "scope": MEMORY_SCOPE,
                "classification": "internal",
                "facts": [{"body": "Kaniko builds the deploy images."}],
            },
            mutation=True,
        )
        recalled = await _memory(
            client,
            token,
            "recall",
            {
                "scope": MEMORY_SCOPE,
                "query": "which PostgreSQL does staging run",
                "as_given": True,
            },
        )
        strict = await _memory(
            client,
            token,
            "recall",
            {"scope": MEMORY_SCOPE, "query": "kaniko images", "relevant_only": True},
        )
        history = await _memory(
            client,
            token,
            "history",
            {"scope": MEMORY_SCOPE, "fact_id": first["result"]["fact_ids"][0]},
        )
        diagnosed = await _memory(
            client,
            token,
            "diagnose",
            {"scope": MEMORY_SCOPE, "classification": "internal"},
        )
        retrieved = await _call(client, token, "rest", "retrieve", _RETRIEVE)
    assert first["outcome"] == second["outcome"] == "committed", (first, second)
    assert "The staging cluster runs PostgreSQL 17." in [
        hit["body"] for hit in recalled["hits"]
    ]
    assert [hit["body"] for hit in strict["hits"]] == [
        "Kaniko builds the deploy images."
    ]
    assert [fact["body"] for fact in history["facts"]] == [
        "The staging cluster runs PostgreSQL 17."
    ]
    assert diagnosed["instance_id"] == str(INSTANCE), diagnosed
    # Without semantic: (slice 6) there is no index: lexical recall as above,
    # and retrieve disabled.
    assert recalled["policy"] == "fused/v1: body words"
    failure = retrieved["failure"]  # audited as retrieval_disabled
    assert (failure["code"], failure["retry"]) == ("invalid_request", "never")
    assert list(config.paths.data.iterdir()) == []
    lease_free(database)


# --- The offline owners on PostgreSQL ---------------------------------------------


@pytest.mark.postgres
def test_bootstrap_and_recovery_own_the_database_for_their_length(
    tmp_path: Path, database: PostgresDatabase, admin: psycopg.Connection[Any]
) -> None:
    """``bootstrap_realm`` and both branches of ``recover_realm`` (a root
    grant for a known principal, which mints nothing, and a new principal
    by label, with a credential) on a
    ``store:`` configuration: each takes the lease, publishes, writes
    through the fence and releases, so the next can own the database at
    once and the epoch has moved once for each."""
    config = _config(tmp_path, database.app)
    before = _epoch(admin)
    booted = bootstrap_realm(
        config,
        realm_id=REALM,
        label="operator",
        clock=lambda: NOW,
        uuid_factory=uuid.uuid4,
        entropy=secrets.token_bytes,
    )
    lease_free(database)
    reissued = recover_realm(
        config,
        realm_id=REALM,
        principal_id=booted.principal_id,
        label=None,
        clock=lambda: NOW,
        uuid_factory=uuid.uuid4,
        entropy=secrets.token_bytes,
    )
    lease_free(database)
    added = recover_realm(
        config,
        realm_id=REALM,
        principal_id=None,
        label="second",
        clock=lambda: NOW,
        uuid_factory=uuid.uuid4,
        entropy=secrets.token_bytes,
    )
    lease_free(database)
    assert _epoch(admin) == before + 3
    assert reissued.principal_id == booted.principal_id
    assert added.principal_id != booted.principal_id
    assert (reissued.credential_id, reissued.token) == (None, None)
    assert added.token is not None and added.token != booted.token
    counts = {
        table: admin.execute(f"SELECT count(*) FROM cairn.{table}").fetchone()
        for table in ("realms", "principals", "credentials")
    }
    assert counts == {"realms": (1,), "principals": (2,), "credentials": (2,)}
    assert list(config.paths.data.iterdir()) == []


# --- Semantic search on PostgreSQL (slice 6, PR 6.4b2) ------------------------------

# Note 2b, decision 7: the test embedder's character trigrams let "color" reach
# "colour" by meaning alone; the two share no Cairn token.
MEANING_ONLY = "colour"


def _semantic_config(
    tmp_path: Path, login: PostgresLogin, **delivery: int
) -> CairnConfig:
    """``_config`` with ``semantic:`` and a one-second delivery interval."""
    return _config(tmp_path, login).model_copy(
        update={
            "semantic": SemanticConfig(enabled=True),
            "delivery": DeliveryConfig(interval_seconds=1, **delivery),
        }
    )


async def _call(
    client: AsyncClient,
    token: str,
    transport: str,
    name: str,
    body: dict[str, Any],
    *,
    mutation: bool = False,
) -> dict[str, Any]:
    """One operation over REST or MCP: ``retrieve`` on ``/v1``, the rest on
    the memory surface. The answer document, a failure's included."""
    root = "/v1" if name == "retrieve" else "/memory/v2"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if transport == "rest":
        if mutation:
            headers["Idempotency-Key"] = str(uuid.uuid4())
        response = await client.post(f"{root}/{name}", json=body, headers=headers)
        answer = response.json()
    else:
        arguments = dict(body)
        if mutation:
            arguments[IDEMPOTENCY_KEY_ARGUMENT] = str(uuid.uuid4())
        response = await client.post(
            f"{root}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            headers={**headers, **MCP_HEADERS},
        )
        frame = response.json()
        answer = (
            frame["error"]["data"]
            if "error" in frame
            else json.loads(frame["result"]["content"][0]["text"])
        )
    assert isinstance(answer, dict), response.text
    return answer


async def _remember(
    client: AsyncClient, token: str, transport: str, *bodies: str
) -> list[str]:
    answer = await _call(
        client,
        token,
        transport,
        "remember",
        {
            "scope": MEMORY_SCOPE,
            "classification": "internal",
            "facts": [{"body": body} for body in bodies],
        },
        mutation=True,
    )
    assert answer["outcome"] == "committed", answer
    return list(answer["result"]["fact_ids"])


def _indexed(admin: psycopg.Connection[Any]) -> set[str]:
    return {
        str(row[0])
        for row in admin.execute("SELECT fact_id FROM cairn_index.fact_state")
    }


async def _soon(check: Any) -> None:
    """``_until`` for this section's conditions, which name themselves."""
    await _until(check, "a semantic index condition")


# A remembered fact is a candidate; retrieve admits only validated ones unless
# asked.
_RETRIEVE = {
    "scope": MEMORY_SCOPE,
    "query": "color",
    "budget": 65536,
    "trust_filters": ["candidate"],
}


@pytest.mark.postgres
@pytest.mark.anyio
async def test_the_application_role_needs_no_usage_on_the_vector_type(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
) -> None:
    """PostgreSQL asks for USAGE on a type only to create an object that
    depends on it, which is the owner's work: without it the store starts,
    a fact is written and indexed, meaning alone recalls it, and it starts
    again on the index it wrote."""
    admin.execute("REVOKE USAGE ON TYPE vector FROM PUBLIC")
    assert admin.execute(
        "SELECT has_type_privilege('cairn_app', 'vector', 'USAGE')"
    ).fetchone() == (False,)
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, "rest", MEANING_ONLY)
        await _soon(lambda: _indexed(admin) == {fact})
        first = _graded(await _call(client, token, "rest", "recall", _recall("color")))
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        again = _graded(await _call(client, token, "rest", "recall", _recall("color")))
    assert set(first) == set(again) == {fact}


async def _gauge(client: AsyncClient, depth: int) -> None:
    """Poll ``/metrics`` until a completed pass has set the projection
    outbox depth to ``depth``, for up to 25 s."""
    line = f'cairn_outbox_depth{{queue="projection"}} {depth:.1f}'
    with anyio.fail_after(25):
        while line not in (await client.get("/metrics")).text:  # noqa: ASYNC110 - a scraped gauge, not an event
            await anyio.sleep(0.1)


# Every graded query below has a content token and no identifier, so two
# lists are active: body words (BM25) and body vectors.
_GRADED_POLICY = recall_pipeline.policy(
    (recall_pipeline.BODY_WORDS, recall_pipeline.BODY_VECTORS),
    words_count=False,
    lookup_tier=False,
    relevant_only=True,
    degraded=False,
    convex=True,
)


# fused/v2 scores (weights words 3, vectors 2, each list's score over its
# best): best in every list that scores is 1.0; best in body words alone,
# with a vector list that also scores, is 3 / 5.
_BEST = 1.0
_WORDS_ONLY = 0.6


def _graded(answer: dict[str, Any]) -> dict[str, float]:
    """Each hit's relevance score, after checking the fused/v2 policy."""
    assert answer["semantic_degraded"] is False, answer
    assert answer["policy"] == "fused/v2: body words, body vectors", answer
    return {hit["fact_id"]: hit["relevance_score"] for hit in answer["hits"]}


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_fact_reachable_only_by_meaning_is_recalled_suggested_and_retrieved(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    transport: str,
) -> None:
    """The plan's useful outcome (slice 6, PR 6.4b2), with the test
    embedder: a fact that shares no word with the query is remembered;
    once the server's own delivery worker has indexed it, recall and the
    first recall page return it graded, suggest offers it, and retrieve
    returns it."""
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = composition.build_application(config)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, transport, MEANING_ONLY)
        await _soon(lambda: fact in _indexed(admin))
        query = {"scope": MEMORY_SCOPE, "query": "color"}
        recalled = await _call(client, token, transport, "recall", query)
        page = await _call(client, token, transport, "recall-page", query)
        suggested = await _call(
            client,
            token,
            transport,
            "suggest",
            {
                "scope": MEMORY_SCOPE,
                "expected_instance_id": str(INSTANCE),
                "observation": "color",
            },
        )
        retrieved = await _call(client, token, transport, "retrieve", _RETRIEVE)
    for answer in (recalled, page):
        # No shared word: the only pooled grade, best in the one list
        # that scores.
        assert _graded(answer) == {fact: _BEST}
    assert suggested["semantic_degraded"] is False, suggested
    assert [
        [hit["fact_id"] for hit in item["facts"]] for item in suggested["items"]
    ] == [[fact]]
    assert suggested["policy"] == _GRADED_POLICY, suggested
    assert suggested["items"][0]["facts"][0]["relevance_score"] == _BEST
    assert [hit["fact_id"] for hit in retrieved["hits"]] == [fact], retrieved
    lease_free(database)


class _StubEmbedder:
    """One side of ``_Stub``: the test embedder's vectors, presenting the
    production model and dimension as both real embedders do."""

    config = DeterministicEmbedder.config

    def __init__(self, stub: _Stub, *, query: bool) -> None:
        self._stub, self._query = stub, query

    async def create_batch(self, texts: list[str], /) -> list[list[float]]:
        stub = self._stub
        if self._query:
            stub.queries += 1
            if stub.stalled:
                stub.release.wait(30)
        else:
            stub.batches += 1
            if any(marker in text for marker in stub.held for text in texts):
                stub.waiting.set()
                stub.release.wait(30)
            if any(marker in text for marker in stub.refused for text in texts):
                raise EmbeddingError("embedding_invalid")
        return [deterministic_vector(text) for text in texts]


class _Stub:
    """An embedder the test holds by the hand, neither the test embedder's
    class nor the provider's, so composition may pair it with either space:
    a projection batch with a ``refused`` marker in a text fails, one with a
    ``held`` marker waits (bounded) until ``release``, and while ``stalled``
    every query waits likewise. Nothing opens a socket."""

    def __init__(self) -> None:
        self.refused: set[str] = set()
        self.held: set[str] = set()
        self.stalled = False
        self.waiting = threading.Event()
        self.release = threading.Event()
        self.queries = 0
        self.batches = 0
        # Per production build: (given the file's key, ambient key intact).
        self.key_checks: list[tuple[bool, bool]] = []
        self.query = _StubEmbedder(self, query=True)
        self.projection = _StubEmbedder(self, query=False)

    def close(self) -> None:
        """Nothing to close."""


# Harmless stand-ins: a key file's value, and an ambient key that must survive.
_FILE_KEY = "sk-stub-key"
_AMBIENT_KEY = "ambient-sentinel-not-a-key"


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Stub]:
    """``_Stub`` in place of both embedders composition can build; the key
    the production one is given is recorded. Released at the end, so that
    no held call outlives the test."""
    found = _Stub()

    def production(key: str) -> _Stub:
        found.key_checks.append(
            (key == _FILE_KEY, os.environ.get("OPENAI_API_KEY") == _AMBIENT_KEY)
        )
        return found

    monkeypatch.setattr(composition, "build_deterministic_embedding", lambda _: found)
    monkeypatch.setattr(composition, "open_openai_embedding", production)
    yield found
    found.release.set()


@pytest.fixture
def logged(monkeypatch: pytest.MonkeyPatch) -> Recorded:
    """The application's log lines, with the real delivery worker."""
    found = Recorded()
    logger = configure_logging(found.log)
    monkeypatch.setattr(composition, "configure_logging", lambda stream: logger)
    return found


def _rows(admin: psycopg.Connection[Any]) -> list[tuple[str, str, int]]:
    """The projection outbox: fact, kind and attempts, oldest first."""
    return [
        (str(fact), kind, attempts)
        for fact, kind, attempts in admin.execute(
            "SELECT fact_id, kind, attempts FROM cairn.projection_outbox "
            "ORDER BY sequence"
        )
    ]


async def _serving(config: CairnConfig, database: PostgresDatabase) -> Any:
    await anyio.to_thread.run_sync(lease_free, database)
    return composition.build_application(config)


def _recall(query: str) -> dict[str, Any]:
    return {"scope": MEMORY_SCOPE, "query": query}


def _compatible_config(
    tmp_path: Path, login: PostgresLogin, width: int = 8, *, floor: float = 0.60
) -> CairnConfig:
    return _semantic_config(tmp_path, login).model_copy(
        update={
            "mode": "production",
            "semantic": SemanticConfig(
                enabled=True,
                base_url="http://127.0.0.1:1/v1",
                model="site-model",
                model_revision="revision-one",
                native_dimension=width,
                dimension=width,
                retrieve_similarity_floor=floor,
                query_prefix="q: ",
                document_prefix="d: ",
                max_input_bytes=520,
            ),
        }
    )


def _compatible_reply(vectors: list[list[float]]) -> httpx2.Response:
    return httpx2.Response(
        200,
        stream=httpx2.ByteStream(
            json.dumps(
                {
                    "model": "site-model",
                    "data": [
                        {"index": index, "embedding": vector}
                        for index, vector in enumerate(vectors)
                    ],
                }
            ).encode()
        ),
    )


def _config_file(config: CairnConfig, directory: Path) -> str:
    """``config`` as a file ``cairn`` reads."""
    path = directory / f"config-{uuid.uuid4().hex[:8]}.yaml"
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")), "utf-8")
    return str(path)


@pytest.fixture
def unactivated_database(
    pytestconfig: pytest.Config,
    database: PostgresDatabase,
    postgres_empty_database: PostgresDatabase,
) -> PostgresDatabase:
    """Load real catalogue data with no receipt, then prepare the gate and grants."""
    tools = postgres_tools(pytestconfig)
    archive = tools.dump(
        database.backup,
        "--schema=cairn",
        "--schema=cairn_index",
        "--exclude-table-data=cairn.instance_gate",
        "--exclude-table-data=cairn.store_activation",
    )
    target = postgres_empty_database
    tools.restore(
        target.owner,
        archive,
        "--single-transaction",
        "--no-owner",
        "--no-acl",
        "--exit-on-error",
    )
    apply_privileges(target.owner.login())
    with pg_connect(target.owner.conninfo()) as owner:
        owner.execute("INSERT INTO cairn.instance_gate VALUES (1, 0, NULL)")
        assert owner.execute(
            "SELECT instance_id FROM cairn.catalogue_metadata"
        ).fetchall() == [(str(INSTANCE),)]
        assert owner.execute("SELECT * FROM cairn.store_activation").fetchall() == []
    return target


@pytest.mark.postgres
def test_a_loaded_catalogue_refuses_serving_and_offline_commands_until_activation(
    tmp_path: Path,
    unactivated_database: PostgresDatabase,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def start_lifespan(server: cli._Server, sockets: object = None) -> None:
        # Exercise the real serve lifespan without binding a listener.
        await server.lifespan.startup()
        assert server.lifespan.should_exit
        server.should_exit = True

    monkeypatch.setattr(cli._Server, "startup", start_lifespan)
    target = unactivated_database
    config = _config_file(_config(tmp_path, target.app), tmp_path)
    semantic = _config_file(_semantic_config(tmp_path, target.app), tmp_path)
    refused = '{"code": "data_unavailable", "detail": "store_not_activated", "status": "error"}'
    # serve's real lifespan runs in this process: never let it freeze it.
    collector: list[str] = []
    monkeypatch.setattr(gc, "collect", lambda *arguments: collector.append("collect"))
    monkeypatch.setattr(gc, "freeze", lambda: collector.append("freeze"))
    with pytest.raises(SystemExit) as served:
        cli.main(["serve", "--config", config])
    assert served.value.code == 3
    assert "freeze" not in collector
    captured = capsys.readouterr()
    assert captured.out == ""
    *logs, last = captured.err.splitlines()
    assert last == refused
    failures = [
        line
        for line in map(json.loads, logs)
        if line.get("event") == "runtime_start_failed"
    ]
    assert [(line["failure_code"], line["detail"]) for line in failures] == [
        ("store_invalid", "store_not_activated")
    ]

    lease_free(target)
    assert cli.main(["verify", "--config", config]) == 3
    assert capsys.readouterr() == (
        "",
        '{"code": "catalogue_unavailable", "detail": "store_not_activated", "status": "error"}\n',
    )
    for command in ("rebuild-index", "repair-index"):
        lease_free(target)
        assert cli.main([command, "--config", config]) == 4
        assert capsys.readouterr() == (
            "",
            '{"code": "retrieval_index_disabled", "status": "error"}\n',
        )
        lease_free(target)
        assert cli.main([command, "--config", semantic]) == 3
        assert capsys.readouterr() == ("", refused + "\n")
    with pg_connect(target.conninfo()) as admin:
        assert _gate(admin) == (1, 0, None)
    _free(target)


@pytest.mark.postgres
def test_reprovisioning_a_loaded_catalogue_leaves_it_unactivated(
    unactivated_database: PostgresDatabase,
) -> None:
    target = unactivated_database
    login = target.owner.login()
    with pg_connect(target.conninfo(), autocommit=True) as admin:
        migrated = pg_migration.migrate_catalogue(login, INSTANCE, lambda: NOW)
        assert migrated == Current(4)
        assert admin.execute("SELECT * FROM cairn.store_activation").fetchall() == []
        assert initialise_instance(login, INSTANCE, NOW) == Current(4)
        assert admin.execute("SELECT * FROM cairn.store_activation").fetchall() == []
        apply_privileges(login)
        assert admin.execute("SELECT * FROM cairn.store_activation").fetchall() == []
        assert _gate(admin) == (1, 0, None)


@pytest.mark.postgres
def test_restore_can_verify_an_unactivated_catalogue_under_its_own_identity(
    tmp_path: Path,
    unactivated_database: PostgresDatabase,
) -> None:
    target = unactivated_database
    config = _config(tmp_path, target.app)
    wrong = config.model_copy(update={"instance_id": uuid.uuid4()})
    with pg_connect(target.conninfo(), autocommit=True) as admin:
        owner = ownership.open_owner(wrong, allow_unactivated=True)
        with pytest.raises(LeaseError) as refused:
            owner.acquire()
        assert refused.value.code == "instance_mismatch"
        assert _gate(admin) == (1, 0, None)

        owner = ownership.open_owner(config, allow_unactivated=True)
        try:
            lease_free(target)
            owned = owner.acquire()
            assert verify_store(owned.store, INSTANCE).instance_id == INSTANCE
            assert _epoch(admin) == 1
            assert (
                admin.execute("SELECT * FROM cairn.store_activation").fetchall() == []
            )
        finally:
            owner.release()
    _free(target)


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_an_unindexed_or_refused_fact_is_found_by_its_words_and_counted(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
    logged: Recorded,
    capsys: pytest.CaptureFixture[str],
    transport: str,
) -> None:
    """Rulings 1 and 2: beside an indexed fact, one the embedder always
    refuses and one not yet indexed (its batch held) each come back on
    word overlap with no grade, while the indexed one stays graded and
    ``semantic_degraded`` stays false. The operator sees the refused one:
    its row's attempts rise, the delivery log counts it failed, the gauge
    keeps it queued, and ``cairn verify`` counts it missing, exit 0."""
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    stub.refused.add("refused")
    stub.held.add("pending")
    async with LifespanManager(application), _client(application) as client:
        try:
            (indexed,) = await _remember(client, token, transport, "colour sky")
            await _soon(lambda: indexed in _indexed(admin))
            (refused,) = await _remember(client, token, transport, "refused sky")
            await _soon(lambda: [row[2] > 1 for row in _rows(admin)] == [True])
            (pending,) = await _remember(client, token, transport, "pending sky")
            await anyio.to_thread.run_sync(stub.waiting.wait, 30)
            scores = _graded(
                await _call(client, token, transport, "recall", _recall("color sky"))
            )
        finally:
            stub.release.set()
        await _soon(lambda: pending in _indexed(admin))
        await _soon(lambda: _rows(admin)[-1][0] == refused)
        await anyio.sleep(1.5)  # a pass that ends with the refused row alone
        metrics = (await client.get("/metrics")).text
    await anyio.to_thread.run_sync(lease_free, database)
    assert set(scores) == {indexed, refused, pending}
    # Each shares only "sky" ("colour" is not "color"), so BM25 ties and
    # each is best in body words. Only the indexed fact has a pooled grade.
    assert scores == {
        indexed: _BEST,
        pending: _WORDS_ONLY,
        refused: _WORDS_ONLY,
    }
    assert [(row[0], row[1]) for row in _rows(admin)] == [(refused, "fact-ingested")]
    assert 'cairn_outbox_depth{queue="projection"} 1.0' in metrics
    assert any(
        line["failed"] >= 1 for line in logged.named("projection_delivery_completed")
    )
    capsys.readouterr()
    assert cli._run_verify(config) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["semantic_index"] == {
        "outcome": "index_behind",
        "indexed": 2,
        "missing": 1,
        "defective": 0,
    }


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_query_that_cannot_be_embedded_falls_back_within_the_wait(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
    logged: Recorded,
    transport: str,
) -> None:
    """With query embedding stalled, Recall and Retrieve both answer by
    word overlap within the 3 s wait plus store time. Recall marks the
    failed semantic attempt with ``semantic_degraded``. Each reached the
    query-vector wait, so each reports ``query_embedding_wait_ms``; on the
    real clock only what nesting guarantees is asserted: the wait's span
    lies inside the request's, on the same clock."""
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        try:
            (fact,) = await _remember(client, token, transport, "colour sky")
            await _soon(lambda: fact in _indexed(admin))
            stub.stalled = True
            started = anyio.current_time()
            recalled = await _call(client, token, transport, "recall", _recall("sky"))
            recall_wait = anyio.current_time() - started
            started = anyio.current_time()
            retrieved = await _call(
                client, token, transport, "retrieve", {**_RETRIEVE, "query": "sky"}
            )
            retrieve_wait = anyio.current_time() - started
        finally:
            stub.release.set()
    await anyio.to_thread.run_sync(lease_free, database)
    assert recalled["semantic_degraded"] is True, recalled
    assert [hit["fact_id"] for hit in recalled["hits"]] == [fact]
    assert 2.5 < recall_wait < 5.0, recall_wait
    assert [hit["fact_id"] for hit in retrieved["hits"]] == [fact], retrieved
    assert 2.5 < retrieve_wait < 5.0, retrieve_wait
    assert stub.queries == 2
    for operation in ("memory_recall", "retrieve"):
        (line,) = _completed(logged, operation)
        assert set(line) == _REQUEST_FIELDS | {"query_embedding_wait_ms"}
        assert 0.0 <= line["query_embedding_wait_ms"] <= line["duration_ms"]


# Every ``request_completed`` field of a request that never asked
# ``PostgresIndex`` for a query vector.
_REQUEST_FIELDS = {"correlation_id", "duration_ms", "event", "operation"}
_REQUEST_FIELDS |= {"outcome_code", "time", "transport"}


def _completed(logged: Recorded, operation: str) -> list[dict[str, Any]]:
    return [
        line
        for line in logged.named("request_completed")
        if line.get("operation") == operation
    ]


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_request_reports_its_query_embedding_wait_and_no_other_does(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
    logged: Recorded,
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
) -> None:
    """Slice 7, S5 restated, on a controlled clock for the index alone: a
    graded recall's ``request_completed`` reports exactly its one sample,
    from asking for the query vector (the first of each four readings) to
    the end of the wait for it (the fourth; the others give the time left),
    and suggest over two facts exactly the sum of its two. Remember and a
    recall refused at admission never ask for a vector and have no such
    field. Only the name ``time``
    in ``pg_index`` is replaced, so the middleware's ``duration_ms`` still
    reads the real clock."""
    readings = [10.0, 10.0, 10.0, 10.25, 20.0, 20.0, 20.0, 20.5]
    readings += [30.0, 30.0, 30.0, 30.125]
    monkeypatch.setattr(
        pg_index_module, "time", SimpleNamespace(monotonic=lambda: readings.pop(0))
    )
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    elsewhere = {"realm": "elsewhere", "segments": []}
    async with LifespanManager(application), _client(application) as client:
        facts = await _remember(client, token, transport, "colour sky", "colour sea")
        await _soon(lambda: set(facts) <= _indexed(admin))
        recalled = await _call(client, token, transport, "recall", _recall("color"))
        suggested = await _call(
            client,
            token,
            transport,
            "suggest",
            {
                "scope": MEMORY_SCOPE,
                "expected_instance_id": str(INSTANCE),
                "fact_ids": facts,
            },
        )
        refused = await _call(
            client, token, transport, "recall", {**_recall("color"), "scope": elsewhere}
        )
    await anyio.to_thread.run_sync(lease_free, database)
    assert set(_graded(recalled)) == set(facts)
    assert suggested["semantic_degraded"] is False, suggested
    assert "hits" not in refused, refused
    assert stub.queries == 3 and readings == []
    (recall_line, refused_line) = _completed(logged, "memory_recall")
    (suggest_line,) = _completed(logged, "memory_suggest")
    for line, wait in ((recall_line, 250.0), (suggest_line, 500.0 + 125.0)):
        assert set(line) == _REQUEST_FIELDS | {"query_embedding_wait_ms"}
        assert line["query_embedding_wait_ms"] == wait
    (remember_line,) = _completed(logged, "memory_remember")
    assert set(remember_line) == set(refused_line) == _REQUEST_FIELDS


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_staged_rebuild_drains_while_ingest_and_search_complete(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ruling 3 and decision 11: ``cairn rebuild-index`` on PostgreSQL
    queues a row for every fact, clears the index and releases the lease,
    reading no key and calling no provider. Served again, the delivery worker re-embeds; with
    a batch held part way through, an ingest commits and recall grades
    over the facts indexed so far, with the flag false. Then, stopped, a
    fact missing a chunk: ``cairn verify`` counts it defective and changes
    nothing, ``cairn repair-index --dry-run`` reports it owed
    and queues nothing, and ``cairn repair-index`` queues it."""
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        # Two calls, so that the sea is recorded, and so queued, after the sky.
        facts = [
            *await _remember(client, token, "rest", "colour sky"),
            *await _remember(client, token, "rest", "colour sea"),
        ]
        await _soon(lambda: _indexed(admin) == set(facts))
    await anyio.to_thread.run_sync(lease_free, database)
    # In production mode with no key file: the command reads no key.
    offline = config.model_copy(update={"mode": "production"})
    capsys.readouterr()
    assert cli.main(["rebuild-index", "--config", _config_file(offline, tmp_path)]) == 0
    staged = json.loads(capsys.readouterr().out)
    assert (staged["status"], staged["queued"]) == ("ok", 2)
    assert _indexed(admin) == set()
    assert sorted(row[0] for row in _rows(admin)) == sorted(facts)
    assert not offline.paths.credentials.exists() and stub.key_checks == []
    stub.held.add("sea")
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        try:
            await anyio.to_thread.run_sync(stub.waiting.wait, 30)
            (added,) = await _remember(client, token, "rest", "colour sun")
            scores = _graded(
                await _call(client, token, "rest", "recall", _recall("color sky sea"))
            )
            indexed = _indexed(admin)
        finally:
            stub.release.set()
        await _soon(lambda: _indexed(admin) == {*facts, added})
    await anyio.to_thread.run_sync(lease_free, database)
    assert indexed == {facts[0]}
    # The sky and the sea each share one word whose BM25 ties, so both are
    # best in body words; only the sky has a pooled grade.
    assert scores == {facts[0]: _BEST, facts[1]: _WORDS_ONLY}
    chunks = "SELECT count(*) FROM cairn_index.fact_chunk WHERE fact_id = %s"
    admin.execute("DELETE FROM cairn_index.fact_chunk WHERE fact_id = %s", (facts[0],))
    capsys.readouterr()
    assert cli._run_verify(config) == 0
    verified = json.loads(capsys.readouterr().out)["semantic_index"]
    assert verified == {
        "outcome": "index_behind",
        "indexed": 2,
        "missing": 0,
        "defective": 1,
    }
    assert admin.execute(chunks, (facts[0],)).fetchone() == (0,)
    assert _rows(admin) == []  # verify enqueues nothing
    path = _config_file(config, tmp_path)  # the rows are the test space's
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["repair-index", "--dry-run", "--config", path]) == 4
    dry = json.loads(capsys.readouterr().out)
    assert _rows(admin) == []
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["repair-index", "--config", path]) == 0
    repaired = json.loads(capsys.readouterr().out)
    assert [(dry[k], repaired[k]) for k in ("status", "affected", "queued")] == [
        ("partial", "ok"),
        (1, 1),
        (0, 1),
    ]
    assert [(row[0], row[1]) for row in _rows(admin)] == [(facts[0], "fact-rebuild")]


@pytest.mark.postgres
@pytest.mark.anyio
async def test_first_enabling_semantic_backfills_only_within_the_repair_cap(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
    logged: Recorded,
) -> None:
    """Ruling 3 and answer 4: facts remembered without ``semantic:`` have
    no rows. Enabled with ``repair_cap`` below their number, start-up
    repair queues nothing, logs ``projection_repair_over_cap`` and recall
    stays graded over the empty index; with the cap above it, they are
    queued, recall grades over those indexed while the rest wait, and the
    projection gauge falls from one to zero across completed passes."""
    plain = _config(tmp_path, database.app)
    token = _bootstrap(plain, database)
    application = await _serving(plain, database)
    async with LifespanManager(application), _client(application) as client:
        # Two calls, so that the sea is recorded, and so queued, after the sky.
        facts = [
            *await _remember(client, token, "rest", "colour sky"),
            *await _remember(client, token, "rest", "colour sea"),
        ]
    assert _rows(admin) == []
    application = await _serving(
        _semantic_config(tmp_path, database.app, repair_cap=1), database
    )
    async with LifespanManager(application), _client(application) as client:
        await _soon(lambda: logged.named("projection_repair_over_cap") != [])
        under = _graded(
            await _call(client, token, "rest", "recall", _recall("color sky"))
        )
    assert [
        line["remaining"] for line in logged.named("projection_repair_over_cap")
    ] == [2]
    assert _rows(admin) == [] and _indexed(admin) == set()
    # An empty vector list scores nothing: the sky is best in words alone.
    assert under == {facts[0]: _BEST}
    stub.refused = {"sea"}
    application = await _serving(
        _semantic_config(tmp_path, database.app, repair_cap=2), database
    )
    async with LifespanManager(application), _client(application) as client:
        await _gauge(client, 1)  # a pass completed with the sea owed
        over = _graded(
            await _call(client, token, "rest", "recall", _recall("color sky sea"))
        )
        queued = _rows(admin)
        stub.refused = set()
        await _gauge(client, 0)
        await _soon(lambda: _indexed(admin) == set(facts))
    await anyio.to_thread.run_sync(lease_free, database)
    assert [(row[0], row[1]) for row in queued] == [(facts[1], "fact-rebuild")]
    # As in the batch test: words tie, only the sky has a pooled grade.
    assert over == {facts[0]: _BEST, facts[1]: _WORDS_ONLY}


def _questions(admin: psycopg.Connection[Any]) -> set[tuple[str, int]]:
    return {
        (str(fact), ordinal)
        for fact, ordinal in admin.execute(
            "SELECT fact_id, ordinal FROM cairn_index.fact_question"
        )
    }


@pytest.mark.postgres
@pytest.mark.anyio
async def test_question_vectors_switched_on_over_the_repair_cap_need_repair_index(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
    logged: Recorded,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Facts remembered with questions while question vectors are off have
    body vectors alone. Switched on with ``repair_cap`` below the number of
    facts with questions, start-up repair queues nothing and logs
    ``projection_repair_over_cap`` with the count owed; ``repair-index``
    queues them, and the next start embeds their questions alone."""
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        answer = await _call(
            client,
            token,
            "rest",
            "remember",
            {
                "scope": MEMORY_SCOPE,
                "classification": "internal",
                "facts": [
                    {"body": "colour sky", "questions": ["What colour is the sky?"]},
                    {
                        "body": "colour sea",
                        "questions": ["What colour is the sea?", "Is the sea blue?"],
                    },
                    {"body": "colour sun"},
                ],
            },
            mutation=True,
        )
        assert answer["outcome"] == "committed", answer
        facts = set(answer["result"]["fact_ids"])
        named = {
            bytes(body): str(fact)
            for fact, body in admin.execute("SELECT fact_id, body FROM cairn.facts")
        }
        sky, sea, sun = (
            named[body] for body in (b"colour sky", b"colour sea", b"colour sun")
        )
        assert {sky, sea, sun} == facts
        await _soon(lambda: _indexed(admin) == facts)
        await _soon(lambda: _rows(admin) == [])
    assert _questions(admin) == set()
    batches = stub.batches
    switched = _semantic_config(tmp_path, database.app, repair_cap=1).model_copy(
        update={"semantic": SemanticConfig(enabled=True, question_vectors=True)}
    )
    application = await _serving(switched, database)
    async with LifespanManager(application), _client(application):
        await _soon(lambda: logged.named("projection_repair_over_cap") != [])
    assert [
        line["remaining"] for line in logged.named("projection_repair_over_cap")
    ] == [2]
    assert (_rows(admin), _questions(admin), stub.batches) == ([], set(), batches)
    capsys.readouterr()
    path = _config_file(switched, tmp_path)
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["repair-index", "--config", path]) == 0
    assert json.loads(capsys.readouterr().out)["queued"] == 2
    assert {row[0] for row in _rows(admin)} == {sky, sea}
    application = await _serving(switched, database)
    async with LifespanManager(application), _client(application):
        await _soon(lambda: _rows(admin) == [])
    await anyio.to_thread.run_sync(lease_free, database)
    assert _questions(admin) == {(sky, 0), (sea, 0), (sea, 1)}
    assert stub.batches == batches + 2  # one request a fact, its questions


@pytest.mark.postgres
@pytest.mark.anyio
async def test_the_operator_sequence_embeds_the_statements_of_stored_facts(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As the operations guide gives it: ``derive-descriptors --recipe
    statements/v1`` with the server stopped queues nothing; with
    ``semantic.statement_vectors`` on, ``repair-index`` queues the long fact
    alone and the next start embeds its statements in one request.
    ``rebuild-index`` clears them and the start after it embeds them again."""
    plain = _semantic_config(tmp_path, database.app, repair_cap=0).model_copy(
        update={
            "descriptor_provider": DescriptorProviderConfig(
                base_url="http://127.0.0.1:9/v1", model="small"
            )
        }
    )
    token = _bootstrap(plain, database)
    application = await _serving(plain, database)
    async with LifespanManager(application), _client(application) as client:
        long = "The sky is blue at noon and red at dusk. " + "It is wide. " * 40
        (sky, sun) = await _remember(client, token, "rest", long, "colour sun")
        await _soon(lambda: _indexed(admin) == {sky, sun})
        await _soon(lambda: _rows(admin) == [])
    said = ["The sky is blue at noon.", "The sky is red at dusk."]

    class Provider:
        def complete(self, payload: dict[str, object]) -> derive_descriptors.Answer:
            return derive_descriptors.Answer(content=json.dumps({"statements": said}))

    monkeypatch.setattr(
        derive_descriptors, "ChatCompletionsProvider", lambda *_: Provider()
    )
    ((principal,),) = admin.execute(
        "SELECT principal_id FROM cairn.principals LIMIT 1"
    ).fetchall()
    switched = plain.model_copy(
        update={"semantic": SemanticConfig(enabled=True, statement_vectors=True)}
    )
    path = _config_file(switched, tmp_path)

    async def command(*arguments: str) -> dict[str, Any]:
        capsys.readouterr()
        await anyio.to_thread.run_sync(lease_free, database)
        assert cli.main([*arguments, "--config", path]) == 0
        printed: dict[str, Any] = json.loads(capsys.readouterr().out)
        return printed

    derived = await command(
        "derive-descriptors", "--recipe", "statements/v1", "--realm",
        REALM, "--principal", str(principal), "--send-to",
        "127.0.0.1", "--max-requests", "5",
    )  # fmt: skip
    assert (derived["described"], _rows(admin)) == (1, [])
    batches = stub.batches
    assert (await command("repair-index"))["queued"] == 1
    assert [row[0] for row in _rows(admin)] == [sky]
    for spent in (1, 1 + 2 + 2 + 1):  # then two bodies of two requests as well
        application = await _serving(switched, database)
        async with LifespanManager(application), _client(application):
            await _soon(lambda: _rows(admin) == [])
        assert _questions(admin) == {(sky, 0), (sky, 1)}
        assert stub.batches == batches + spent
        if spent == 1:
            assert (await command("rebuild-index"))["queued"] == 2
            assert _questions(admin) == set()
    await anyio.to_thread.run_sync(lease_free, database)

    # Served with the setting on, recall-family answers rank by the
    # statements; suggest's full policy says so.
    application = await _serving(switched, database)
    async with LifespanManager(application), _client(application) as client:
        for operation in ("recall", "recall-page"):
            answer = await _call(client, token, "rest", operation, _recall("colour"))
            assert answer["semantic_degraded"] is False and answer["hits"]
            assert answer["policy"] == "fused/v2: body words, body vectors"
        suggested = await _call(
            client, token, "rest", "suggest",
            {
                "scope": MEMORY_SCOPE,
                "expected_instance_id": str(INSTANCE),
                "observation": "colour",
            },
        )  # fmt: skip
        assert suggested["semantic_degraded"] is False
        assert "the best 512 raised half-way to their best" in suggested["policy"]
        assert suggested["policy"] in recall_pipeline.fused_policies()
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_local_representation_change_repairs_at_startup(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
    logged: Recorded,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _semantic_config(tmp_path, database.app, repair_cap=2)
    token = _bootstrap(config, database)
    path = _config_file(config, tmp_path)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        assert (
            _graded(await _call(client, token, "rest", "recall", _recall("color")))
            == {}
        )
        (sky,) = await _remember(client, token, "rest", "colour sky")
        (sea,) = await _remember(client, token, "rest", "colour sea")
        await _soon(lambda: _indexed(admin) == {sky, sea})
        await _soon(lambda: _rows(admin) == [])

    stored = "SELECT DISTINCT space, identity, vector_dims(pooled) FROM cairn_index.fact_state"
    ((space, identity, width),) = admin.execute(stored).fetchall()
    recipe = semantic_evidence.local_representation_recipe()
    monkeypatch.setattr(
        semantic_evidence,
        "local_representation_recipe",
        lambda: {**recipe, "version": "cairn.fact-local-vector/next"},
    )
    capsys.readouterr()
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["verify", "--config", path]) == 0
    assert json.loads(capsys.readouterr().out)["semantic_index"] == {
        "outcome": "index_behind",
        "indexed": 0,
        "missing": 0,
        "defective": 2,
    }
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["repair-index", "--dry-run", "--config", path]) == 4
    assert json.loads(capsys.readouterr().out)["affected"] == 2
    assert _rows(admin) == []

    capped = _semantic_config(tmp_path, database.app, repair_cap=1)
    application = await _serving(capped, database)
    async with LifespanManager(application), _client(application) as client:
        await _soon(lambda: bool(logged.named("projection_repair_over_cap")))
        assert (
            _graded(await _call(client, token, "rest", "recall", _recall("color")))
            == {}
        )
        assert _rows(admin) == []
    assert admin.execute(stored).fetchall() == [(space, identity, width)]

    before = stub.batches
    stub.held.add("sky")
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        try:
            assert await anyio.to_thread.run_sync(stub.waiting.wait, 10)
            assert {(fact, kind) for fact, kind, _ in _rows(admin)} == {
                (sky, "fact-rebuild"),
                (sea, "fact-rebuild"),
            }
            assert (
                _graded(await _call(client, token, "rest", "recall", _recall("color")))
                == {}
            )
        finally:
            stub.release.set()
        await _soon(lambda: _rows(admin) == [])
    assert not logged.named("semantic_index_refused")
    assert stub.batches == before + 4
    ((new_space, new_identity, new_width),) = admin.execute(stored).fetchall()
    assert (new_space, new_width) == (space, width)
    assert new_identity != identity
    capsys.readouterr()
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["verify", "--config", path]) == 0
    assert json.loads(capsys.readouterr().out)["semantic_index"] == {
        "outcome": "index_consistent",
        "indexed": 2,
        "missing": 0,
        "defective": 0,
    }


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_space_change_requires_rebuild_and_serves_lexical_until_then(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A mode change needs the same stop and rebuild as a recipe change."""
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, "rest", MEANING_ONLY)
        await _soon(lambda: fact in _indexed(admin))
    test_identity = admin.execute(
        "SELECT identity FROM cairn_index.fact_state"
    ).fetchone()
    monkeypatch.setenv("OPENAI_API_KEY", _AMBIENT_KEY)
    production = config.model_copy(update={"mode": "production"})
    path = _config_file(production, tmp_path)
    application = await _serving(production, database)
    async with LifespanManager(application), _client(application) as client:
        previous_calls = (stub.queries, stub.batches)
        lexical = await _call(client, token, "rest", "recall", _recall(MEANING_ONLY))
        assert [hit["fact_id"] for hit in lexical["hits"]] == [fact]
        assert lexical["semantic_degraded"] is True
        assert (stub.queries, stub.batches) == previous_calls
        assert _rows(admin) == []
    assert [
        line["adapter_code"] for line in logged.named("semantic_index_refused")
    ] == ["embedding_space_rebuild_required"]
    assert (
        admin.execute("SELECT identity FROM cairn_index.fact_state").fetchone()
        == test_identity
    )
    capsys.readouterr()
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["verify", "--config", path]) == 4
    assert (
        json.loads(capsys.readouterr().err)["code"]
        == "embedding_space_rebuild_required"
    )
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["repair-index", "--config", path]) == 4
    assert (
        json.loads(capsys.readouterr().err)["code"]
        == "embedding_space_rebuild_required"
    )
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["rebuild-index", "--config", path]) == 0
    assert json.loads(capsys.readouterr().out)["queued"] == 1
    assert _indexed(admin) == set()
    config.paths.credentials.mkdir(exist_ok=True)
    (config.paths.credentials / composition.OPENAI_API_KEY_FILE).write_text(
        _FILE_KEY + "\n", "utf-8"
    )
    application = await _serving(production, database)
    async with LifespanManager(application), _client(application) as client:
        await _soon(lambda: fact in _indexed(admin))
        graded = _graded(await _call(client, token, "rest", "recall", _recall("color")))
    await anyio.to_thread.run_sync(lease_free, database)
    assert (
        admin.execute("SELECT identity FROM cairn_index.fact_state").fetchone()
        != test_identity
    )
    # No shared word: the only pooled grade, best in the one list that scores.
    assert graded == {fact: _BEST}
    assert stub.key_checks == [(True, True)]
    # After the index has closed as well; a boolean, so that a failure
    # cannot render the environment.
    ambient_preserved = os.environ.get("OPENAI_API_KEY") == _AMBIENT_KEY
    assert ambient_preserved


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["provider", "store"])
async def test_startup_retry_restores_graded_recall(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
    failure: str,
) -> None:
    recovered = threading.Event()
    attempts = 0
    if failure == "provider":
        # Use the default recipe to exercise graded recall before stage 2
        # makes configured-recipe evidence admissible.
        def probe(self: PostgresIndex) -> None:
            nonlocal attempts
            attempts += 1
            if not recovered.is_set():
                raise EmbeddingError("embedding_unavailable")

        monkeypatch.setattr(PostgresIndex, "_probe_embedding", probe)
        code = "embedding_unavailable"
    else:
        real_check = PostgresIndex.check_space

        def check_space(self: PostgresIndex) -> None:
            nonlocal attempts
            attempts += 1
            if not recovered.is_set():
                raise pg_index_module.PostgresIndexError("index_store_failed")
            real_check(self)

        monkeypatch.setattr(PostgresIndex, "check_space", check_space)
        code = "index_store_failed"

    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, "rest", MEANING_ONLY)
        lexical = await _call(client, token, "rest", "recall", _recall(MEANING_ONLY))
        assert [hit["fact_id"] for hit in lexical["hits"]] == [fact]
        assert lexical["semantic_degraded"] is True
        meaning = await _call(client, token, "rest", "recall", _recall("color"))
        assert meaning["hits"] == []
        assert meaning["semantic_degraded"] is True
        await _soon(lambda: attempts >= 2)
        assert [(row[0], row[2]) for row in _rows(admin)] == [(fact, 0)]
        assert not _indexed(admin)
        recovered.set()
        await _soon(lambda: not _rows(admin))
        meaning = await _call(client, token, "rest", "recall", _recall("color"))
        assert _graded(meaning) == {fact: _BEST}
    assert [
        line["adapter_code"] for line in logged.named("semantic_index_retrying")
    ] == [code]
    assert len(logged.named("semantic_index_recovered")) == 1
    assert not logged.named("semantic_index_refused")


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize(
    "refusal", [None, "embedding_invalid", "embedding_key_refused"]
)
async def test_compatible_startup_retries_only_transient_failures(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
    refusal: str | None,
) -> None:
    recovered = threading.Event()
    requests: list[list[str]] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        texts = json.loads(request.content)["input"]
        requests.append(texts)
        if recovered.is_set():
            return _compatible_reply([[1.0] + [0.0] * 7 for _ in texts])
        if refusal == "embedding_invalid":
            return _compatible_reply([[1.0] for _ in texts])
        status = 403 if refusal == "embedding_key_refused" else 503
        return httpx2.Response(status, stream=httpx2.ByteStream(b""))

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    monkeypatch.setattr(delivery, "INDEX_START_RETRY_SECONDS", 0.05)
    config = _compatible_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, "rest", MEANING_ONLY)
        lexical = await _call(client, token, "rest", "recall", _recall(MEANING_ONLY))
        assert [hit["fact_id"] for hit in lexical["hits"]] == [fact]
        assert lexical["semantic_degraded"] is True
        recovered.set()
        if refusal is None:
            await _soon(lambda: _indexed(admin) == {fact})
            assert len(logged.named("semantic_index_recovered")) == 1
            answer = await _call(client, token, "rest", "retrieve", _RETRIEVE)
            assert [hit["fact_id"] for hit in answer["hits"]] == [fact]
        else:
            await anyio.sleep(0.2)
            assert requests == [["q: Cairn embedding probe."]]
            assert [
                line["adapter_code"] for line in logged.named("semantic_index_refused")
            ] == [refusal]
            assert not logged.named("semantic_index_retrying")
            assert [(row[0], row[2]) for row in _rows(admin)] == [(fact, 0)]


@pytest.mark.postgres
@pytest.mark.anyio
async def test_compatible_drift_while_serving_degrades_recall_and_holds_projection(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """The provider turns every vector by a right angle under an unchanged
    name. One changed round that the next does not repeat is only
    unconfirmed. A lasting change whose confirming round is refused (a rate
    limit) is suspected and checked again soon, not in an interval; the
    next answered round confirms it, and it is logged and counted; a query
    answered only by meaning then stops being answered, recall says
    ``semantic_degraded``, retrieve logs the closed code, and a new fact
    waits in the outbox with its gauge kept current. The drift is recorded:
    a restart holds it without asking the provider, and only
    ``rebuild-index`` clears it, after which the start takes the changed
    model as the reference and both facts are embedded by it."""
    rounds = 2 * len(EMBEDDING_CANARIES)  # one round, both sides
    canaries = 0
    changed_from: int | None = None
    changed_until: int | None = None
    refused_at: int | None = None
    sent: list[float] = []  # each canary request's arrival
    base = 0  # where rounds start, moved by a round cut short

    def reply(request: httpx2.Request) -> httpx2.Response:
        nonlocal canaries
        texts = json.loads(request.content)["input"]
        changed = False
        if any(text.endswith(EMBEDDING_CANARIES) for text in texts):
            sent.append(time.monotonic())
            if canaries == refused_at:
                canaries += 1
                return httpx2.Response(429, stream=httpx2.ByteStream(b""))
            changed = changed_from is not None and changed_from <= canaries
            changed = changed and (changed_until is None or canaries < changed_until)
            canaries += 1
        elif changed_from is not None and changed_until is None:
            changed = True  # a lasting change applies to every request
        vector = [0.0, 1.0] if changed else [1.0, 0.0]
        return _compatible_reply([vector + [0.0] * 6 for _ in texts])

    def next_round() -> int:
        return base + ((canaries - base) // rounds + 1) * rounds

    async def checks(outcome: str) -> None:
        line = f'cairn_embedding_drift_checks_total{{outcome="{outcome}"}} '
        with anyio.fail_after(25):
            while line not in (await client.get("/metrics")).text:  # noqa: ASYNC110 - a scraped counter, not an event
                await anyio.sleep(0.05)

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    monkeypatch.setattr(pg_index_module, "CANARY_REQUEST_SECONDS", 0.0)
    # An interval far longer than the sooner check after a suspicion.
    monkeypatch.setattr(delivery, "INDEX_CHECK_SECONDS", 1.0)
    monkeypatch.setattr(delivery, "INDEX_CHECK_RETRY_SECONDS", 0.05)
    config = _compatible_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, "rest", MEANING_ONLY)
        await _soon(lambda: _indexed(admin) == {fact})
        await checks("match")
        # "hue" shares no word with the fact: only its vector finds it.
        by_meaning = await _call(client, token, "rest", "recall", _recall("hue"))
        assert [hit["fact_id"] for hit in by_meaning["hits"]] == [fact]
        assert by_meaning["semantic_degraded"] is False
        # One changed round, then the provider is as it was.
        changed_until = next_round() + rounds
        changed_from = changed_until - rounds
        await _soon(lambda: logged.named("embedding_drift_unconfirmed"))
        assert not logged.named("embedding_drift_detected")
        again = await _call(client, token, "rest", "recall", _recall("hue"))
        assert [hit["fact_id"] for hit in again["hits"]] == [fact]
        # A check whose first request is refused is unanswered: one log
        # line, and the next check comes soon, not an interval later.
        refused_at = next_round()
        await _soon(lambda: len(sent) > refused_at + 1)
        assert sent[refused_at + 1] - sent[refused_at] < 0.5
        (failed,) = logged.named("embedding_drift_check_failed")
        assert failed["adapter_code"] == "embedding_unavailable"
        base = refused_at + 1
        # A lasting change; the first request of its confirming round is
        # refused, then the provider answers again.
        changed_from = None
        refused_at = next_round() + rounds
        changed_until = None
        changed_from = refused_at - rounds
        await _soon(lambda: logged.named("embedding_drift_detected"))
        (suspected,) = logged.named("embedding_drift_suspected")
        assert suspected["adapter_code"] == "embedding_unavailable"
        assert suspected["similarity"] == 0.0
        (detected,) = logged.named("embedding_drift_detected")
        waited = datetime.fromisoformat(detected["time"]) - datetime.fromisoformat(
            suspected["time"]
        )
        assert waited.total_seconds() < 0.5  # the sooner check, not the interval
        metrics = (await client.get("/metrics")).text
        assert 'cairn_embedding_drift_checks_total{outcome="drift"} 1.0' in metrics
        assert "cairn_embedding_drift_min_similarity 0.0" in metrics
        assert "cairn_embedding_drift_held 1.0" in metrics
        lost = await _call(client, token, "rest", "recall", _recall("hue"))
        assert lost["hits"] == []
        assert lost["semantic_degraded"] is True
        lexical = await _call(client, token, "rest", "recall", _recall(MEANING_ONLY))
        assert [hit["fact_id"] for hit in lexical["hits"]] == [fact]
        assert lexical["semantic_degraded"] is True
        await _call(client, token, "rest", "retrieve", _RETRIEVE)
        (second,) = await _remember(client, token, "rest", "a later fact")
        await _gauge(client, 1)  # sampled while projection is held
        assert [(row[0], row[2]) for row in _rows(admin)] == [(second, 0)]
        assert _indexed(admin) == {fact}
    assert detected["adapter_code"] == "embedding_drift"
    assert detected["similarity"] == 0.0 and 0 <= detected["canary"] < rounds
    (unconfirmed,) = logged.named("embedding_drift_unconfirmed")
    assert unconfirmed["similarity"] == 0.0
    assert [
        line["adapter_code"] for line in logged.named("retrieve_semantic_degraded")
    ] == ["embedding_drift"]
    assert not logged.named("semantic_index_refused")
    ((recorded, canary),) = admin.execute(
        "SELECT similarity, canary FROM cairn_index.embedding_drift "
        "WHERE state = 'confirmed'"
    ).fetchall()
    assert (recorded, canary) == (0.0, detected["canary"])
    assert admin.execute(
        "SELECT state FROM cairn_index.embedding_drift"
    ).fetchall() == [("confirmed",)]
    # A restart holds the recorded drift and asks the provider nothing: the
    # held fact still waits, and recall still answers by words.
    before = len(sent)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        await _soon(lambda: logged.named("embedding_drift_held"))
        held = await _call(client, token, "rest", "recall", _recall("hue"))
        assert held["hits"] == [] and held["semantic_degraded"] is True
        await _gauge(client, 1)
        assert _indexed(admin) == {fact}
        # The held gauge survives the restart; loading a record is no check.
        metrics = (await client.get("/metrics")).text
        assert "cairn_embedding_drift_held 1.0" in metrics
        assert 'cairn_embedding_drift_checks_total{outcome="drift"}' not in metrics
    assert len(sent) == before
    (holding,) = logged.named("embedding_drift_held")
    assert holding["adapter_code"] == "embedding_drift"
    assert (holding["similarity"], holding["canary"]) == (0.0, detected["canary"])
    assert holding["drift_state"] == "confirmed"
    assert len(logged.named("embedding_references_taken")) == 1
    # rebuild-index clears the vectors, the references and the record; the
    # next start takes the changed model as the reference.
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["rebuild-index", "--config", _config_file(config, tmp_path)]) == 0
    for table in ("embedding_reference", "embedding_drift", "fact_state"):
        count = f"SELECT count(*) FROM cairn_index.{table}"
        assert admin.execute(count).fetchall() == [(0,)]
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        await _soon(lambda: _indexed(admin) == {fact, second})
        rebuilt = await _call(client, token, "rest", "recall", _recall("hue"))
        assert rebuilt["semantic_degraded"] is False
        assert {hit["fact_id"] for hit in rebuilt["hits"]} == {fact, second}
        assert "cairn_embedding_drift_held 0.0" in (await client.get("/metrics")).text
    assert len(logged.named("embedding_references_taken")) == 2
    await anyio.to_thread.run_sync(lease_free, database)


async def _drift_shown(application: Any, token: str, *, degraded: bool) -> Any:
    """diagnose's ``embedding_drift``, the same over REST and MCP and in the
    Python client, beside what search does at that moment: ``recall`` and
    ``suggest`` are degraded or not. Unasked, the answer is v3.1.x's."""
    request = {"scope": MEMORY_SCOPE, "classification": "internal"}
    asked = {**request, "include_embedding_drift": True}
    async with _client(application) as client:
        plain = await _call(client, token, "rest", "diagnose", request)
        rest = await _call(client, token, "rest", "diagnose", asked)
        mcp = await _call(client, token, "mcp", "diagnose", asked)
        recalled = await _call(client, token, "rest", "recall", _recall("hue"))
        suggested = await _call(
            client,
            token,
            "rest",
            "suggest",
            {
                "scope": MEMORY_SCOPE,
                "expected_instance_id": str(INSTANCE),
                "observation": "hue",
            },
        )
    assert set(plain) == {
        "instance_id",
        "product_version",
        "contract_identity",
        "contract_digest",
        "mcp_contract_digest",
        "principal_id",
        "principal_kind",
        "scope",
        "classification",
        "permissions",
        "evaluated_at",
        "permission_basis",
    }
    shown = rest["embedding_drift"]
    assert mcp["embedding_drift"] == shown
    for answer in (recalled, suggested):
        assert answer["semantic_degraded"] is degraded, answer
        assert ("body vectors" not in answer["policy"]) is degraded, answer
    assert ("semantic-unavailable" in suggested["policy"]) is degraded, suggested
    # The client requires TLS or a numeric loopback address.
    async with AsyncClient(
        transport=ASGITransport(app=application),
        base_url="http://127.0.0.1",
        headers={"Authorization": f"Bearer {token}"},
    ) as http:
        diagnostic = await MemoryClient(
            http,
            scope=Scope(REALM, (ScopeSegment("repository", "r1"),)),
            classification=Classification.INTERNAL,
        ).diagnose(expected_instance_id=INSTANCE, include_embedding_drift=True)
    assert diagnostic.status is ConnectionStatus.READY
    detected = shown["detected_at"]
    assert diagnostic.embedding_drift == DiagnosticEmbeddingDrift(
        shown["status"],
        shown["drift_state"],
        None if detected is None else datetime.fromisoformat(detected),
        shown["similarity"],
        shown["canary"],
    )
    return shown


def _drift_unheld(status: str) -> dict[str, object]:
    fields = ("drift_state", "detected_at", "similarity", "canary")
    return {"status": status, **dict.fromkeys(fields)}


@pytest.mark.postgres
@pytest.mark.anyio
async def test_diagnose_shows_the_embedding_drift_state(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """Not held while the provider is unchanged; held, with the confirmed
    row as stored, once a change while stopped is confirmed at the next
    start, and after a restart, which asks the provider nothing; not held
    once ``rebuild-index`` has lifted it; undetermined while the provider
    does not answer a start; no check on the route without one."""
    changed, answering = False, True
    canaries = 0

    def reply(request: httpx2.Request) -> httpx2.Response:
        nonlocal canaries
        if not answering:
            return httpx2.Response(503, stream=httpx2.ByteStream(b""))
        texts = json.loads(request.content)["input"]
        canaries += sum(1 for t in texts if t.endswith(EMBEDDING_CANARIES))
        vector = [0.0, 1.0] if changed else [1.0, 0.0]
        return _compatible_reply([vector + [0.0] * 6 for _ in texts])

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    monkeypatch.setattr(pg_index_module, "CANARY_REQUEST_SECONDS", 0.0)
    config = _compatible_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, "rest", MEANING_ONLY)
        await _soon(lambda: _indexed(admin) == {fact})
        shown = await _drift_shown(application, token, degraded=False)
        assert shown == _drift_unheld("not_held")
    changed = True
    application = await _serving(config, database)
    async with LifespanManager(application):
        await _soon(lambda: logged.named("embedding_drift_detected"))
        confirmed = await _drift_shown(application, token, degraded=True)
    ((state, detected, similarity, canary),) = admin.execute(
        "SELECT state, detected_at, similarity, canary FROM cairn_index.embedding_drift"
    ).fetchall()
    assert (state, similarity) == ("confirmed", 0.0)
    assert confirmed == {
        "status": "held",
        "drift_state": state,
        "detected_at": detected,
        "similarity": similarity,
        "canary": canary,
    }
    before = canaries
    application = await _serving(config, database)
    async with LifespanManager(application):
        await _soon(lambda: logged.named("embedding_drift_held"))
        assert await _drift_shown(application, token, degraded=True) == confirmed
    assert canaries == before
    assert cli.main(["rebuild-index", "--config", _config_file(config, tmp_path)]) == 0
    application = await _serving(config, database)
    async with LifespanManager(application):
        await _soon(lambda: _indexed(admin) == {fact})
        shown = await _drift_shown(application, token, degraded=False)
        assert shown == _drift_unheld("not_held")
    answering = False
    application = await _serving(config, database)
    async with LifespanManager(application):
        await _soon(lambda: logged.named("semantic_index_retrying"))
        shown = await _drift_shown(application, token, degraded=True)
        assert shown == _drift_unheld("undetermined")
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_diagnose_shows_no_drift_check_on_a_route_without_one(
    tmp_path: Path, database: PostgresDatabase
) -> None:
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application):
        shown = await _drift_shown(application, token, degraded=False)
        assert shown == _drift_unheld("no_check")
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("found", ["at_start", "on_retry"])
async def test_compatible_references_are_stored_and_a_change_while_stopped_is_drift(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
    found: str,
) -> None:
    """The first start stores its references. A restart with the provider
    unchanged asks one round, not two, and matches them. The provider then
    turns every vector by a right angle while Cairn is stopped: the next
    start confirms drift against the stored references, records it, and
    serves all the same, recall by words with ``semantic_degraded`` and a
    new fact held in the outbox; so does a retried start (the provider
    refused the first start's first request)."""
    changed = False
    refuse = False
    canaries: list[str] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        nonlocal refuse
        texts = json.loads(request.content)["input"]
        canaries.extend(t for t in texts if t.endswith(EMBEDDING_CANARIES))
        if refuse:
            refuse = False
            return httpx2.Response(429, stream=httpx2.ByteStream(b""))
        vector = [0.0, 1.0] if changed else [1.0, 0.0]
        return _compatible_reply([vector + [0.0] * 6 for _ in texts])

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    monkeypatch.setattr(pg_index_module, "CANARY_REQUEST_SECONDS", 0.0)
    config = _compatible_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    stored = (
        "SELECT space, side, canary FROM cairn_index.embedding_reference "
        "ORDER BY side DESC, canary"
    )
    one_round = 2 * len(EMBEDDING_CANARIES)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, "rest", MEANING_ONLY)
        await _soon(lambda: _indexed(admin) == {fact})
    assert len(canaries) == 2 * one_round
    rows = admin.execute(stored).fetchall()
    assert [row[1:] for row in rows] == [
        (side, position)
        for side in ("query", "document")
        for position in range(len(EMBEDDING_CANARIES))
    ]
    assert {row[0] for row in rows} == {resolve_embedding_recipe(config).space}
    # Unchanged: one round, matched against the stored references.
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        by_meaning = await _call(client, token, "rest", "recall", _recall("hue"))
        assert [hit["fact_id"] for hit in by_meaning["hits"]] == [fact]
        assert by_meaning["semantic_degraded"] is False
        assert "cairn_embedding_drift_held 0.0" in (await client.get("/metrics")).text
    assert len(canaries) == 3 * one_round
    assert admin.execute(stored).fetchall() == rows
    assert len(logged.named("embedding_references_taken")) == 1
    # Changed while stopped: the start's round and its confirmation.
    changed, refuse = True, found == "on_retry"
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        await _soon(lambda: logged.named("embedding_drift_detected"))
        (detected,) = logged.named("embedding_drift_detected")
        lost = await _call(client, token, "rest", "recall", _recall("hue"))
        assert lost["hits"] == [] and lost["semantic_degraded"] is True
        lexical = await _call(client, token, "rest", "recall", _recall(MEANING_ONLY))
        assert [hit["fact_id"] for hit in lexical["hits"]] == [fact]
        assert lexical["semantic_degraded"] is True
        (second,) = await _remember(client, token, "rest", "a later fact")
        await _gauge(client, 1)  # held, and sampled
        assert [(row[0], row[2]) for row in _rows(admin)] == [(second, 0)]
        assert _indexed(admin) == {fact}
        # Newly confirmed by the start (or its retry): counted, and held.
        metrics = (await client.get("/metrics")).text
        assert 'cairn_embedding_drift_checks_total{outcome="drift"} 1.0' in metrics
        assert "cairn_embedding_drift_min_similarity 0.0" in metrics
        assert "cairn_embedding_drift_held 1.0" in metrics
    assert len(canaries) == 5 * one_round + (found == "on_retry")
    retrying = [
        line["adapter_code"] for line in logged.named("semantic_index_retrying")
    ]
    assert retrying == (["embedding_unavailable"] if found == "on_retry" else [])
    assert detected["adapter_code"] == "embedding_drift"
    assert detected["similarity"] == 0.0
    assert admin.execute(
        "SELECT state, similarity, canary FROM cairn_index.embedding_drift"
    ).fetchall() == [("confirmed", 0.0, detected["canary"])]
    assert not logged.named("semantic_index_refused")
    assert not logged.named("embedding_drift_held")
    assert not logged.named("embedding_drift_unsaved")
    assert len(logged.named("embedding_references_taken")) == 1
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_start_retry_does_not_log_the_references_taken_again(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """The first start stores the references, and the store then fails it.
    The retry, on the same index, reads them and takes none."""
    monkeypatch.setattr(
        embedding_module,
        "_http_transport",
        lambda **_: httpx2.MockTransport(
            lambda request: _compatible_reply(
                [[1.0] + [0.0] * 7 for _ in json.loads(request.content)["input"]]
            )
        ),
    )
    monkeypatch.setattr(pg_index_module, "CANARY_REQUEST_SECONDS", 0.0)
    monkeypatch.setattr(delivery, "INDEX_START_RETRY_SECONDS", 0.05)
    agreements: list[float | None] = []
    probe = PostgresIndex._probe_embedding

    def failing_once(index: PostgresIndex) -> None:
        probe(index)
        agreements.append(index.reference_agreement)
        if len(agreements) == 1:
            raise pg_index_module.PostgresIndexError("index_store_failed")

    monkeypatch.setattr(PostgresIndex, "_probe_embedding", failing_once)
    config = _compatible_config(tmp_path, database.app)
    _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application):
        await _soon(lambda: logged.named("semantic_index_recovered"))
    assert agreements == [1.0, 1.0]
    assert admin.execute(
        "SELECT count(*) FROM cairn_index.embedding_reference"
    ).fetchall() == [(8,)]
    (taken,) = logged.named("embedding_references_taken")
    assert taken["similarity"] == 1.0
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_compatible_drift_confirmed_by_a_retry_during_shutdown_is_reported(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """A start retry's confirming round answers while the index is closing:
    the start returns ``index_shutdown``, and the new drift is counted and
    logged once all the same."""
    changed = False

    def reply(request: httpx2.Request) -> httpx2.Response:
        texts = json.loads(request.content)["input"]
        vector = [0.0, 1.0] if changed else [1.0, 0.0]
        return _compatible_reply([vector + [0.0] * 6 for _ in texts])

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    monkeypatch.setattr(pg_index_module, "CANARY_REQUEST_SECONDS", 0.0)
    config = _compatible_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, "rest", MEANING_ONLY)
        await _soon(lambda: _indexed(admin) == {fact})
    calls = 0
    canaries = PostgresIndex._canaries

    def finish_on_shutdown(index: PostgresIndex) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return pg_index_module.DriftCheck(
                "unavailable", code="embedding_unavailable"
            )
        result = canaries(index)
        if calls == 3:
            index.request_close()
        return result

    changed = True
    monkeypatch.setattr(PostgresIndex, "_canaries", finish_on_shutdown)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        await _soon(lambda: logged.named("embedding_drift_detected"))
        metrics = (await client.get("/metrics")).text
    assert calls == 3
    assert 'cairn_embedding_drift_checks_total{outcome="drift"} 1.0' in metrics
    (detected,) = logged.named("embedding_drift_detected")
    assert detected["similarity"] == 0.0
    assert admin.execute(
        "SELECT state FROM cairn_index.embedding_drift"
    ).fetchall() == [("confirmed",)]
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_compatible_pending_write_refused_at_start_is_logged_and_never_confirmed(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """At a start the provider has changed and the store refuses the
    pending row: no confirming request is sent, the refused write is logged
    at error level, the start is retried as ``index_store_failed`` with
    search held for drift, and nothing is recorded."""
    changed = False
    canaries: list[str] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        texts = json.loads(request.content)["input"]
        canaries.extend(t for t in texts if t.endswith(EMBEDDING_CANARIES))
        vector = [0.0, 1.0] if changed else [1.0, 0.0]
        return _compatible_reply([vector + [0.0] * 6 for _ in texts])

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    monkeypatch.setattr(pg_index_module, "CANARY_REQUEST_SECONDS", 0.0)
    monkeypatch.setattr(delivery, "INDEX_START_RETRY_SECONDS", 60.0)
    config = _compatible_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, "rest", MEANING_ONLY)
        await _soon(lambda: _indexed(admin) == {fact})
    write = PostgresIndex._write_drift
    attempted: list[str] = []

    def refuse_pending(index: PostgresIndex, row: Any) -> None:
        if row is not None and row[0] == "pending":
            attempted.append(row[0])
            raise pg_index_module.PostgresIndexError("index_store_failed")
        write(index, row)

    changed, canaries[:] = True, []
    monkeypatch.setattr(PostgresIndex, "_write_drift", refuse_pending)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        assert attempted == ["pending"]
        assert len(canaries) == 2 * len(EMBEDDING_CANARIES)  # one round only
        (unsaved,) = logged.named("embedding_drift_unsaved")
        assert unsaved["adapter_code"] == "index_store_failed"
        assert [
            line["adapter_code"] for line in logged.named("semantic_index_retrying")
        ] == ["index_store_failed"]
        assert "cairn_embedding_drift_held 1.0" in (await client.get("/metrics")).text
        lost = await _call(client, token, "rest", "recall", _recall("hue"))
        assert lost["semantic_degraded"] is True
    assert not logged.named("embedding_drift_detected")
    assert admin.execute("SELECT * FROM cairn_index.embedding_drift").fetchall() == []
    await anyio.to_thread.run_sync(lease_free, database)


def _counted_drift(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each outcome the drift counter is incremented for, in order."""
    counted: list[str] = []
    observe = Metrics.observe_drift_check

    def record(metrics: Metrics, outcome: Any, similarity: Any = None) -> None:
        counted.append(outcome.value)
        observe(metrics, outcome, similarity)

    monkeypatch.setattr(Metrics, "observe_drift_check", record)
    return counted


async def _changed_provider_store(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[CairnConfig, list[bool]]:
    """A compatible store with references taken and one fact indexed; the
    returned switch turns every vector by a right angle."""
    changed = [False]

    def reply(request: httpx2.Request) -> httpx2.Response:
        texts = json.loads(request.content)["input"]
        vector = [0.0, 1.0] if changed[0] else [1.0, 0.0]
        return _compatible_reply([vector + [0.0] * 6 for _ in texts])

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    monkeypatch.setattr(pg_index_module, "CANARY_REQUEST_SECONDS", 0.0)
    config = _compatible_config(tmp_path, database.app)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        (fact,) = await _remember(client, token, "rest", MEANING_ONLY)
        await _soon(lambda: _indexed(admin) == {fact})
    return config, changed


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_confirmation_committed_before_the_lifespan_is_cancelled_is_reported_once(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """The lifespan task is cancelled while the start's worker, having
    confirmed and recorded drift, has not yet returned. Teardown waits for
    the worker, then reports the confirmation: counted once, logged once."""
    import asyncio

    config, changed = await _changed_provider_store(
        tmp_path, database, admin, monkeypatch
    )
    changed[0] = True
    confirmed = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    start = PostgresIndex.start

    def start_then_wait(index: PostgresIndex) -> str | None:
        result = start(index)
        assert result == pg_index_module.EMBEDDING_DRIFT
        loop.call_soon_threadsafe(confirmed.set)
        assert release.wait(10)
        return result

    monkeypatch.setattr(PostgresIndex, "start", start_then_wait)
    counted = _counted_drift(monkeypatch)
    application = await _serving(config, database)

    async def lifespan() -> None:
        async with application.router.lifespan_context(application):
            pytest.fail("the cancelled lifespan must not start")

    task = asyncio.create_task(lifespan())
    try:
        await asyncio.wait_for(confirmed.wait(), timeout=10)
        task.cancel()
        loop.call_later(0.3, release.set)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
    finally:
        release.set()
    assert admin.execute(
        "SELECT state FROM cairn_index.embedding_drift"
    ).fetchall() == [("confirmed",)]
    assert len(logged.named("embedding_drift_detected")) == 1
    assert counted.count("drift") == 1
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_start_finding_a_pending_and_a_confirmed_row_logs_the_held_one(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    config, _ = await _changed_provider_store(tmp_path, database, admin, monkeypatch)
    ((space,),) = admin.execute(
        "SELECT DISTINCT space FROM cairn_index.embedding_reference"
    ).fetchall()
    for state in ("pending", "confirmed"):
        admin.execute(
            "INSERT INTO cairn_index.embedding_drift VALUES (%s, %s, %s, 0.5, 1)",
            (space, state, "2026-12-07T00:00:00.000000Z"),
        )

    def no_provider(index: PostgresIndex) -> object:
        pytest.fail("a stored hold must not prompt a provider round")

    monkeypatch.setattr(PostgresIndex, "_canaries", no_provider)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        assert "cairn_embedding_drift_held 1.0" in (await client.get("/metrics")).text
    assert not logged.named("embedding_drift_detected")
    assert [event["drift_state"] for event in logged.named("embedding_drift_held")] == [
        "confirmed"
    ]
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_retry_confirmation_in_flight_at_shutdown_is_reported_once(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """The first start is refused as unavailable; its retry, run by the
    delivery watcher, confirms and records drift and is still on its worker
    when the server shuts down. The shutdown cancels the watcher, waits for
    the worker, and reports the confirmation: counted once, logged once."""
    config, changed = await _changed_provider_store(
        tmp_path, database, admin, monkeypatch
    )
    changed[0] = True
    monkeypatch.setattr(delivery, "INDEX_START_RETRY_SECONDS", 0.05)
    attempts = 0
    confirmed = threading.Event()
    release = threading.Event()
    start = PostgresIndex.start

    def unavailable_then_wait(index: PostgresIndex) -> str | None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            index.refusal = "embedding_unavailable"
            return "embedding_unavailable"
        result = start(index)
        confirmed.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(PostgresIndex, "start", unavailable_then_wait)
    counted = _counted_drift(monkeypatch)
    application = await _serving(config, database)
    try:
        async with LifespanManager(application, shutdown_timeout=20):
            await _soon(confirmed.is_set)
            threading.Timer(0.3, release.set).start()
    finally:
        release.set()
    assert attempts == 2
    assert admin.execute(
        "SELECT state FROM cairn_index.embedding_drift"
    ).fetchall() == [("confirmed",)]
    assert len(logged.named("embedding_drift_detected")) == 1
    assert counted.count("drift") == 1
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_each_failed_watcher_write_is_logged_once_and_no_round_follows_it(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """A check's mismatch is stored and cleared by its confirmation, but
    the delete fails: one line. The next check retries the delete first;
    failing again, it is one more line and asks the provider nothing. The
    one after deletes it and judges a round."""
    from cairn.projection.embedding import CanaryVectors

    config, _ = await _changed_provider_store(tmp_path, database, admin, monkeypatch)

    def round_at(vector: list[float]) -> CanaryVectors:
        return CanaryVectors((vector,) * 4, (vector,) * 4)

    stable = round_at([1.0] + [0.0] * 7)
    far = round_at([0.0, 1.0] + [0.0] * 6)
    rounds = [stable, far, stable, stable]
    monkeypatch.setattr(PostgresIndex, "_canaries", lambda _: rounds.pop(0))
    permits: anyio.abc.ObjectSendStream[None]
    permits, waiting = anyio.create_memory_object_stream[None](10)

    async def sleeper(delay: float) -> None:
        await waiting.receive()

    monkeypatch.setattr(delivery, "_watch_sleep", sleeper)
    write = PostgresIndex._write_drift
    attempts: list[str] = []

    def fail_two(index: PostgresIndex, row: Any) -> None:
        attempts.append("delete" if row is None else row[0])
        if len(attempts) in (2, 3):
            raise pg_index_module.PostgresIndexError("index_store_failed")
        write(index, row)

    monkeypatch.setattr(PostgresIndex, "_write_drift", fail_two)
    application = await _serving(config, database)
    with permits, waiting:
        await _three_checks(application, permits, admin, logged, attempts, rounds)
    assert attempts == ["pending", "delete", "delete", "delete"]
    assert len(logged.named("embedding_drift_unsaved")) == 2
    await anyio.to_thread.run_sync(lease_free, database)


async def _three_checks(
    application: Any,
    permits: Any,
    admin: psycopg.Connection[Any],
    logged: Recorded,
    attempts: list[str],
    rounds: list[Any],
) -> None:
    drift_rows = "SELECT state FROM cairn_index.embedding_drift"
    async with LifespanManager(application):
        permits.send_nowait(None)
        await _soon(lambda: len(logged.named("embedding_drift_unsaved")) == 1)
        assert attempts == ["pending", "delete"] and len(rounds) == 1
        assert admin.execute(drift_rows).fetchall() == [("pending",)]
        permits.send_nowait(None)
        await _soon(lambda: len(logged.named("embedding_drift_unsaved")) == 2)
        assert attempts == ["pending", "delete", "delete"] and len(rounds) == 1
        permits.send_nowait(None)
        await _soon(lambda: not rounds)
        await _soon(lambda: admin.execute(drift_rows).fetchall() == [])


# --- Workers settle before teardown ---------------------------------------------


class _Paused:
    """A lifespan worker held on its thread by the test, once its own work
    is done, until ``release``; and the owner's release, recorded. Each
    entry of ``events`` is ``finished`` (the worker let go) or ``released``
    (the owner released)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.release = threading.Event()
        self.events: list[str] = []
        # The test's own tasks, which a runner closing the application's
        # loop would not be closing here.
        self.ambient = asyncio.all_tasks()
        release_owner = ownership.Owner.release

        def released(owner: ownership.Owner) -> None:
            self.events.append("released")
            release_owner(owner)

        monkeypatch.setattr(ownership.Owner, "release", released)

    def hold(self) -> None:
        """On the worker's thread: say so, wait, and mark the end."""
        self.loop.call_soon_threadsafe(self.entered.set)
        assert self.release.wait(10)
        self.events.append("finished")

    def wrap(self, call: Any) -> Any:
        def paused(*args: Any, **options: Any) -> Any:
            result = call(*args, **options)
            self.hold()
            return result

        return paused

    async def cancelled(
        self, task: asyncio.Task[Any], *, everything: bool = False
    ) -> tuple[bool, list[str]]:
        """Cancel ``task`` natively while the worker is held, or, with
        ``everything``, every task the test did not have at once, as a closing
        ``asyncio.Runner`` does; what had happened 0.3 s later (whether the
        task had ended, the events); then let the worker go and wait for the
        task."""
        try:
            with anyio.fail_after(10):
                await self.entered.wait()
            if everything:
                for other in asyncio.all_tasks() - self.ambient:
                    other.cancel("stop")
            else:
                task.cancel("stop")
            await asyncio.sleep(0.3)
            early = (task.done(), list(self.events))
        finally:
            self.release.set()
        await _ended(task, within=20)
        return early


def _lifespan_task(application: Any) -> asyncio.Task[None]:
    async def lifespan() -> None:
        async with application.router.lifespan_context(application):
            pytest.fail("the cancelled lifespan must not start")

    return asyncio.create_task(lifespan())


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("worker", ["acquire", "verify", "sample", "probe"])
async def test_a_cancelled_start_releases_the_owner_only_after_its_worker(
    tmp_path: Path,
    database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
    worker: str,
) -> None:
    """The lifespan task is cancelled natively while a start-up worker
    (ownership, verification, the outbox sample, the probe) is on its
    thread: the owner is released only once that thread has finished, and
    the task ends cancelled, with no start failure logged."""
    config = _config(tmp_path, database.app)
    _bootstrap(config, database)
    paused = _Paused(monkeypatch)
    if worker == "acquire":
        monkeypatch.setattr(
            ownership.Owner, "acquire", paused.wrap(ownership.Owner.acquire)
        )
    elif worker == "verify":
        monkeypatch.setattr(composition, "verify_store", paused.wrap(verify_store))
    elif worker == "sample":
        monkeypatch.setattr(
            composition,
            "_sample_outbox_state",
            paused.wrap(composition._sample_outbox_state),
        )
    else:
        monkeypatch.setattr(
            ownership.Owned, "check", paused.wrap(ownership.Owned.check)
        )
    application = await _serving(config, database)
    task = _lifespan_task(application)
    early = await paused.cancelled(task)
    assert early == (False, [])
    assert task.cancelled()
    assert paused.events == ["finished", "released"]
    assert not logged.named("runtime_start_failed")
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_start_cancelled_before_its_confirmation_settles_is_waited_for(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """Review r4's fault. The lifespan task is cancelled natively once the
    start's confirming round has answered and before the worker has judged
    it and queued its report. Teardown waits for the worker: the confirmed
    row is stored, counted once and logged once, and no drift-state store
    call follows the owner's release."""
    config, changed = await _changed_provider_store(
        tmp_path, database, admin, monkeypatch
    )
    changed[0] = True
    paused = _Paused(monkeypatch)
    similarity = pg_index_module._lowest_similarity
    comparisons = 0

    def pause_on_the_confirmation(*args: Any) -> Any:
        nonlocal comparisons
        result = similarity(*args)
        comparisons += 1
        if comparisons == 2:  # the confirming round's, answered
            paused.hold()
        return result

    def tracked(name: str) -> Any:
        method = getattr(PostgresIndex, name)

        def call(index: PostgresIndex, *args: Any) -> Any:
            paused.events.append(name)
            return method(index, *args)

        return call

    monkeypatch.setattr(
        pg_index_module, "_lowest_similarity", pause_on_the_confirmation
    )
    for name in ("_compound", "_read_drift_rows", "_read_drift_store"):
        monkeypatch.setattr(PostgresIndex, name, tracked(name))
    counted = _counted_drift(monkeypatch)
    application = await _serving(config, database)
    task = _lifespan_task(application)
    done, events = await paused.cancelled(task)
    assert not done and "released" not in events
    assert task.cancelled()
    # After the hold: the confirmed row written, then the release, last.
    assert paused.events[paused.events.index("finished") :] == [
        "finished",
        "_read_drift_rows",
        "_compound",
        "released",
    ]
    assert admin.execute(
        "SELECT state FROM cairn_index.embedding_drift"
    ).fetchall() == [("confirmed",)]
    assert counted == ["drift"]
    assert len(logged.named("embedding_drift_detected")) == 1
    assert not logged.named("embedding_drift_unsaved")
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("cancelled_in", ["verification", "start"])
async def test_an_anyio_cancellation_of_the_start_sends_no_further_canary(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
    cancelled_in: str,
) -> None:
    """Review r5's fault: an AnyIO scope around the lifespan is cancelled
    while verification runs, or while the start's first canary request is
    in flight. The close is requested at once: no further canary request
    is sent (r5 sent eight), and the scope absorbs its own cancellation."""
    config, _ = await _changed_provider_store(tmp_path, database, admin, monkeypatch)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    canaries: list[str] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        texts = json.loads(request.content)["input"]
        if any(text.endswith(EMBEDDING_CANARIES) for text in texts):
            canaries.extend(texts)
            if cancelled_in == "start" and len(canaries) == 1:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10)
        return _compatible_reply([[1.0] + [0.0] * 7 for _ in texts])

    verify = verify_store

    def verifying(*args: Any, **options: Any) -> Any:
        result = verify(*args, **options)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        return result

    if cancelled_in == "verification":
        monkeypatch.setattr(composition, "verify_store", verifying)
    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    application = await _serving(config, database)
    scope = anyio.CancelScope()

    async def lifespan() -> bool:
        with scope:
            async with application.router.lifespan_context(application):
                pytest.fail("the cancelled lifespan must not start")
        return scope.cancelled_caught

    task = asyncio.create_task(lifespan())
    try:
        with anyio.fail_after(10):
            await entered.wait()
        scope.cancel()
        await asyncio.sleep(0.3)
    finally:
        release.set()
    assert await _ended(task, within=20) is None
    assert task.result() is True
    assert len(canaries) == (1 if cancelled_in == "start" else 0)
    assert not logged.named("runtime_start_failed")
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_start_worker_failing_under_cancellation_leaves_the_cancellation(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """The start's worker raises once the lifespan task has been cancelled
    natively: teardown waits for it, the task ends with that cancellation,
    not the worker's error, and no start failure is logged."""
    config, _ = await _changed_provider_store(tmp_path, database, admin, monkeypatch)
    paused = _Paused(monkeypatch)

    def start_then_fail(index: PostgresIndex) -> str | None:
        paused.hold()
        raise RuntimeError("start failed")

    monkeypatch.setattr(PostgresIndex, "start", start_then_fail)
    application = await _serving(config, database)
    left: list[BaseException] = []

    async def lifespan() -> None:
        try:
            async with application.router.lifespan_context(application):
                pytest.fail("the cancelled lifespan must not start")
        except BaseException as error:
            left.append(error)
            raise

    task = asyncio.create_task(lifespan())
    early = await paused.cancelled(task)
    assert early == (False, [])
    assert task.cancelled()
    (error,) = left
    assert isinstance(error, asyncio.CancelledError) and error.args == ("stop",)
    assert paused.events == ["finished", "released"]
    assert not logged.named("runtime_start_failed")
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_watcher_result_settled_at_shutdown_is_reported_once(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """Review r5's nit. A watcher check settles a mismatch as unconfirmed
    (its pending row deleted) and is still on its worker when the server
    shuts down normally: the warning is logged and the check counted, once
    each."""
    from cairn.projection.embedding import CanaryVectors

    config, _ = await _changed_provider_store(tmp_path, database, admin, monkeypatch)

    def round_at(vector: list[float]) -> CanaryVectors:
        return CanaryVectors((vector,) * 4, (vector,) * 4)

    stable = round_at([1.0] + [0.0] * 7)
    far = round_at([0.0, 1.0] + [0.0] * 6)
    rounds = [stable, far, stable]  # the start's, the check's, its confirmation
    monkeypatch.setattr(PostgresIndex, "_canaries", lambda _: rounds.pop(0))
    permits: anyio.abc.ObjectSendStream[None]
    permits, waiting = anyio.create_memory_object_stream[None](10)

    async def sleeper(delay: float) -> None:
        await waiting.receive()

    monkeypatch.setattr(delivery, "_watch_sleep", sleeper)
    check = PostgresIndex.check_drift
    checked = threading.Event()
    release = threading.Event()

    def check_then_wait(index: PostgresIndex) -> Any:
        result = check(index)
        checked.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(PostgresIndex, "check_drift", check_then_wait)
    counted = _counted_drift(monkeypatch)
    application = await _serving(config, database)
    try:
        with permits, waiting:
            async with LifespanManager(application, shutdown_timeout=20):
                permits.send_nowait(None)
                await _soon(checked.is_set)
                threading.Timer(0.3, release.set).start()
    finally:
        release.set()
    assert not rounds
    (unconfirmed,) = logged.named("embedding_drift_unconfirmed")
    assert unconfirmed["similarity"] == 0.0
    assert counted == ["unconfirmed"]
    assert admin.execute("SELECT * FROM cairn_index.embedding_drift").fetchall() == []
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_runner_wide_cancellation_of_the_start_waits_for_its_worker(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """Review 603 r1, finding 2, at start-up: every task is cancelled at
    once, as a closing runner does, while the start's worker holds its
    confirming round's answer. Nothing a task carries can let teardown
    past the worker: the owner is released after it, the confirmed row is
    stored, counted once and logged once."""
    config, changed = await _changed_provider_store(
        tmp_path, database, admin, monkeypatch
    )
    changed[0] = True
    paused = _Paused(monkeypatch)
    similarity = pg_index_module._lowest_similarity
    comparisons = 0

    def pause_on_the_confirmation(*args: Any) -> Any:
        nonlocal comparisons
        result = similarity(*args)
        comparisons += 1
        if comparisons == 2:
            paused.hold()
        return result

    monkeypatch.setattr(
        pg_index_module, "_lowest_similarity", pause_on_the_confirmation
    )
    counted = _counted_drift(monkeypatch)
    application = await _serving(config, database)
    task = _lifespan_task(application)
    early = await paused.cancelled(task, everything=True)
    assert early == (False, [])
    assert task.cancelled()
    assert paused.events == ["finished", "released"]
    assert admin.execute(
        "SELECT state FROM cairn_index.embedding_drift"
    ).fetchall() == [("confirmed",)]
    assert counted == ["drift"]
    assert len(logged.named("embedding_drift_detected")) == 1
    assert not logged.named("embedding_drift_unsaved")
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_runner_wide_cancellation_while_serving_waits_for_the_watcher(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """Review 603 r1, finding 2, while serving: a watcher check has settled
    a mismatch as unconfirmed and is still on its worker when every task
    is cancelled at once. The owner is released after the worker, and the
    warning is logged and the check counted, once each."""
    from cairn.projection.embedding import CanaryVectors

    config, _ = await _changed_provider_store(tmp_path, database, admin, monkeypatch)

    def round_at(vector: list[float]) -> CanaryVectors:
        return CanaryVectors((vector,) * 4, (vector,) * 4)

    stable = round_at([1.0] + [0.0] * 7)
    far = round_at([0.0, 1.0] + [0.0] * 6)
    rounds = [stable, far, stable]
    monkeypatch.setattr(PostgresIndex, "_canaries", lambda _: rounds.pop(0))
    permits: anyio.abc.ObjectSendStream[None]
    permits, waiting = anyio.create_memory_object_stream[None](10)

    async def sleeper(delay: float) -> None:
        await waiting.receive()

    monkeypatch.setattr(delivery, "_watch_sleep", sleeper)
    paused = _Paused(monkeypatch)
    monkeypatch.setattr(
        PostgresIndex, "check_drift", paused.wrap(PostgresIndex.check_drift)
    )
    counted = _counted_drift(monkeypatch)
    application = await _serving(config, database)
    serving = asyncio.Event()

    async def lifespan() -> None:
        async with application.router.lifespan_context(application):
            serving.set()
            await asyncio.Event().wait()

    with permits, waiting:
        task = asyncio.create_task(lifespan())
        with anyio.fail_after(10):
            await serving.wait()
        permits.send_nowait(None)
        early = await paused.cancelled(task, everything=True)
    assert early == (False, [])
    assert task.cancelled()
    assert paused.events == ["finished", "released"]
    assert not rounds
    (unconfirmed,) = logged.named("embedding_drift_unconfirmed")
    assert unconfirmed["similarity"] == 0.0
    assert counted == ["unconfirmed"]
    assert admin.execute("SELECT * FROM cairn_index.embedding_drift").fetchall() == []
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("returned", ["ready", "index_shutdown"])
async def test_a_cancelled_start_that_stored_references_logs_their_agreement_once(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
    returned: str,
) -> None:
    """Review 603 r1, finding 4. The first start takes and stores the
    references and is cancelled natively before it has returned (``ready``)
    or before its last step, so that it returns ``index_shutdown``. The
    agreement is logged once, by that start; the next start, which reads
    the stored references, does not log it again."""
    config = _compatible_config(tmp_path, database.app)
    _bootstrap(config, database)
    requests: list[str] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        requests.append(request.url.path)
        texts = json.loads(request.content)["input"]
        return _compatible_reply([[1.0] + [0.0] * 7 for _ in texts])

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    monkeypatch.setattr(pg_index_module, "CANARY_REQUEST_SECONDS", 0.0)
    paused = _Paused(monkeypatch)
    starts: list[str | None] = []
    start = PostgresIndex.start

    def recorded_start(index: PostgresIndex) -> str | None:
        result = start(index)
        starts.append(result)
        return result

    if returned == "ready":
        monkeypatch.setattr(PostgresIndex, "start", paused.wrap(recorded_start))
    else:
        monkeypatch.setattr(PostgresIndex, "start", recorded_start)
        monkeypatch.setattr(
            PostgresIndex,
            "_store_references",
            paused.wrap(PostgresIndex._store_references),
        )
    application = await _serving(config, database)
    task = _lifespan_task(application)
    await paused.cancelled(task)
    assert task.cancelled()
    assert starts == [None if returned == "ready" else "index_shutdown"]
    assert admin.execute(
        "SELECT count(*) FROM cairn_index.embedding_reference"
    ).fetchall() == [(8,)]
    (taken,) = logged.named("embedding_references_taken")
    assert taken["similarity"] == 1.0
    await anyio.to_thread.run_sync(lease_free, database)
    application = await _serving(config, database)
    async with LifespanManager(application):
        pass
    assert len(starts) == 2 and starts[1] is None
    assert len(logged.named("embedding_references_taken")) == 1
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_lost_lease_during_a_watcher_check_requests_close_first(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    """The lease is lost while a watcher check's first canary request is in
    flight: the close is requested before the delivery worker is cancelled
    (before ``lease_lost`` is logged), and once that request has answered
    the check sends no further canary request."""
    config, _ = await _changed_provider_store(tmp_path, database, admin, monkeypatch)
    monkeypatch.setattr(composition, "HEARTBEAT_INTERVAL_S", 0.05)
    one_round = 2 * len(EMBEDDING_CANARIES)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    canaries: list[str] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        texts = json.loads(request.content)["input"]
        if any(text.endswith(EMBEDDING_CANARIES) for text in texts):
            canaries.extend(texts)
            if len(canaries) == one_round + 1:  # the check's first
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(10)
        return _compatible_reply([[1.0] + [0.0] * 7 for _ in texts])

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    permits: anyio.abc.ObjectSendStream[None]
    permits, waiting = anyio.create_memory_object_stream[None](10)

    async def sleeper(delay: float) -> None:
        await waiting.receive()

    monkeypatch.setattr(delivery, "_watch_sleep", sleeper)
    closes: list[bool] = []
    request_close = PostgresIndex.request_close

    def recorded_close(index: PostgresIndex) -> None:
        closes.append(bool(logged.named("lease_lost")))
        request_close(index)

    monkeypatch.setattr(PostgresIndex, "request_close", recorded_close)
    check = PostgresIndex.check_drift
    checked: list[Any] = []

    def recorded_check(index: PostgresIndex) -> Any:
        result = check(index)
        checked.append(result.outcome)
        return result

    monkeypatch.setattr(PostgresIndex, "check_drift", recorded_check)
    await anyio.to_thread.run_sync(lease_free, database)
    asked = anyio.Event()
    application = composition.build_application(config, request_exit=asked.set)
    try:
        with permits, waiting:
            async with LifespanManager(application, shutdown_timeout=20):
                permits.send_nowait(None)
                with anyio.fail_after(10):
                    await entered.wait()
                pid = _lease_backend(admin)
                assert pid is not None
                admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
                with anyio.fail_after(15):
                    await asked.wait()
                release.set()
                await _soon(lambda: bool(checked))
    finally:
        release.set()
    assert checked == ["skipped"]
    assert len(canaries) == one_round + 1
    assert closes[:1] == [False]
    assert len(logged.named("lease_lost")) == 1
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_shutdown_during_semantic_startup_retry_wait_releases_resources(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    attempts = 0
    closed: list[httpx2.MockTransport] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        return httpx2.Response(503, stream=httpx2.ByteStream(b""))

    class Transport(httpx2.MockTransport):
        def close(self) -> None:
            closed.append(self)
            super().close()

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: Transport(reply)
    )
    monkeypatch.setattr(delivery, "INDEX_START_RETRY_SECONDS", 30.0)
    config = _compatible_config(tmp_path, database.app)
    _bootstrap(config, database)
    application = await _serving(config, database)

    def app_connections() -> int:
        row = admin.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND usename = %s",
            (database.dbname, database.app.user),
        ).fetchone()
        assert row is not None
        return int(row[0])

    threads = set(threading.enumerate())
    async with LifespanManager(application, shutdown_timeout=2):
        # Allow the delivery task to reach its cancellable wait.
        await anyio.wait_all_tasks_blocked()
        assert app_connections() > 0
        assert len(logged.named("semantic_index_retrying")) == 1
        assert attempts == 1
    assert attempts == 1
    assert len(set(closed)) == 2
    assert not any(
        thread.name.startswith("cairn-")
        for thread in set(threading.enumerate()) - threads
    )
    await _soon(lambda: app_connections() == 0)
    await anyio.to_thread.run_sync(lease_free, database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_configured_recall_uses_ranks_and_retrieve_uses_the_recipe_floor(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    logged: Recorded,
) -> None:
    directions = {
        "d: indigo dye": [1.0, 0.0, 0.0],
        "d: scarlet pigment": [0.6, 0.8, 0.0],
        "d: ivory paint": [0.0, 0.0, 1.0],
        "q: colour": [1.0, 0.0, 0.0],
        "q: indigo dye": [1.0, 0.0, 0.0],
        "q: scarlet pigment": [0.6, 0.8, 0.0],
        **{
            f"{side}: {text}": [0.0, 1.0, 0.0]
            for side in "qd"
            for text in EMBEDDING_CANARIES
        },
    }

    def reply(request: httpx2.Request) -> httpx2.Response:
        payload = json.loads(request.content)
        assert request.method == "POST" and request.url.path == "/v1/embeddings"
        assert set(payload) == {"model", "input"} and payload["model"] == "site-model"
        return _compatible_reply(
            [directions[text] + [0.0] * 5 for text in payload["input"]]
        )

    monkeypatch.setattr(
        embedding_module, "_http_transport", lambda **_: httpx2.MockTransport(reply)
    )
    config = _compatible_config(tmp_path, database.app, floor=0.85)
    token = _bootstrap(config, database)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        fact_ids = []
        for body in ("indigo dye", "scarlet pigment", "ivory paint"):
            (identity,) = await _remember(client, token, "rest", body)
            fact_ids.append(identity)
        await _soon(lambda: _indexed(admin) == set(fact_ids))
        query = {**_recall("colour"), "relevant_only": True}
        suggestion = {
            "scope": MEMORY_SCOPE,
            "expected_instance_id": str(INSTANCE),
            "observation": "colour",
        }
        for operation in ("recall", "recall-page"):
            answer = await _call(client, token, "rest", operation, query)
            graded = _graded(answer)
            assert [hit["fact_id"] for hit in answer["hits"]] == fact_ids
            # Three pooled grades: the best scores 1, the lowest (the floor)
            # 0, the middle one between them.
            first, middle, last = (graded[f] for f in fact_ids)
            assert (first, last) == (_BEST, 0.0) and 0 < middle < 1
        answer = await _call(client, token, "rest", "suggest", suggestion)
        assert answer["semantic_degraded"] is False
        assert answer["policy"] == _GRADED_POLICY
        assert {
            hit["fact_id"]: hit["relevance_score"]
            for item in answer["items"]
            for hit in item["facts"]
        } == graded
        retrieved = await _call(
            client, token, "rest", "retrieve", {**_RETRIEVE, "query": "colour"}
        )
        # Grades are 1, 0.80 and 0.50. Only the first clears the configured floor.
        assert [hit["fact_id"] for hit in retrieved["hits"]] == fact_ids[:1]
        assert not logged.named("recall_semantic_degraded")

        admitted_evidence = PostgresIndex.admitted_evidence
        rejected_evidence = 0

        def corrupted_evidence(
            self: PostgresIndex,
            scored: object,
            admitted: frozenset[UUID],
            recorded: Any = None,
        ) -> semantic_evidence.SemanticEvidence:
            nonlocal rejected_evidence
            rejected_evidence += 1
            if rejected_evidence % 2 == 0:
                return object.__new__(semantic_evidence.SemanticEvidence)
            advice = admitted_evidence(self, scored, admitted, recorded)
            return replace(advice, representation_sha256="0" * 64)

        monkeypatch.setattr(PostgresIndex, "admitted_evidence", corrupted_evidence)
        for n, (operation, payload) in enumerate(
            (("recall", query), ("recall-page", query), ("suggest", suggestion)), 1
        ):
            answer = await _call(client, token, "rest", operation, payload)
            assert answer["semantic_degraded"] is True
            if operation == "suggest":
                assert answer["policy"].endswith(recall_pipeline.SEMANTIC_UNAVAILABLE)
            else:
                assert answer["policy"] == "fused/v1: body words"
            assert answer["items" if operation == "suggest" else "hits"] == []
            events = logged.named("recall_semantic_degraded")
            assert len(events) == n
            assert events[-1]["adapter_code"] == "semantic_evidence_invalid"
            assert UUID(events[-1]["correlation_id"])
            assert "colour" not in json.dumps(events[-1])
        roots = {"scope": MEMORY_SCOPE, "expected_instance_id": str(INSTANCE)}
        multiple = await _call(
            client, token, "rest", "suggest", {**roots, "fact_ids": fact_ids[:2]}
        )
        assert multiple["semantic_degraded"] is True
        assert rejected_evidence == 5
        assert len(logged.named("recall_semantic_degraded")) == 4
    lease_free(database)


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("width", [8, 3072])
async def test_configured_width_serves_and_rebuilds_on_postgres(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    width: int,
) -> None:
    """Exercise the serving and offline compositions against one store."""
    requests: list[list[str]] = []
    ranked: dict[str, list[str]] = {}
    directions = {
        "d: configured embedding width": [1.0, 0.0, 0.0, 0.0, 0.0],
        "d: second configured document": [0.6, 0.8, 0.0, 0.0, 0.0],
        "q: color": [0.8, 0.0, 0.6, 0.0, 0.0],
        "q: hue": [0.6, 0.64, 0.48, 0.0, 0.0],
        **{f"q: {text}": [0.0, 0.0, 0.0, 1.0, 0.0] for text in EMBEDDING_CANARIES},
        **{f"d: {text}": [0.0, 0.0, 0.0, 0.0, 1.0] for text in EMBEDDING_CANARIES},
    }

    def reply(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        assert set(body) == {"model", "input"}
        assert body["model"] == "site-model"
        texts = body["input"]
        requests.append(texts)
        return _compatible_reply(
            [
                directions[text] + [0.0] * (width - len(directions[text]))
                for text in texts
            ]
        )

    search = PostgresIndex.search

    def record_search(
        self: PostgresIndex,
        query: str,
        limit: int,
        partition_keys: tuple[str, ...],
        **readable: Any,
    ) -> tuple[UUID, ...]:
        hits = search(self, query, limit, partition_keys, **readable)
        ranked[query] = [str(hit) for hit in hits]
        return hits

    monkeypatch.setattr(PostgresIndex, "search", record_search)
    monkeypatch.setattr(
        embedding_module,
        "_http_transport",
        lambda **_: httpx2.MockTransport(reply),
    )
    config = _compatible_config(tmp_path, database.app, width)
    token = _bootstrap(config, database)
    path = _config_file(config, tmp_path)
    application = await _serving(config, database)
    async with LifespanManager(application), _client(application) as client:
        # A multi-fact receipt sorts its UUIDs. Keep each ID tied to its body.
        (fact,) = await _remember(client, token, "rest", "configured embedding width")
        (second,) = await _remember(client, token, "rest", "second configured document")
        await _soon(lambda: _indexed(admin) == {fact, second})
        for query, order in (("color", [fact, second]), ("hue", [second, fact])):
            match = await _call(
                client, token, "rest", "retrieve", {**_RETRIEVE, "query": query}
            )
            assert {hit["fact_id"] for hit in match["hits"]} == set(order)
            assert ranked[query] == order
    # The start's two canary rounds, one text per request, each side; the
    # second starts one request later in the same cycle.
    canary_round = [[f"q: {text}"] for text in EMBEDDING_CANARIES]
    canary_round += [[f"d: {text}"] for text in EMBEDDING_CANARIES]
    assert requests[:16] == canary_round + canary_round[1:] + canary_round[:1]
    assert any(batch == ["d: configured embedding width"] for batch in requests[16:])
    assert any(batch[0].startswith("q: ") for batch in requests[16:])
    widths = (
        "SELECT vector_dims(pooled) FROM cairn_index.fact_state "
        "UNION ALL SELECT vector_dims(embedding) FROM cairn_index.fact_chunk"
    )
    assert admin.execute(widths).fetchall() == [(width,)] * 4

    def verify(outcome: str, *, defective: int = 0) -> None:
        lease_free(database)
        assert cli.main(["verify", "--config", path]) == 0
        assert json.loads(capsys.readouterr().out)["semantic_index"] == {
            "outcome": outcome,
            "indexed": 2 - defective,
            "missing": 0,
            "defective": defective,
        }

    capsys.readouterr()
    verify("index_consistent")
    for table, column in (("fact_state", "pooled"), ("fact_chunk", "embedding")):
        admin.execute(
            f"UPDATE cairn_index.{table} SET {column} = '[1,0,0]'::vector WHERE fact_id = %s",
            (fact,),
        )
        verify("index_behind", defective=1)
        before = len(requests)
        await anyio.to_thread.run_sync(lease_free, database)
        assert cli.main(["repair-index", "--dry-run", "--config", path]) == 4
        assert json.loads(capsys.readouterr().out)["affected"] == 1
        await anyio.to_thread.run_sync(lease_free, database)
        assert cli.main(["repair-index", "--config", path]) == 0
        assert json.loads(capsys.readouterr().out)["queued"] == 1
        assert len(requests) == before
        application = await _serving(config, database)
        async with LifespanManager(application):
            await _soon(lambda: _rows(admin) == [])
        assert admin.execute(widths).fetchall() == [(width,)] * 4
        assert len(requests) > before + 2

    before = len(requests)
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["rebuild-index", "--config", path]) == 0
    assert json.loads(capsys.readouterr().out)["queued"] == 2
    assert not _indexed(admin)
    assert len(requests) == before
    application = await _serving(config, database)
    async with LifespanManager(application):
        await _soon(lambda: _indexed(admin) == {fact, second})
    verify("index_consistent")

    assert config.semantic is not None
    revised = config.model_copy(
        update={
            "semantic": config.semantic.model_copy(
                update={"model_revision": "revision-two"}
            )
        }
    )
    before = len(requests)
    application = await _serving(revised, database)
    async with LifespanManager(application), _client(application) as client:
        lexical = await _call(client, token, "rest", "recall", _recall("embedding"))
        assert [hit["fact_id"] for hit in lexical["hits"]] == [fact]
        assert lexical["semantic_degraded"] is True
    assert len(requests) == before
    capsys.readouterr()
    await anyio.to_thread.run_sync(lease_free, database)
    assert cli.main(["verify", "--config", _config_file(revised, tmp_path)]) == 4
    assert (
        json.loads(capsys.readouterr().err)["code"]
        == "embedding_space_rebuild_required"
    )


# Run in a child process: ``cairn serve`` with the test embedder's batches for
# a fact holding "slow" stalled for HOLD_SECONDS, each call recorded in
# CONTROL/calls. Nothing else of the server is changed.
_SERVE_WITH_A_STALL = """
import os, sys, time
from pathlib import Path
from cairn.projection import pg_index
from cairn.runtime import cli

calls = Path(os.environ["CONTROL"]) / "calls"
embed = pg_index.DeterministicEmbedder.create_batch

async def create_batch(self, texts, /):
    if any("slow" in text for text in texts):
        with calls.open("a") as log:
            log.write(f"{time.monotonic()}\\n")
        time.sleep(float(os.environ["HOLD_SECONDS"]))
    return await embed(self, texts)

pg_index.DeterministicEmbedder.create_batch = create_batch
sys.exit(cli.main(["serve", "--config", sys.argv[1]]))
"""


@pytest.mark.postgres
def test_shutdown_stops_the_embedder_at_the_signal_and_replays_after_restart(
    tmp_path: Path, database: PostgresDatabase, admin: psycopg.Connection[Any]
) -> None:
    """Ruling 7 and design note 2b, decision 1, on a real ``cairn serve``.
    A fact's first batch makes a single simulated stall of 10 s (as long as
    one provider request can take; a batch can make several); a recall is in flight, its body not yet sent, so that
    uvicorn's drain cannot finish; SIGTERM. The stalled batch ends while
    the drain is still held, and the embedder receives no further batch for
    that fact: exit asked for, the index starts no provider call. The recall
    then completes and the process exits cleanly (``runtime_stopped``),
    with one deadline over the read and the exit, timed against the 60 s
    grace.
    The interrupted fact kept its row, and projects after a restart."""
    control = tmp_path / "control"
    control.mkdir()
    calls = control / "calls"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = _semantic_config(tmp_path, database.app).model_copy(
        update={"http": HttpConfig(host="127.0.0.1", port=port)}
    )
    token = _bootstrap(config, database)
    log = (tmp_path / "server.log").open("w")
    server = subprocess.Popen(
        [sys.executable, "-c", _SERVE_WITH_A_STALL, _config_file(config, tmp_path)],
        env={**os.environ, "CONTROL": str(control), "HOLD_SECONDS": "10"},
        stdout=log,
        stderr=log,
    )
    base = f"http://127.0.0.1:{port}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        _wait(lambda: _ready(base))
        remembered = httpx.post(
            f"{base}/memory/v2/remember",
            json={
                "scope": MEMORY_SCOPE,
                "classification": "internal",
                "facts": [{"body": "The slow colour is teal."}],
            },
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        ).json()
        (fact,) = remembered["result"]["fact_ids"]
        _wait(lambda: calls.exists() and calls.read_text().endswith("\n"))
        body = json.dumps(_recall("teal")).encode()
        recall = socket.create_connection(("127.0.0.1", port))
        recall.sendall(
            b"POST /memory/v2/recall HTTP/1.1\r\nHost: cairn\r\n"
            + f"Authorization: Bearer {token}\r\n".encode()
            + b"Content-Type: application/json\r\nAccept: application/json\r\n"
            + b"Expect: 100-continue\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
        )
        # The server has the request: a signal before that would drop it.
        recall.settimeout(30)
        assert recall.recv(65536).startswith(b"HTTP/1.1 100")
        recall.sendall(body[:8])
        signalled = time.monotonic()
        server.send_signal(signal.SIGTERM)
        stalled_until = float(calls.read_text().split()[0]) + 10
        time.sleep(max(0.0, stalled_until - time.monotonic()) + 3)
        held = server.poll()
        stalls = calls.read_text().split()
        recall.sendall(body[8:])
        deadline = signalled + 60  # the grace, over the read and the exit
        recall.settimeout(max(0.1, deadline - time.monotonic()))
        answer = recall.recv(65536)
        recall.close()
        server.wait(max(0.1, deadline - time.monotonic()))
        elapsed = time.monotonic() - signalled
    finally:
        server.kill()
        server.wait()
        log.close()
    print(f"shutdown with a stalled batch and a recall in flight: {elapsed:.2f} s")
    assert held is None, (tmp_path / "server.log").read_text()
    assert len(stalls) == 1
    assert answer.startswith(b"HTTP/1.1 200"), answer
    assert elapsed < 60
    assert '"event": "runtime_stopped"' in (tmp_path / "server.log").read_text()
    assert fact not in _indexed(admin)
    assert [(row[0], row[1]) for row in _rows(admin)] == [(fact, "fact-ingested")]
    lease_free(database)

    async def restart() -> None:
        application = composition.build_application(config)
        async with LifespanManager(application):
            await _soon(lambda: fact in _indexed(admin))

    anyio.run(restart)
    lease_free(database)


# Run in a child process: ``cairn serve`` with a delivery pass held on its
# thread, in the embedder's batch for a fact holding "slow", until CONTROL/go
# exists. The pass then gives a teardown that did not wait for it one second
# to release the store before it ends. CONTROL/events has the order.
_SERVE_WITH_A_HELD_PASS = """
import os, sys, threading, time
from pathlib import Path
from cairn.projection import pg_index
from cairn.runtime import cli, ownership

control = Path(os.environ["CONTROL"])
released = threading.Event()
embed = pg_index.DeterministicEmbedder.create_batch
release = ownership.Owner.release

def note(event):
    with (control / "events").open("a") as log:
        log.write(event + "\\n")

async def create_batch(self, texts, /):
    if any("slow" in text for text in texts):
        note("pass held")
        while not (control / "go").exists():
            time.sleep(0.02)
        released.wait(1)
        note("pass ended")
    return await embed(self, texts)

def recorded_release(self):
    note("store released")
    released.set()
    release(self)

pg_index.DeterministicEmbedder.create_batch = create_batch
ownership.Owner.release = recorded_release
sys.exit(cli.main(["serve", "--config", sys.argv[1]]))
"""


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("first", "status"), [(signal.SIGTERM, -signal.SIGTERM), (signal.SIGINT, 0)]
)
def test_a_forced_exit_still_tears_down_after_the_delivery_pass(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    first: signal.Signals,
    status: int,
) -> None:
    """A SIGINT while uvicorn drains connections forces the exit, on a real
    ``cairn serve``. After either first signal the lifespan still tears
    down, and releases the store only once the delivery pass has left its
    thread. The request in flight holds the drain, so only the SIGINT ends
    it: the 100 shows that the application is waiting for its body, the
    closed listener that uvicorn has begun its shutdown."""
    control = tmp_path / "control"
    control.mkdir()
    events = control / "events"
    events.touch()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = _semantic_config(tmp_path, database.app).model_copy(
        update={"http": HttpConfig(host="127.0.0.1", port=port)}
    )
    token = _bootstrap(config, database)
    base = f"http://127.0.0.1:{port}"

    def refused() -> bool:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=5).close()
        except ConnectionError:
            return True
        return False

    log = (tmp_path / "server.log").open("w")
    server = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _SERVE_WITH_A_HELD_PASS,
            _config_file(config, tmp_path),
        ],
        env={**os.environ, "CONTROL": str(control)},
        stdout=log,
        stderr=log,
    )
    try:
        _wait(lambda: _ready(base))
        httpx.post(
            f"{base}/memory/v2/remember",
            json={
                "scope": MEMORY_SCOPE,
                "classification": "internal",
                "facts": [{"body": "The slow colour is teal."}],
            },
            headers={
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": str(uuid.uuid4()),
            },
        ).raise_for_status()
        _wait(lambda: "pass held" in events.read_text())
        with socket.create_connection(("127.0.0.1", port), timeout=30) as recall:
            recall.sendall(
                b"POST /memory/v2/recall HTTP/1.1\r\nHost: cairn\r\n"
                + f"Authorization: Bearer {token}\r\n".encode()
                + b"Content-Type: application/json\r\n"
                + b"Expect: 100-continue\r\nContent-Length: 100\r\n\r\n"
            )
            assert recall.recv(65536).startswith(b"HTTP/1.1 100")
            server.send_signal(first)
            _wait(refused)
            server.send_signal(signal.SIGINT)
            (control / "go").touch()
            returned = server.wait(60)
    finally:
        server.kill()
        server.wait()
        log.close()
    logged = (tmp_path / "server.log").read_text()
    assert events.read_text().splitlines() == [
        "pass held",
        "pass ended",
        "store released",
    ], logged
    assert '"event": "runtime_stopped"' in logged
    assert returned == status
    assert len(_rows(admin)) == 1  # interrupted, and still owed
    lease_free(database)


def _ready(base: str) -> bool:
    try:
        return httpx.get(f"{base}/health/ready").status_code == 200
    except httpx.HTTPError:
        return False


def _wait(check: Any, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("not reached within the bound")
        time.sleep(0.1)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_the_index_is_told_once_and_before_teardown(
    tmp_path: Path, database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design note 2b, decision 1, in process. ``begin_shutdown`` asks the
    owned index to close once however often it is called, and a call made
    from inside that request, as a signal handler's would be, returns
    without asking again. And when serving ends, the lifespan asks first:
    before either MCP session manager is torn down. ``close()`` makes its
    own request, directly, as it always has."""
    events: list[str] = []
    request_close, close = PostgresIndex.request_close, PostgresIndex.close
    enter = running_session_manager

    def recorded_close(index: PostgresIndex) -> None:
        events.append("close requested")
        application.state.begin_shutdown()  # re-entrant, as a handler's
        request_close(index)

    def recorded_shutdown(index: PostgresIndex) -> None:
        events.append("index closed")  # whose close() requests it again
        close(index)

    @asynccontextmanager
    async def recorded_manager(manager: Any) -> AsyncIterator[None]:
        async with enter(manager):
            yield
        events.append("session manager closed")

    monkeypatch.setattr(PostgresIndex, "request_close", recorded_close)
    monkeypatch.setattr(PostgresIndex, "close", recorded_shutdown)
    monkeypatch.setattr(composition, "running_session_manager", recorded_manager)
    config = _semantic_config(tmp_path, database.app)
    application = await _serving(config, database)
    async with LifespanManager(application):
        pass
    await anyio.to_thread.run_sync(lease_free, database)
    for _ in range(3):
        application.state.begin_shutdown()
    assert events == [
        "close requested",
        "session manager closed",
        "session manager closed",
        "session manager closed",
        "index closed",
        "close requested",
    ]


@pytest.mark.postgres
@pytest.mark.parametrize(
    "arguments", [["rebuild-index"], ["repair-index"], ["repair-index", "--dry-run"]]
)
def test_staging_refuses_while_a_server_holds_the_lease(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    """The index commands take the instance lease: while a server holds it,
    each refuses ``already_locked``, exit 4, and stages nothing."""
    config = _semantic_config(tmp_path, database.app)
    path = _config_file(config, tmp_path)

    async def refused_while_serving() -> int:
        application = await _serving(config, database)
        async with LifespanManager(application):
            before = _rows(admin)
            capsys.readouterr()
            code = await anyio.to_thread.run_sync(
                cli.main, [*arguments, "--config", path]
            )
            assert _rows(admin) == before
        await anyio.to_thread.run_sync(lease_free, database)
        return code

    assert anyio.run(refused_while_serving) == 4
    refusals = [
        line
        for line in map(json.loads, capsys.readouterr().err.splitlines())
        if "status" in line
    ]
    assert refusals == [{"status": "error", "code": "already_locked"}]


@pytest.mark.postgres
def test_the_index_commands_run_on_custody_that_verification_refuses(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """They repair derived state and do not verify the catalogue, so a finding
    there does not stop them."""
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)

    async def index_one() -> None:
        application = await _serving(config, database)
        async with LifespanManager(application), _client(application) as client:
            facts.extend(await _remember(client, token, "rest", "colour sky"))
            await _soon(lambda: _indexed(admin) == set(facts))
        await anyio.to_thread.run_sync(lease_free, database)

    facts: list[str] = []
    anyio.run(index_one)
    admin.execute("SET session_replication_role = replica")
    admin.execute(
        "UPDATE cairn.facts SET trust = 'validated' WHERE fact_id = %s", (facts[0],)
    )
    path = _config_file(config, tmp_path)
    capsys.readouterr()
    assert cli.main(["verify", "--config", path]) == 4
    refused = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert refused["code"] == "custody_binding_mismatch"
    assert cli.main(["rebuild-index", "--config", path]) == 0
    assert json.loads(capsys.readouterr().out)["queued"] == 1
    assert [row[0] for row in _rows(admin)] == facts
    assert cli.main(["repair-index", "--config", path]) == 0


@pytest.mark.postgres
def test_the_lifespan_closes_the_index_it_built_and_only_that(
    tmp_path: Path,
    database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Composition closes the ``PostgresIndex`` it built, once, when the
    lifespan ends and not before; an index it was handed is never closed
    (``close()`` is off the P-38 port, so lifecycle is composition's)."""
    closes: list[object] = []
    original = pg_index_module.PostgresIndex.close

    def counted(self: Any) -> None:
        closes.append(self)
        original(self)

    monkeypatch.setattr(pg_index_module.PostgresIndex, "close", counted)
    built: list[object] = []
    construct = composition.postgres_index

    def recorded(*args: Any, **kwargs: Any) -> Any:
        index = construct(*args, **kwargs)
        built.append(index)
        return index

    monkeypatch.setattr(composition, "postgres_index", recorded)
    config = _semantic_config(tmp_path, database.app)

    async def cycle(handed: Any = None) -> None:
        application = (
            await _serving(config, database)
            if handed is None
            else composition.build_application(config, index_adapter=handed)
        )
        async with LifespanManager(application):
            assert closes == []
        await anyio.to_thread.run_sync(lease_free, database)

    anyio.run(cycle)
    assert len(built) == 1
    assert closes == built

    class Handed(MemoryIndex):
        def close(self) -> None:
            closes.append(self)

    closes.clear()
    anyio.run(cycle, Handed())
    assert len(built) == 1
    assert closes == []


@pytest.mark.postgres
@pytest.mark.parametrize(
    "arguments", [["rebuild-index"], ["repair-index"], ["repair-index", "--dry-run"]]
)
def test_staging_refuses_another_instances_database(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    """A configuration naming another instance than the database holds:
    each staging command refuses ``instance_mismatch``, exit 4, before it
    stages anything, so the outbox and both index tables are unchanged."""
    config = _semantic_config(tmp_path, database.app)
    token = _bootstrap(config, database)

    async def index_one() -> None:
        application = await _serving(config, database)
        async with LifespanManager(application), _client(application) as client:
            facts.extend(await _remember(client, token, "rest", "colour sky"))
            facts.extend(await _remember(client, token, "rest", "harbour sea"))
            await _soon(lambda: set(facts) <= _indexed(admin))
        await anyio.to_thread.run_sync(lease_free, database)

    facts: list[str] = []
    anyio.run(index_one)
    # A defect to repair in one fact, the other left whole.
    admin.execute("DELETE FROM cairn_index.fact_chunk WHERE fact_id = %s", (facts[0],))

    def tables() -> list[object]:
        return [
            _rows(admin),
            *(
                admin.execute(f"SELECT * FROM cairn_index.{table}").fetchall()
                for table in ("fact_state", "fact_chunk")
            ),
        ]

    before = tables()
    gate = _gate(admin)
    other = config.model_copy(update={"instance_id": uuid.uuid4()})
    capsys.readouterr()
    assert cli.main([*arguments, "--config", _config_file(other, tmp_path)]) == 4
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "code": "instance_mismatch",
    }
    assert tables() == before and before[1] != [] and before[2] != []
    # Nor is an ownership generation spent in that database.
    assert _gate(admin) == gate


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_refused_embedder_start_holds_no_key(
    tmp_path: Path, database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In production with an ambient variable the embedder refuses, the
    start fails with a fresh ``EmbeddingError`` that has no cause or
    context, and no frame of its traceback holds the key file's value
    (compared as booleans, so a failure cannot print it)."""
    config = _semantic_config(tmp_path, database.app).model_copy(
        update={"mode": "production"}
    )
    config.paths.credentials.mkdir(exist_ok=True)
    (config.paths.credentials / composition.OPENAI_API_KEY_FILE).write_text(
        _FILE_KEY + "\n", "utf-8"
    )
    monkeypatch.setenv("OPENAI_BASE_URL", "https://elsewhere.invalid/v1")
    application = await _serving(config, database)
    with pytest.raises(EmbeddingError) as raised:
        async with LifespanManager(application):
            pytest.fail("the refused embedder started")
    error = raised.value
    held: list[bool] = []
    trace = error.__traceback__
    while trace is not None:
        held.extend(
            isinstance(value, str) and _FILE_KEY in value
            for value in trace.tb_frame.f_locals.values()
        )
        trace = trace.tb_next
    assert error.code == "embedding_environment_refused"
    assert (error.__cause__, error.__context__) == (None, None)
    assert held and not any(held)


def test_the_full_policy_string_used_here_is_pinned_literally() -> None:
    """The expected full policy above comes from the production formatter;
    this literal makes a change to its text fail here too."""
    assert _GRADED_POLICY == (
        "fused/v2: body words (BM25 k1 1.2 b 0.4, scope "
        "statistics), body vectors (pooled cosine, depth 256); convex fusion "
        "of scores over each list's best, weights identifiers 0 words 3 "
        "vectors 2; ties newest then id; relevant_only: word, identifier or "
        "semantic-member match"
    )


@pytest.mark.postgres
@pytest.mark.anyio
@pytest.mark.parametrize("report", [True, False])
async def test_the_dreaming_report_runs_in_the_server_only_when_it_is_on(
    tmp_path: Path,
    database: PostgresDatabase,
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
    report: bool,
) -> None:
    """Due at once and then in a day: the server writes one report on its
    own store while it serves, stops cleanly, and frees the lease. With the
    block present and the report off, nothing runs and no file appears."""
    asked: list[datetime] = []

    def due(after: datetime, at: str) -> datetime:
        asked.append(after)
        return after if len(asked) == 1 else after + timedelta(days=1)

    monkeypatch.setattr(dreaming, "next_run", due)
    config = _config(tmp_path, database.app).model_copy(
        update={"dreaming": DreamingConfig(report=report)}
    )
    token = _bootstrap(config, database)
    application = composition.build_application(config)
    async with LifespanManager(application), _client(application) as client:
        written = await _ingest(client, token)
        assert written.status_code == 200, written.text
        if report:
            with anyio.fail_after(15):
                while len(asked) < 2:  # noqa: ASYNC110
                    await anyio.sleep(0.01)
        assert (await client.get("/health/ready")).status_code == 200
    assert recorded.named("dreaming_report_failed") == []
    completed = recorded.named("dreaming_report_completed")
    files = [path.name for path in config.paths.data.rglob("*.json")]
    assert (len(completed), len(files)) == ((1, 1) if report else (0, 0))
    assert recorded.delivery == ["started", "cancelled"]
    _free(database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_a_lost_lease_ends_a_dreaming_report_and_its_loop(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The report in hand is told to stop and the loop is cancelled while
    the process is still up, before any shutdown."""
    monkeypatch.setattr(composition, "HEARTBEAT_INTERVAL_S", 0.05)
    running = threading.Event()
    life: list[str] = []
    loop = dreaming.run_dreaming_loop

    def report(
        store: object, day: object, *, stopping: threading.Event, **_: Any
    ) -> None:
        running.set()
        life.append("stopped" if stopping.wait(15) else "never stopped")
        raise dreaming.DreamingStopped

    async def watched(*arguments: Any, **options: Any) -> None:
        try:
            await loop(*arguments, **options)
        except anyio.get_cancelled_exc_class():
            life.append("cancelled")
            raise

    asked: list[datetime] = []

    def due(after: datetime, at: str) -> datetime:
        asked.append(after)
        return after if len(asked) == 1 else after + timedelta(days=1)

    monkeypatch.setattr(dreaming, "next_run", due)
    monkeypatch.setattr(composition, "write_report", report)
    monkeypatch.setattr(composition, "run_dreaming_loop", watched)
    config = _config(tmp_path, database.app).model_copy(
        update={"dreaming": DreamingConfig(report=True)}
    )
    _bootstrap(config, database)
    exit_asked = anyio.Event()
    application = composition.build_application(config, request_exit=exit_asked.set)
    async with LifespanManager(application):
        assert await anyio.to_thread.run_sync(running.wait, 15)
        admin.execute("SELECT pg_terminate_backend(%s)", (_lease_backend(admin),))
        with anyio.fail_after(15):
            await exit_asked.wait()
            while len(life) < 2:  # noqa: ASYNC110
                await anyio.sleep(0.01)
        assert life == ["stopped", "cancelled"]
    _free(database)


@pytest.mark.postgres
@pytest.mark.anyio
async def test_the_server_writes_statements_at_night_and_delivery_embeds_them(
    tmp_path: Path,
    database: PostgresDatabase,
    admin: psycopg.Connection[Any],
    stub: _Stub,
    logged: Recorded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long fact remembered in one run of the server has, after a night of
    the next, its statements row, written through the configured provider
    alone, and their vectors: no command and no restart in between."""
    plain = _semantic_config(tmp_path, database.app, repair_cap=0).model_copy(
        update={
            "semantic": SemanticConfig(enabled=True, statement_vectors=True),
            "descriptor_provider": DescriptorProviderConfig(
                base_url="http://127.0.0.1:9/v1", model="small"
            ),
        }
    )
    token = _bootstrap(plain, database)
    application = await _serving(plain, database)
    async with LifespanManager(application), _client(application) as client:
        long = "The sky is blue at noon and red at dusk. " + "It is wide. " * 40
        (sky, sun) = await _remember(client, token, "rest", long, "colour sun")
        await _soon(lambda: _indexed(admin) == {sky, sun})
        await _soon(lambda: _rows(admin) == [])
    assert _questions(admin) == set()
    said = ["The sky is blue at noon.", "The sky is red at dusk."]
    opened: list[tuple[Any, ...]] = []
    sent: list[dict[str, object]] = []

    class Provider:
        def complete(self, payload: dict[str, object]) -> derive_descriptors.Answer:
            sent.append(payload)
            return derive_descriptors.Answer(content=json.dumps({"statements": said}))

    def provider(*arguments: Any) -> Provider:
        opened.append(arguments)
        return Provider()

    monkeypatch.setattr(composition, "ChatCompletionsProvider", provider)
    monkeypatch.setattr(dreaming_statements, "SETTLE_SECONDS", 0)
    asked: list[datetime] = []

    def due(after: datetime, at: str) -> datetime:
        asked.append(after)
        return after if len(asked) == 1 else after + timedelta(days=1)

    monkeypatch.setattr(dreaming, "next_run", due)
    ((principal,),) = admin.execute(
        "SELECT principal_id FROM cairn.principals LIMIT 1"
    ).fetchall()
    nightly = plain.model_copy(
        update={
            "dreaming": DreamingConfig(
                statements=DreamingStatementsConfig(
                    realm=REALM,
                    principal=str(principal),
                    send_to="127.0.0.1",
                    monthly_requests=10,
                )
            )
        }
    )
    application = await _serving(nightly, database)
    async with LifespanManager(application), _client(application):
        await _soon(lambda: _questions(admin) == {(sky, 0), (sky, 1)})
        await _soon(lambda: _rows(admin) == [])
    assert [message["messages"][1]["content"] for message in sent] == [long]  # type: ignore[index]
    ((provider_config, credentials, timeout, forbidden),) = opened
    assert (provider_config, timeout) == (plain.descriptor_provider, 30.0)
    assert credentials == plain.paths.credentials
    assert isinstance(forbidden, Forbidden)
    assert admin.execute(
        "SELECT fact_id, recipe, principal_id FROM cairn.fact_derived_descriptors"
    ).fetchall() == [(sky, "statements/v1", str(principal))]
    (completed,) = [
        line for line in logged.events() if line["event"].startswith("dreaming_")
    ]
    assert (completed["event"], completed["figures"]["described"]) == (
        "dreaming_statements_completed",
        1,
    )
    # The report was not asked for.
    assert [p.name for p in (nightly.paths.data / "dreaming").iterdir()] == [
        "statements-state.json"
    ]
    await anyio.to_thread.run_sync(lease_free, database)
