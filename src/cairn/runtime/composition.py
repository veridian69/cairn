import asyncio
import concurrent.futures
import contextlib
import contextvars
import gc
import hashlib
import logging
import os
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import anyio
import anyio.lowlevel
from fastapi import FastAPI
from starlette.responses import RedirectResponse
from starlette.routing import Route

from cairn import __version__
from cairn.administration.commands import CairnAdministration
from cairn.authority.credentials import CredentialAuthenticator
from cairn.authority.diagnostics import CairnDiagnostics
from cairn.authority.memory import CairnMemory
from cairn.authority.memory_pages import CairnMemoryPages
from cairn.authority.mutations import CairnAuthority
from cairn.authority.proposals import CairnProposals
from cairn.authority.recall_snapshots import SnapshotStore
from cairn.authority.sessions import CairnSessions
from cairn.catalogue.custody_checkpoint import (
    write_custody_checkpoints,
)
from cairn.catalogue.errors import CatalogueStorageError
from cairn.catalogue.pg_migration import Secret
from cairn.catalogue.pg_privileges import session_may_insert
from cairn.catalogue.store import (
    CatalogueStore,
    StoreCommitUnknown,
    StoreContention,
    StoreError,
    StoreFenced,
)
from cairn.catalogue.timestamps import parse_timestamp
from cairn.catalogue.transactions import CatalogueTransactions
from cairn.catalogue.verification import (
    VerificationError,
    VerificationReport,
    VerifiedCustody,
    verify_store,
)
from cairn.evidence.pg_attic import PostgresAttic
from cairn.operations.derive_descriptors import TABLE as DERIVED_TABLE
from cairn.operations.derive_descriptors import (
    ChatCompletionsProvider,
    forbidden_credentials,
)
from cairn.operations.metrics import DriftCheckOutcome, Metrics, OutboxQueue
from cairn.projection.adapter import IndexAdapter
from cairn.projection.embedding import (
    CompatibleEmbedding,
    EmbeddingCode,
    EmbeddingError,
    Forbidden,
    open_openai_embedding,
)
from cairn.projection.models import resolve_embedding_recipe
from cairn.projection.pg_index import (
    EMBEDDING_DRIFT,
    REBUILD_REQUIRED,
    RETRYABLE_STARTUP_REFUSALS,
    DriftCheck,
    PostgresIndex,
    build_deterministic_embedding,
    offline_index,
)
from cairn.projection.repair import coverage_auditor
from cairn.runtime.config import OPENAI_API_KEY_FILE as OPENAI_API_KEY_FILE
from cairn.runtime.config import CairnConfig, DreamingConfig
from cairn.runtime.delivery import IndexCheck, IndexStartup, run_delivery_loop
from cairn.runtime.dreaming import run_dreaming_loop, write_report
from cairn.runtime.dreaming_statements import (
    TIMEOUT_SECONDS as STATEMENTS_TIMEOUT_SECONDS,
)
from cairn.runtime.dreaming_statements import write_statements
from cairn.runtime.lease import LeaseError, shown_detail
from cairn.runtime.logging import (
    Dependency,
    LogEvent,
    RuntimeFailureCode,
    SafeLogger,
    StoreCertificate,
    configure_logging,
)
from cairn.runtime.ownership import (
    STORE_REFUSALS,
    Owned,
    Owner,
    PackagingError,
    ServingStore,
    open_owner,
    store_certificate_warnings,
)
from cairn.runtime.status import RuntimeStatus
from cairn.screening import SecretScreen
from cairn.transports.mcp.framing import bearer_authentication
from cairn.transports.mcp.manifest import packaged_manifest_bytes
from cairn.transports.mcp.mount import (
    MOUNT_PATH,
    MOUNT_ROUTE_NAME,
    McpTransport,
    build_mcp_server,
    build_session_manager,
    running_session_manager,
)
from cairn.transports.memory.contracts import (
    MANIFEST_NAME,
    OPENAPI_NAME,
    packaged_bytes,
)
from cairn.transports.memory.dispatch import MemoryDispatch
from cairn.transports.memory.instructions import connector_instructions
from cairn.transports.memory.operations import EVERYDAY_TOOL_NAMES
from cairn.transports.memory.operations import TOOL_NAMES as MEMORY_TOOL_NAMES
from cairn.transports.memory.routes import register_routes as register_memory_routes
from cairn.transports.memory.server import EVERYDAY_MOUNT_PATH, EVERYDAY_TOOLS
from cairn.transports.memory.server import MOUNT_PATH as MEMORY_MOUNT_PATH
from cairn.transports.memory.server import build_server as build_memory_server
from cairn.transports.rest.app import register_foundation_routes
from cairn.transports.rest.middleware import FoundationMiddleware
from cairn.transports.rest.v1.errors import register_boundary_handlers
from cairn.transports.rest.v1.openapi import packaged_contract_bytes
from cairn.transports.rest.v1.routes import register_v1_routes


@dataclass(slots=True)
class _CatalogueState:
    report: VerificationReport
    closed: bool = False

    def close(self) -> None:
        self.closed = True


@dataclass(frozen=True, slots=True)
class StartRefusal:
    """What a failed lifespan start leaves on ``application.state`` for
    ``serve`` to print: the closed code of the refusal raised, and the
    store's closed start-up code (``shown_detail``) where there is one."""

    code: str
    detail: str | None = None
    credential: str | None = None


@dataclass(frozen=True, slots=True)
class ContractState:
    """P-32's readiness requirement: the packaged contract artefact.

    An instance that cannot read its own contract has a broken build, not
    a runtime condition, so ``_contract_state`` refuses to construct the
    application at all rather than serving with a null digest (Operator,
    7 August 2026) — which leaves ``loaded`` always true here and the
    readiness arm reachable only by a test replacing this function. The
    arm stays because P-32 puts the requirement on readiness, and because
    a future contract source that can legitimately be absent would
    otherwise have to reintroduce it.
    """

    loaded: bool
    digest: str
    mcp_digest: str


def _contract_state() -> ContractState:
    """I-76: the digest is the SHA-256 of the packaged bytes, computed
    once at startup and reported unchanged by ``GET /v1/instance``.

    I-89 adds the MCP manifest's digest, computed here by the same two
    lines and under the same rule: an instance that cannot read either
    packaged artefact has a broken build, so both are read in the one
    place whose ``OSError`` refuses the start."""
    return ContractState(
        loaded=True,
        digest=hashlib.sha256(packaged_contract_bytes()).hexdigest(),
        mcp_digest=hashlib.sha256(packaged_manifest_bytes()).hexdigest(),
    )


# I-92/P-67: ``paths.credentials`` is the adapter-credential directory,
# one secret per named file. Compose bind-mounts the directory read-only.


class AdapterCredentialError(Exception):
    """A required adapter credential is absent or unreadable.

    ``credential`` is the convention file name and never its contents:
    I-32 applied to the one class of value that must not appear in a
    failure, a log line or a traceback.
    """

    def __init__(self, code: str, credential: str) -> None:
        self.code = code
        self.credential = credential
        super().__init__(f"adapter credential error: {code} ({credential})")


def _read_credential(directory: Path, name: str) -> str | None:
    """One credential file's value, or ``None`` when it is absent.

    Treat an empty file as absent to avoid passing a blank password.
    Exactly one trailing newline is stripped, because every tool that
    writes these files adds one; anything else in the file is the value,
    byte for byte.
    """
    try:
        raw = (directory / name).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        # Chained for the operator's traceback: an ``OSError`` carries the
        # path and the errno, never the file's contents.
        raise AdapterCredentialError("credential_unreadable", name) from error
    text, usable = _credential_text(raw)
    # Nothing of the file survives in this frame when the refusal is raised:
    # a traceback renderer that shows frame locals would otherwise show it.
    del raw
    if not usable:
        try:
            raise AdapterCredentialError("credential_unreadable", name)
        except AdapterCredentialError as refusal:
            # A caller already handling a failure, a decode of this same
            # file for one, would otherwise lend it to the refusal as its
            # context.
            refusal.__context__ = None
            raise
    return text


def _credential_text(raw: bytes) -> tuple[str | None, bool]:
    """The value in a credential file's bytes, and whether they are usable.

    One trailing newline is stripped first, so the decoder never sees it.
    ``(None, True)`` is a file with nothing left after that, an empty one
    or a lone newline. ``(None, False)`` is a malformed one,
    and it is returned rather than raised so that the refusal is built after
    this frame and its handler have gone. ``UnicodeDecodeError`` holds the
    file's bytes in its ``object`` attribute, and ``raise ... from None``
    inside the handler hides it from display while leaving it reachable as
    ``__context__``.
    """
    value = raw.removesuffix(b"\n")
    if not value:
        return None, True
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        return None, False
    if "\x00" in text:
        # A NUL is corruption in a file that holds a single credential.
        # Refused here, by the one rule that governs every credential
        # file, so it arrives as P-67's typed
        # refusal rather than as an untyped crash past every handler that
        # knows what a credential failure is.
        return None, False
    return text, True


def _require_credential(directory: Path, name: str) -> str:
    value = _read_credential(directory, name)
    if value is None:
        raise AdapterCredentialError("credential_missing", name)
    return value


def postgres_index(
    config: CairnConfig, transactions: CatalogueTransactions, password: Secret
) -> PostgresIndex | None:
    """The configured semantic index, owned by the caller, or ``None``
    when semantic search is disabled.
    Under ``mode: test`` the deterministic embedder, paired with the test
    space; in production the provider's embedder, paired with the
    production space, its key read from ``paths.credentials`` and passed
    directly, never into the environment. ``password`` is the store login's:
    neither it nor the file it came from may be a compatible provider's key.
    Nothing is called here.

    An embedder's refusal is raised again from here as a fresh
    ``EmbeddingError``, once the frames that held the key are gone, so no
    traceback of it carries the key."""
    if not config.semantic_enabled:
        return None
    assert config.semantic is not None
    questions = config.semantic.question_vectors
    statements = config.semantic.statement_vectors
    recipe = resolve_embedding_recipe(config)
    if recipe.route == "test":
        return PostgresIndex(
            transactions,
            build_deterministic_embedding(config.mode),
            space=recipe.space,
            recipe=recipe,
            question_vectors=questions,
            statement_vectors=statements,
        )
    if recipe.route == "compatible":
        try:
            compatible = CompatibleEmbedding(
                recipe,
                config.semantic,
                config.paths.credentials,
                forbidden=lambda: Forbidden(
                    config.paths.credentials,
                    (config.store.password_file,),
                    (password.reveal().encode("utf-8"),),
                ),
            )
        except EmbeddingError as error:
            disabled = offline_index(
                transactions,
                config.mode,
                recipe=recipe,
                question_vectors=questions,
                statement_vectors=statements,
            )
            disabled.refusal = error.code
            return disabled
        return PostgresIndex(
            transactions,
            compatible,
            space=recipe.space,
            recipe=recipe,
            question_vectors=questions,
            statement_vectors=statements,
        )
    refusal: tuple[EmbeddingCode, str | None] | None = None
    try:
        embedding = open_openai_embedding(
            _require_credential(config.paths.credentials, OPENAI_API_KEY_FILE)
        )
    except EmbeddingError as error:
        refusal = (error.code, error.variable)
    if refusal is not None:
        raise EmbeddingError(*refusal)
    return PostgresIndex(
        transactions,
        embedding,
        space=recipe.space,
        recipe=recipe,
        question_vectors=questions,
        statement_vectors=statements,
    )


# How often the server's heartbeat probes its PostgreSQL lease, in
# seconds. Read at each beat, so that a test can shorten it.
HEARTBEAT_INTERVAL_S: float = 5.0

# The bound on /health/ready's round trip to the PostgreSQL store, in
# seconds: inside the Compose healthcheck's 2 s request, so that an
# unreachable store answers not-ready rather than a request that times out.
# A pool with no free connection for this long also answers not-ready.
# Compose marks the container unhealthy and leaves it running.
READY_PROBE_S: float = 1.5
_READY_POLL_S: float = 0.01


def readiness_probe(
    reachable: Callable[[float], bool],
) -> Callable[[], Awaitable[bool]]:
    """``reachable`` as /health/ready asks it. One probe runs at a time, on
    a worker thread of its own, so that requests holding every shared thread
    cannot keep readiness from answering; requests arriving meanwhile share
    its answer. Each waits no longer than the bound, and a probe still
    running then is left to end by itself: nothing starts another before it
    has, so there is never more than the one.

    A waiter polls the worker's own flag. Nothing is bound to an event loop
    and nothing is left on the flight by a waiter that gives up, so the
    probe serves whichever loop asks next."""
    worker = concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="cairn-ready"
    )
    flight: tuple[threading.Event, list[bool]] | None = None
    # Starting a flight and reading the current one are one step, whatever
    # thread asks. Never held across an await.
    starting = threading.Lock()

    def current() -> tuple[threading.Event, list[bool]]:
        nonlocal flight
        with starting:
            if flight is None or flight[0].is_set():
                finished = threading.Event()
                verdict = [False]

                def ask() -> None:
                    try:
                        verdict[0] = bool(reachable(READY_PROBE_S))
                    except Exception:
                        verdict[0] = False
                    finally:
                        finished.set()

                worker.submit(ask)
                flight = (finished, verdict)
            return flight

    async def probe() -> bool:
        done, answer = current()
        with anyio.move_on_after(READY_PROBE_S + 0.25):
            while not done.is_set():  # noqa: ASYNC110
                await anyio.sleep(_READY_POLL_S)
            return answer[0]
        return False

    return probe


def build_application(
    config: CairnConfig,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    index_adapter: IndexAdapter | None = None,
    request_exit: Callable[[], None] | None = None,
    freeze_after_start: bool = False,
) -> FastAPI:
    """``index_adapter`` is the P-38 composition seam, the same device as
    ``clock``: conformance injects its deterministic and hostile adapters
    through it. Omitted, the configuration decides.

    The lifespan acquires the catalogue through ``open_owner`` and binds
    its ``ServingStore``. The handle closes when the lifespan ends or the
    lease is lost. One application serves one generation, with one
    lifespan. On lease loss ``request_exit`` asks uvicorn to exit. Without
    that callback the process stays up and refuses store calls.
    The login is built here. A host resolution failure (``LeaseError``) or
    an unreadable packaged migration set (``PackagingError``) is logged as
    a start failure. Login configuration errors raise ``ConfigError``.
    ``freeze_after_start``, ``serve``'s alone: not for a process that
    builds many applications, as the tests do."""
    status = RuntimeStatus()
    logger = configure_logging(sys.stderr)
    metrics = Metrics()
    try:
        owner = open_owner(config)
    except LeaseError as error:
        # A host that resolves to nothing: a start failure, before any
        # lifespan, as a refusal of ownership would be in one.
        logger.emit(
            LogEvent.RUNTIME_START_FAILED,
            transport=None,
            instance_id=config.instance_id,
            failure_code=_lease_failure_code(error),
            detail=shown_detail(error.detail),
        )
        raise
    except PackagingError:
        logger.emit(
            LogEvent.RUNTIME_START_FAILED,
            transport=None,
            instance_id=config.instance_id,
            failure_code=RuntimeFailureCode.CATALOGUE_INVALID,
        )
        raise
    try:
        contract = _contract_state()
        memory_digest = hashlib.sha256(packaged_bytes(OPENAPI_NAME)).hexdigest()
        memory_mcp_digest = hashlib.sha256(packaged_bytes(MANIFEST_NAME)).hexdigest()
    except OSError:
        # A package built without its own contract artefact. Refused here
        # rather than at first request, so the failure is a start failure
        # like the lease and catalogue ones beside it.
        logger.emit(
            LogEvent.RUNTIME_START_FAILED,
            transport=None,
            instance_id=config.instance_id,
            failure_code=RuntimeFailureCode.CONTRACT_UNAVAILABLE,
        )
        raise

    # One writer gate embodied twice: the threading lock inside the shared
    # CatalogueTransactions serialises every catalogue write wherever it
    # originates, and the anyio lock in register_v1_routes serialises the
    # request-level write paths so handlers queue on the event loop instead
    # of stacking worker threads against the inner lock (P-29). Outbox
    # delivery, when Task 12 wires its loop, shares this same transactions
    # instance and therefore the same inner gate.
    uuid_factory: Callable[[], UUID] = uuid4
    writer_gate = threading.Lock()
    # The lifespan binds this handle to its acquired store. Calls before
    # binding or after closing it raise StoreUnavailable("store_not_open").
    handle = ServingStore()
    store: CatalogueStore = handle
    transactions = CatalogueTransactions(
        store,
        writer_gate=writer_gate,
        clock=clock,
        uuid_factory=uuid_factory,
    )
    screen = SecretScreen()
    # An injected adapter belongs to whoever injected it — conformance
    # builds its deterministic and hostile adapters and expects them to
    # outlive the application — so composition closes only what it built
    # itself. ``owned_index`` is that and nothing else.
    owned_index: PostgresIndex | None = None
    legacy_embedding_refusal: AdapterCredentialError | EmbeddingError | None = None
    if index_adapter is not None:
        index: IndexAdapter | None = index_adapter
    else:
        try:
            owned_index = postgres_index(config, transactions, owner.login.password)
            index = owned_index
        except (AdapterCredentialError, EmbeddingError) as error:
            # The catalogue must first decide whether this start needs a
            # provider at all. Keep only the legacy refusal's closed fields.
            legacy_embedding_refusal = (
                AdapterCredentialError(error.code, error.credential)
                if isinstance(error, AdapterCredentialError)
                else EmbeddingError(error.code, error.variable)
            )
            recipe = resolve_embedding_recipe(config)
            owned_index = offline_index(
                transactions,
                config.mode,
                recipe=recipe,
                question_vectors=config.semantic is not None
                and config.semantic.question_vectors,
                statement_vectors=config.semantic is not None
                and config.semantic.statement_vectors,
            )
            index = owned_index
    # Delivery and retrieval share the Attic. Its payloads use the same
    # database and its writes go through the catalogue's fence.
    attic = PostgresAttic(transactions) if config.attic.enabled else None
    authority = CairnAuthority(
        store,
        transactions,
        clock,
        uuid_factory,
        # Attic is the exact-evidence store, so its toggle is the payload
        # path's toggle; no other configuration field governs it.
        exact_evidence_enabled=config.attic.enabled,
        screen=screen,
        # P-39: with no index there is no deliverer, so projection work is
        # not queued at all rather than accumulating undrainably.
        retrieval_index_enabled=index is not None,
        index=index,
        attic=attic,
        metrics=metrics,
        logger=logger,
    )
    administration = CairnAdministration(
        store,
        transactions,
        clock,
        uuid_factory,
        entropy=os.urandom,
        screen=screen,
    )
    authenticator = CredentialAuthenticator(store, clock)

    # P-29's single writer gate, held by both transports. Hoisted out of
    # the ``register_v1_routes`` call it used to be constructed in, so the
    # MCP mutation handlers serialise against the REST ones rather than
    # against a second lock of their own.
    write_gate = anyio.Lock()
    memory = CairnMemory(
        store,
        transactions,
        clock,
        uuid_factory,
        screen,
        index=index,
        semantic_evidence=index if isinstance(index, PostgresIndex) else None,
        embedding_recipe=(
            index.embedding_recipe if isinstance(index, PostgresIndex) else None
        ),
        logger=logger,
    )
    # Process-local continuation state: dropped, never persisted, on shutdown.
    snapshots = SnapshotStore()
    memory_dispatch = MemoryDispatch(
        authority=authority,
        proposals=CairnProposals(
            store, transactions, clock, screen, authority, logger=logger
        ),
        sessions=CairnSessions(
            store, transactions, clock, uuid_factory, screen, authority
        ),
        memory=memory,
        pages=CairnMemoryPages(memory, snapshots),
        diagnostics=CairnDiagnostics(
            store,
            transactions,
            clock,
            embedding_drift=(
                index.drift_state if isinstance(index, PostgresIndex) else None
            ),
        ),
        product_version=__version__,
        contract_digest=memory_digest,
        mcp_contract_digest=memory_mcp_digest,
        transactions=transactions,
        screen=screen,
        store=store,
        write_gate=write_gate,
    )
    memory_manager = build_session_manager(
        build_memory_server(
            memory_dispatch,
            connector_instructions(config.mcp.instructions_realm),
            version=__version__,
        )
    )
    everyday_manager = build_session_manager(
        build_memory_server(
            memory_dispatch,
            connector_instructions(config.mcp.instructions_realm),
            version=__version__,
            tools=EVERYDAY_TOOLS,
        )
    )

    # I-84's second transport over the same contract. Built per
    # application because the SDK permits ``run()`` once per manager
    # instance, so a shared one could not survive a second build.
    mcp_manager = build_session_manager(
        build_mcp_server(
            authority=authority,
            administration=administration,
            transactions=transactions,
            screen=screen,
            store=store,
            write_gate=write_gate,
            clock=clock,
            instance_id=config.instance_id,
            product_version=__version__,
            contract_digest=contract.digest,
            mcp_contract_digest=contract.mcp_digest,
        )
    )

    runs: list[bool] = []
    shutdown_pending = [True]
    # Ends a dreaming report between two batches.
    stopping = threading.Event()

    def begin_shutdown() -> None:
        """Ruling 7 (design note 2b, decision 1): once exit is asked for,
        the semantic index starts no further provider call for a fact, and a
        start that has not yet reached the commit of its custody checkpoint
        does not make it. ``serve`` calls it from uvicorn's exit handling and on a lost lease,
        the lifespan on a lost lease, on a cancellation that reaches a
        worker it waits for (``_settled``), and first thing once serving
        ends. It sets a flag and
        waits for no call. Once only, claimed before the call: a signal
        handler may call this while an earlier call holds the flag's lock,
        which it must not wait for."""
        try:
            shutdown_pending.pop()
        except IndexError:
            return
        stopping.set()
        if isinstance(owned_index, PostgresIndex):
            owned_index.request_close()

    def verify_and_bind(owned: Owned) -> VerificationReport:
        """The start's verification and then, on a catalogue with custody
        mutations that no digest covers, their checkpoints. Nothing else
        writes yet: the process owns the catalogue and serves nothing. If
        exit is asked for before the last step to their commit, none is
        committed. One that was is logged here, on the worker, because a
        cancelled start drops its result."""
        verified: list[VerifiedCustody] = []
        report = verify_store(
            owned.store,
            config.instance_id,
            stored_text="skip",
            on_custody=verified.append,
        )
        checkpoints = tuple(
            checkpoint
            for custody in verified
            for checkpoint in write_custody_checkpoints(
                transactions,
                custody,
                uuid_factory=uuid_factory,
                stopping=lambda: not shutdown_pending,
            )
        )
        for checkpoint in checkpoints:
            logger.emit(
                LogEvent.CUSTODY_CHECKPOINT_WRITTEN,
                transport=None,
                instance_id=config.instance_id,
                realm=checkpoint.realm,
                covered_writes=checkpoint.writes,
                covered_rows=checkpoint.rows,
                duration_ms=checkpoint.duration_ms,
            )
        if checkpoints:
            report = replace(
                report,
                event_count=report.event_count + len(checkpoints),
                unbound_write_count=0,
            )
        return report

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        """Start, in order (design note, section 3 with G3, G4 and C2):
        ownership on a worker thread (on PostgreSQL the lease, the
        preflight, the publication and the store); the handle bound;
        verification, the custody checkpoint where one is owed and the
        outbox sample on the concrete store; the two
        session managers entered; ownership probed once more; only then
        started and ready, the heartbeat begun and the delivery worker,
        held until now, released; for ``serve``, the collector frozen.
        uvicorn binds its sockets only once this start-up has returned.

        After that probe the lease can still die. Until the next beat (at
        most ``HEARTBEAT_INTERVAL_S`` plus the lease's wait) writes are
        refused by the fence in the database, and reads are served on the
        epoch check alone until a replacement publishes; a request already
        inside a store transaction finishes under the database's fence
        rules. The heartbeat narrows nothing the fence guarantees: it makes
        a fenced process stop promptly. On a lost lease it closes the
        handle, marks the runtime stopping, cancels the delivery and
        dreaming workers alone, logs ``lease_lost`` and asks the process to
        exit; it raises nothing here.

        Shutdown, each step shielded from cancellation and none skipped by
        a failure of an earlier one: ``begin_shutdown``, the heartbeat
        cancelled and awaited, the session managers, the delivery worker
        cancelled and awaited, the owned index closed, the handle closed,
        then the owner released: the store's pool, and the lease last and
        always. A cancelled start reaches it only once its worker thread has
        finished (``_settled``): the start's and the watcher's workers
        settle, the index is closed, the one drift reporter drains, and
        only then are the store and the owner released."""

        def start_failed(
            failure_code: RuntimeFailureCode,
            *,
            refusal: str,
            catalogue: bool = False,
            detail: str | None = None,
            credential: str | None = None,
        ) -> None:
            """Every start failure of the lifespan: the log line, and the
            refusal ``serve`` prints, which does not show uvicorn's own log
            of it. ``refusal`` is the closed code of the exception raised,
            ``detail`` the store's closed start-up code where there is one."""
            application.state.start_refusal = StartRefusal(refusal, detail, credential)
            logger.emit(
                LogEvent.RUNTIME_START_FAILED,
                transport=None,
                instance_id=config.instance_id,
                dependency=Dependency.CATALOGUE if catalogue else None,
                failure_code=failure_code,
                detail=detail,
            )

        # One application, one serving generation: refused before anything
        # is acquired, whether or not the first run got as far as binding.
        if runs or handle.used:
            start_failed(
                RuntimeFailureCode.DATA_UNAVAILABLE, refusal="data_unavailable"
            )
            raise LeaseError("data_unavailable")
        runs.append(True)
        catalogue_state: _CatalogueState | None = None
        limiter = anyio.CapacityLimiter(1)
        # Whatever leaves the start, from any step and of any type, is one
        # start failure: one log line and one refusal for serve, both
        # closed codes, chosen by _start_failure alone (never the
        # exception's text). Set once the start has completed.
        started = False
        try:
            owned = await _settled(
                owner.acquire, limiter=limiter, on_cancel=begin_shutdown
            )
            handle.bind(owned.store)
            report = await _settled(
                lambda: verify_and_bind(owned),
                limiter=limiter,
                on_cancel=begin_shutdown,
            )
            catalogue_state = _CatalogueState(report=report)
            application.state.catalogue_state = catalogue_state
            delivery_index = index
            retry_index: Callable[[], Awaitable[IndexStartup]] | None = None
            check_index: Callable[[], Awaitable[IndexCheck]] | None = None
            sample_held: Callable[[], None] | None = None
            held = False
            if isinstance(owned_index, PostgresIndex):
                pg_index = owned_index
                references_logged: list[float] = []

                def log_references() -> None:
                    """The agreement of the two rounds of the start that
                    took and stored the references: a measure of the
                    provider's own repeatability, for the threshold. Once
                    the start or retry that stored them has settled,
                    whatever it returned or raised (a shutdown included),
                    and once only; a later start reads them and takes
                    none."""
                    agreement = pg_index.reference_agreement
                    if agreement is not None and not references_logged:
                        references_logged.append(agreement)
                        logger.emit(
                            LogEvent.EMBEDDING_REFERENCES_TAKEN,
                            transport=None,
                            instance_id=config.instance_id,
                            similarity=agreement,
                        )

                try:
                    refusal = await _settled(
                        pg_index.start, limiter=limiter, on_cancel=begin_shutdown
                    )
                finally:
                    log_references()
                if legacy_embedding_refusal is not None and refusal != REBUILD_REQUIRED:
                    raise legacy_embedding_refusal

                def log_refusal(event: LogEvent, code: str) -> None:
                    logger.emit(
                        event,
                        level=logging.WARNING,
                        transport=None,
                        instance_id=config.instance_id,
                        adapter_code=code,
                    )

                def report_drift_state() -> None:
                    """After each start, retry and check, whatever it
                    returned (see ``_report_drift``)."""
                    _report_drift(pg_index, metrics, logger, config.instance_id)

                def log_held() -> None:
                    """A start that found drift recorded earlier (a
                    confirmed row, or a pending row whose confirmation never
                    ended cleanly), held until rebuild-index; it asked the
                    provider nothing and is no check. Drift this start
                    confirmed is ``_report_drift``'s. Either way Cairn
                    serves search by words and holds projection."""
                    found = pg_index.drift_held
                    if found is None:
                        return
                    state, similarity, canary = found
                    logger.emit(
                        LogEvent.EMBEDDING_DRIFT_HELD,
                        level=logging.ERROR,
                        transport=None,
                        instance_id=config.instance_id,
                        adapter_code=EMBEDDING_DRIFT,
                        similarity=similarity,
                        canary=canary,
                        drift_state=state,
                    )

                async def retry_start() -> IndexStartup:
                    try:
                        code = await _settled(
                            pg_index.start, limiter=limiter, on_cancel=begin_shutdown
                        )
                    finally:
                        log_references()
                    report_drift_state()
                    if code is None:
                        logger.emit(
                            LogEvent.SEMANTIC_INDEX_RECOVERED,
                            transport=None,
                            instance_id=config.instance_id,
                        )
                        return IndexStartup.READY
                    if code in RETRYABLE_STARTUP_REFUSALS:
                        return IndexStartup.RETRY
                    if code == EMBEDDING_DRIFT:
                        log_held()
                        return IndexStartup.HELD
                    if code != "index_shutdown":
                        log_refusal(LogEvent.SEMANTIC_INDEX_REFUSED, code)
                    return IndexStartup.REFUSED

                report_drift_state()
                if refusal in RETRYABLE_STARTUP_REFUSALS:
                    assert refusal is not None
                    log_refusal(LogEvent.SEMANTIC_INDEX_RETRYING, refusal)
                    retry_index = retry_start
                elif refusal == EMBEDDING_DRIFT:
                    # Operator's ruling: drift does not refuse the start.
                    log_held()
                    held = True
                elif refusal is not None:
                    log_refusal(LogEvent.SEMANTIC_INDEX_REFUSED, refusal)
                    delivery_index = None

                async def check_drift() -> IndexCheck:
                    # The check's result, kept by the worker itself: a
                    # cancellation (a shutdown, a lost lease) is raised in
                    # its place, once the worker has finished, and what the
                    # check settled is still logged and counted once.
                    # Confirmed drift and failed writes are queued in the
                    # index and drained by teardown.
                    settled: list[DriftCheck] = []
                    result: DriftCheck | None = None
                    try:
                        await _settled(
                            lambda: settled.append(pg_index.check_drift()),
                            limiter=limiter,
                            on_cancel=begin_shutdown,
                        )
                        (result,) = settled
                    except anyio.get_cancelled_exc_class():
                        if settled:
                            report_drift_check(settled[0])
                        raise
                    except Exception as error:
                        logger.emit(
                            LogEvent.EMBEDDING_DRIFT_CHECK_FAILED,
                            level=logging.WARNING,
                            transport=None,
                            instance_id=config.instance_id,
                            exception_type=type(error).__name__,
                        )
                    if result is not None:
                        report_drift_check(result)
                    report_drift_state()
                    # What drift does is the index's refusal alone: a
                    # refused index holds projection, whatever the check said.
                    if pg_index.refusal is not None:
                        return IndexCheck.HOLD
                    if pg_index.drift_retry_due or (
                        result is not None
                        and result.outcome in ("suspected", "unavailable")
                    ):
                        # Unanswered, or a drift-state read or write owed:
                        # check again soon, not in an interval.
                        return IndexCheck.RECHECK
                    return IndexCheck.SERVE

                def report_drift_check(result: DriftCheck) -> None:
                    """The check's log line and counts; no decision. A
                    pass the store stopped (``unavailable`` with
                    ``index_store_failed``) asked the provider nothing: it
                    is no check, and its failure is ``_report_drift``'s."""
                    stopped = (
                        result.outcome == "unavailable"
                        and result.code == "index_store_failed"
                    )
                    if result.outcome in ("unavailable", "suspected") and not stopped:
                        metrics.observe_drift_check(
                            DriftCheckOutcome(result.outcome), result.similarity
                        )
                        logger.emit(
                            LogEvent.EMBEDDING_DRIFT_CHECK_FAILED
                            if result.outcome == "unavailable"
                            else LogEvent.EMBEDDING_DRIFT_SUSPECTED,
                            level=logging.WARNING,
                            transport=None,
                            instance_id=config.instance_id,
                            adapter_code=result.code,
                            similarity=result.similarity,
                            canary=result.canary,
                        )
                    # Drift is counted and logged by _report_drift.
                    if result.outcome in ("match", "unconfirmed"):
                        metrics.observe_drift_check(
                            DriftCheckOutcome(result.outcome), result.similarity
                        )
                    if result.outcome == "unconfirmed":
                        logger.emit(
                            LogEvent.EMBEDDING_DRIFT_UNCONFIRMED,
                            level=logging.WARNING,
                            transport=None,
                            instance_id=config.instance_id,
                            similarity=result.similarity,
                            canary=result.canary,
                        )

                def sample_projection_backlog() -> None:
                    """The projection gauges while drift holds projection,
                    which no delivery pass then updates."""
                    for queue, depth, age in _sample_outbox_state(owned.store, clock):
                        if queue is OutboxQueue.PROJECTION:
                            metrics.set_outbox_state(
                                queue, depth=depth, oldest_age_seconds=age
                            )

                if pg_index.checks_drift and delivery_index is not None:
                    check_index = check_drift
                    sample_held = sample_projection_backlog
            outbox_state = await _settled(
                lambda: _sample_outbox_state(owned.store, clock),
                limiter=limiter,
                on_cancel=begin_shutdown,
            )
            for queue, depth, oldest_age_seconds in outbox_state:
                metrics.set_outbox_state(
                    queue,
                    depth=depth,
                    oldest_age_seconds=oldest_age_seconds,
                )
            # I-99: unverified before the first request can arrive, which is
            # after this startup returns; the loop's audit verifies it.
            auditor = (
                coverage_auditor(delivery_index) if delivery_index is not None else None
            )
            if auditor is not None and config.delivery.repair_cap > 0:
                auditor.set_coverage_verified(False)
            # P-41: the loop runs only once the lease is held, the catalogue
            # has verified and ownership has been probed after the session
            # managers started, so nothing drains an outbox an instance has
            # not proved it owns and can read. Its own cancel scope is what
            # the heartbeat and the shutdown cancel: cancelling the task
            # group's would cancel this lifespan too. Cancelled, the loop
            # stops between passes; a pass already on a worker thread runs
            # to completion, so the confirming transaction is never torn
            # mid-flight (I-25).
            delivery_scope = anyio.CancelScope()
            # The dreaming task's own: a scope belongs to one task. It is
            # cancelled wherever delivery's is.
            dreaming_scope = anyio.CancelScope()
            delivery_released = anyio.Event()

            async def deliver() -> None:
                with delivery_scope:
                    await delivery_released.wait()
                    await run_delivery_loop(
                        transactions,
                        attic=attic,
                        index=delivery_index,
                        interval_seconds=float(config.delivery.interval_seconds),
                        chunk_size=config.delivery.chunk_size,
                        repair_cap=config.delivery.repair_cap,
                        clock=clock,
                        metrics=metrics,
                        logger=logger,
                        retry_index=retry_index,
                        check_index=check_index,
                        sample_held=sample_held,
                        held=held,
                    )

            async def dream(settings: DreamingConfig) -> None:
                with dreaming_scope:
                    await delivery_released.wait()
                    steps: list[tuple[Callable[[date], None], LogEvent]] = []
                    if settings.report:
                        steps.append(
                            (
                                lambda day: write_report(
                                    store,
                                    day,
                                    data=config.paths.data,
                                    clock=clock,
                                    stopping=stopping,
                                    logger=logger,
                                ),
                                LogEvent.DREAMING_REPORT_FAILED,
                            )
                        )
                    asked = config.descriptor_provider
                    if settings.statements is not None and asked is not None:
                        statements = settings.statements
                        steps.append(
                            (
                                lambda day: write_statements(
                                    transactions,
                                    settings=statements,
                                    model=asked.model,
                                    # The store password as the login loaded
                                    # it, as the offline command refuses it.
                                    provider=lambda: ChatCompletionsProvider(
                                        asked,
                                        config.paths.credentials,
                                        STATEMENTS_TIMEOUT_SECONDS,
                                        Forbidden(
                                            config.paths.credentials,
                                            forbidden_credentials(config),
                                            (
                                                owner.login.password.reveal().encode(
                                                    "utf-8"
                                                ),
                                            ),
                                        ),
                                    ),
                                    data=config.paths.data,
                                    clock=clock,
                                    stopping=stopping,
                                    may_insert=lambda: session_may_insert(
                                        owner.login, DERIVED_TABLE
                                    ),
                                    check_lease=owned.check,
                                    uuid_factory=uuid_factory,
                                    logger=logger,
                                ),
                                LogEvent.DREAMING_STATEMENTS_FAILED,
                            )
                        )
                    await run_dreaming_loop(settings, steps, clock=clock, logger=logger)

            async def lease_lost() -> None:
                handle.close()
                await status.mark_stopping()
                # Before the cancellation: a drift worker or delivery pass
                # in flight sends no further provider request, and the
                # delivery task waits for it before it ends.
                begin_shutdown()
                delivery_scope.cancel()
                dreaming_scope.cancel()
                logger.emit(
                    LogEvent.LEASE_LOST,
                    level=logging.ERROR,
                    transport=None,
                    instance_id=config.instance_id,
                )
                if request_exit is not None:
                    request_exit()

            async def heartbeat(checked: Owned) -> None:
                beat = anyio.CapacityLimiter(1)
                while True:
                    await anyio.sleep(HEARTBEAT_INTERVAL_S)
                    try:
                        await anyio.to_thread.run_sync(checked.check, limiter=beat)
                    except Exception:
                        # LeaseError, or anything else that leaves ownership
                        # unproved: the same.
                        await lease_lost()
                        return

            # A failed probe is raised once the task groups are left, so
            # that it reaches the caller as itself and not in a group.
            probe_failure: LeaseError | None = None
            async with anyio.create_task_group() as delivery_group:
                delivery_group.start_soon(deliver)
                if config.dreaming is not None and (
                    config.dreaming.report or config.dreaming.statements is not None
                ):
                    delivery_group.start_soon(dream, config.dreaming)
                try:
                    # The MCP session managers' own task groups, held open
                    # for the serving lifetime. Inside the delivery group
                    # so they are torn down first: the transport must stop
                    # accepting requests before the loop that drains what
                    # they wrote is cancelled.
                    async with (
                        running_session_manager(mcp_manager),
                        running_session_manager(memory_manager),
                        running_session_manager(everyday_manager),
                    ):
                        try:
                            await _settled(
                                owned.check, limiter=limiter, on_cancel=begin_shutdown
                            )
                        except LeaseError as error:
                            probe_failure = error
                        if probe_failure is None:
                            await status.mark_started()
                            # P-32: readiness additionally requires the packaged
                            # contract to have loaded; the seam is honest even
                            # while the value is a placeholder.
                            if contract.loaded:
                                await status.mark_ready()
                            logger.emit(
                                LogEvent.CATALOGUE_VERIFIED,
                                transport=None,
                                instance_id=config.instance_id,
                                dependency=Dependency.CATALOGUE,
                            )
                            # A warning only: bounded, and it never fails
                            # the start (store_certificate_warnings).
                            await anyio.to_thread.run_sync(
                                _report_store_certificates,
                                logger,
                                config.instance_id,
                                owner,
                                clock(),
                                abandon_on_cancel=True,
                            )
                            logger.emit(
                                LogEvent.RUNTIME_STARTED,
                                transport=None,
                                instance_id=config.instance_id,
                            )
                            # The heartbeat's own task group, of which it is the
                            # only member, entered last so that it is left
                            # first: a beat on its worker thread finishes, or
                            # times out at the lease's wait, before anything
                            # else is torn down.
                            async with anyio.create_task_group() as heartbeat_group:
                                heartbeat_group.start_soon(heartbeat, owned)
                                delivery_released.set()
                                started = True
                                # For ``serve``: a server that then exits
                                # without starting could not bind its socket.
                                application.state.lifespan_started = True
                                if freeze_after_start:
                                    _freeze_collector()
                                try:
                                    yield
                                finally:
                                    begin_shutdown()
                                    heartbeat_group.cancel_scope.cancel()
                finally:
                    # I-20: mark shutdown on the adapter *before* waiting
                    # for the delivery worker. PostgresIndex cancels
                    # nothing: its call in flight finishes or ends on its
                    # own timeouts, and its request goes through
                    # ``begin_shutdown``, here for a start that never served.
                    begin_shutdown()
                    delivery_scope.cancel()
                    dreaming_scope.cancel()
            if probe_failure is not None:
                raise probe_failure
        except Exception as error:
            if not started:
                failure = _start_failure(error)
                start_failed(
                    failure.code,
                    refusal=failure.refusal,
                    catalogue=failure.catalogue,
                    detail=failure.detail,
                    credential=failure.credential,
                )
            raise
        finally:
            await _to_completion(
                _shut_down(
                    status=status,
                    catalogue_state=catalogue_state,
                    snapshots=snapshots,
                    owned_index=owned_index,
                    handle=handle,
                    owner=owner,
                    logger=logger,
                    metrics=metrics,
                    instance_id=config.instance_id,
                )
            )

    application = FastAPI(
        title="Cairn",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # The router's redirect takes its Location from the Host header and
        # answers before authentication. Without it a path with a trailing
        # slash is an unknown path.
        redirect_slashes=False,
        lifespan=lifespan,
        # FastAPI's native OpenTelemetry support is on by default: it reports
        # request paths and query strings to whichever provider the process
        # has configured, and FASTAPI_OTEL_AUTO_CONFIGURE=true makes it build
        # OTLP exporters from OTEL_* variables at startup. Cairn is private
        # and self-hosted, so composition closes that path, even when an
        # ambient environment or a co-installed SDK asks to enable it.
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "auto_configure": False,
        },
    )
    application.state.begin_shutdown = begin_shutdown
    application.add_middleware(
        FoundationMiddleware,
        logger=logger,
        metrics=metrics,
    )

    register_foundation_routes(
        application,
        status=status,
        metrics=metrics,
        reachable=readiness_probe(handle.reachable),
    )
    # I-70's out-of-route boundary: an unknown path and a wrong method
    # answer in the I-26 envelope rather than Starlette's default body.
    register_boundary_handlers(application)
    register_v1_routes(
        application,
        authenticator=authenticator,
        authority=authority,
        administration=administration,
        transactions=transactions,
        screen=screen,
        store=store,
        write_gate=write_gate,
        instance_id=config.instance_id,
        product_version=__version__,
        contract_digest=contract.digest,
        mcp_contract_digest=contract.mcp_digest,
        clock=clock,
    )
    # I-84: registered after the verb-named routes, inside `/v1`, as a
    # second transport over the same contract rather than a second
    # contract. A Route rather than a Mount so the path matches exactly —
    # see McpTransport for why the prefix form is wrong here.
    application.router.routes.append(
        Route(
            MOUNT_PATH,
            McpTransport(
                mcp_manager,
                # P-54: the same ``authenticate_request`` the verb-named
                # routes call, over the same catalogue, bound once here
                # rather than reached for per request.
                authenticate=bearer_authentication(
                    authenticator=authenticator,
                    transactions=transactions,
                    store=store,
                ),
            ),
            name=MOUNT_ROUTE_NAME,
            methods=None,
        )
    )
    # The one slash form that is documented to redirect, to a fixed path.
    application.router.routes.append(
        Route(MOUNT_PATH + "/", RedirectResponse(MOUNT_PATH), methods=None)
    )
    register_memory_routes(
        application, dispatch=memory_dispatch, authenticator=authenticator
    )
    for path, manager, tool_names, name in (
        (MEMORY_MOUNT_PATH, memory_manager, MEMORY_TOOL_NAMES, "memory_mcp"),
        (
            EVERYDAY_MOUNT_PATH,
            everyday_manager,
            EVERYDAY_TOOL_NAMES,
            "memory_mcp_everyday",
        ),
    ):
        application.router.routes.append(
            Route(
                path,
                McpTransport(
                    manager,
                    tool_names=tool_names,
                    authenticate=bearer_authentication(
                        authenticator=authenticator,
                        transactions=transactions,
                        store=store,
                    ),
                ),
                name=name,
                methods=None,
            )
        )
    return application


def _freeze_collector() -> None:
    """Collect unreachable cycles, then freeze the remaining tracked
    objects so full collections while serving skip them. Cycles that
    become unreachable later can survive until process exit. This
    optimisation is best effort."""
    try:
        gc.collect()
        gc.freeze()
    except Exception:
        pass


# Shutdown tasks in flight, held so that none is collected while it runs.
_SHUTTING_DOWN: set[asyncio.Task[None]] = set()


async def _to_completion(work: Coroutine[Any, Any, None]) -> None:
    """Runs ``work`` as a task of its own, retained, and returns only once
    it has finished (G3). While it runs:

    * an AnyIO scope's cancellation is not delivered: the wait is inside a
      shielded scope, so AnyIO does not resend it on every iteration. It is
      delivered, as itself, at the checkpoint after the work has finished,
      and the scope that issued it absorbs it;
    * a native ``Task.cancel()``, which a shielded scope does not hold, is
      caught by ``asyncio.shield`` around the task; the first one caught is
      kept and that same object is raised once the work has finished.

    The work's own failure is raised as it is."""
    task = asyncio.get_running_loop().create_task(work)
    _SHUTTING_DOWN.add(task)
    task.add_done_callback(_SHUTTING_DOWN.discard)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await _wait_shielded(task)
        except asyncio.CancelledError as error:
            if cancelled is None:
                cancelled = error
    task.result()
    if cancelled is not None:
        raise cancelled
    await anyio.lowlevel.checkpoint_if_cancelled()


async def _wait_shielded(task: asyncio.Task[None]) -> None:
    """One wait for ``task``: shielded from AnyIO's cancellation, and the
    task itself shielded from a native one. A test seam: one call per
    wake-up of the wait."""
    with anyio.CancelScope(shield=True):
        await asyncio.shield(task)


# Workers dispatched by ``_settled`` whose threads have not yet finished:
# the future each thread settles with its outcome.
_SETTLING: set[concurrent.futures.Future[Any]] = set()


def _dispatch[T](work: Callable[[], T]) -> concurrent.futures.Future[T]:
    """``work`` on a thread of its own, started here. Its outcome, whatever
    it raises (``SystemExit`` included), is kept in the returned future,
    which that thread alone settles: no task carries it, so cancelling a
    task neither abandons the worker nor lets its error escape anywhere.
    Marked running before the thread starts, the future cannot be
    cancelled. Not a daemon: the interpreter waits for the thread before it
    exits, and a lease the process holds ends only after it."""
    future: concurrent.futures.Future[T] = concurrent.futures.Future()
    future.set_running_or_notify_cancel()
    context = contextvars.copy_context()

    def run() -> None:
        try:
            result = context.run(work)
        except BaseException as error:
            future.set_exception(error)
        else:
            future.set_result(result)

    threading.Thread(target=run, name="settled-worker", daemon=False).start()
    return future


async def _settled[T](
    work: Callable[[], T],
    *,
    limiter: anyio.CapacityLimiter,
    on_cancel: Callable[[], None],
) -> T:
    """``work`` on a worker thread, returning or raising only once that
    thread has finished, so that teardown never closes the index, drains
    its reports or releases the store and the owner while a start-up worker
    or a drift worker is still running. AnyIO's own wait for
    the thread holds against a scope's cancellation but not against a
    native ``Task.cancel()``, which leaves the thread running and gives its
    limiter token back. Here:

    * a cancellation of either kind already pending, arriving while the
      token is awaited, or landing as the token is handed over, is raised
      before anything is dispatched; the token goes back and ``on_cancel``
      is not called: nothing runs that it would stop;
    * the token is taken here and given back only once the worker's
      completion has been seen. The worker's thread keeps its own outcome
      (``_dispatch``); no task stands between the two, so nothing a runner
      cancels can end the worker's wait early;
    * the first wait for it can be cancelled, natively or by an AnyIO
      scope, and so can the instant after it, when the worker has finished
      and the helper has not yet resumed. The first cancellation calls
      ``on_cancel`` once (in Cairn ``begin_shutdown``: no further provider
      request); every later wait is shielded from AnyIO's, and a later
      native one, a closing runner's included, is caught there;
    * the waits never raise the worker's error. Once the thread has
      finished, the first cancellation caught is raised as itself (an AnyIO
      scope absorbs its own) and the worker's result or error is dropped;
      later cancellations are dropped too. With no cancellation the result
      is returned and the error raised unchanged. Should ``on_cancel``
      itself raise, of any type, the worker is waited for all the same and
      its outcome dropped; then the callback's error is raised, with the
      cancellation as its context.

    When the loop is torn down: a closing ``asyncio.Runner`` cancels every
    task once and runs the loop until they have all ended, so the helper
    sees the worker finish and teardown follows it. ``serve`` does not rely
    on it: its server runs the lifespan's teardown on a forced exit too,
    before uvicorn replays the signals. If the loop is instead abandoned and the
    helper's coroutine closed (``GeneratorExit``: it can wait no longer),
    ``on_cancel`` is called if it has not been, the token is never given
    back, and the exception goes on; the thread runs to its end, and the
    interpreter waits for it before it exits.

    What the worker queued for reporting stays queued (``_report_drift``
    drains it at teardown); a caller that must report the worker's own
    result under cancellation records it from inside ``work``.

    There is no timeout that abandons the thread: that would reopen the
    race with the store's release. The wait is bounded by the worker's own
    timers: once closing, a canary round sends no further request, a
    request already sent ends by its client's timers and a store statement
    by the store's."""
    await anyio.lowlevel.checkpoint()
    await limiter.acquire()
    try:
        # AnyIO does not cancel a task whose wait has already resolved: a
        # scope cancelled as the token was handed over is looked for here.
        await anyio.lowlevel.checkpoint_if_cancelled()
        future = _dispatch(work)
    except BaseException:
        limiter.release()
        raise
    _SETTLING.add(future)
    future.add_done_callback(_SETTLING.discard)
    loop = asyncio.get_running_loop()
    finished = asyncio.Event()

    def wake(_: object) -> None:
        with contextlib.suppress(RuntimeError):  # the loop has closed
            loop.call_soon_threadsafe(finished.set)

    future.add_done_callback(wake)
    cancelled: asyncio.CancelledError | None = None
    close_failure: BaseException | None = None
    try:
        try:
            await finished.wait()
            # As at the handover: a scope cancelled after the worker had
            # finished and before this task resumed.
            await anyio.lowlevel.checkpoint_if_cancelled()
        except asyncio.CancelledError as error:
            cancelled = error
            try:
                on_cancel()
            except BaseException as failure:
                close_failure = failure
        while not future.done():
            try:
                with anyio.CancelScope(shield=True):
                    await finished.wait()
            except asyncio.CancelledError:
                pass  # a later native cancellation: the first is kept
    except BaseException:
        # Left before the worker's completion was seen: the coroutine was
        # closed with its loop. The token stays taken.
        if cancelled is None:
            with contextlib.suppress(BaseException):
                on_cancel()
        raise
    _SETTLING.discard(future)  # its done callback may not have run yet
    limiter.release()
    if cancelled is None:
        return future.result()
    future.exception()  # dropped: the cancellation takes precedence
    if close_failure is not None:
        raise close_failure
    raise cancelled


def _report_drift(
    index: PostgresIndex, metrics: Metrics, logger: SafeLogger, instance_id: UUID
) -> None:
    """The one reporter of the drift check's outcomes, after each start,
    retry and check and at teardown, once the worker has settled: each
    newly confirmed drift counted and logged once
    (``embedding_drift_detected``), one error line for each failed
    drift-state read or write (``embedding_drift_unsaved``; the index tries
    it again first next time), and the held gauge. ``take_drift_reports``
    hands each over once, so nothing is reported twice."""
    confirmations, failures = index.take_drift_reports()
    for similarity, canary in confirmations:
        metrics.observe_drift_check(DriftCheckOutcome.DRIFT, similarity)
        logger.emit(
            LogEvent.EMBEDDING_DRIFT_DETECTED,
            level=logging.ERROR,
            transport=None,
            instance_id=instance_id,
            adapter_code=EMBEDDING_DRIFT,
            similarity=similarity,
            canary=canary,
        )
    for _ in range(failures):
        logger.emit(
            LogEvent.EMBEDDING_DRIFT_UNSAVED,
            level=logging.ERROR,
            transport=None,
            instance_id=instance_id,
            adapter_code="index_store_failed",
        )
    metrics.set_drift_held(index.drift_hold)


async def _shut_down(
    *,
    status: RuntimeStatus,
    catalogue_state: _CatalogueState | None,
    snapshots: SnapshotStore,
    owned_index: PostgresIndex | None,
    handle: ServingStore,
    owner: Owner,
    logger: SafeLogger,
    metrics: Metrics,
    instance_id: UUID,
) -> None:
    """The lifespan's last steps, run to completion by ``_to_completion``,
    each run whatever an earlier one raised; the first failure is raised once all have run. A
    failure to release the owner is logged with a closed code: the lease
    is released all the same (``Owner.release``: pool, then lease, always)
    and ends with its connection when the process exits if it was not."""
    # Its own worker thread: the shared limiter may be full, and nothing
    # here may wait for a token another task holds.
    limiter = anyio.CapacityLimiter(1)
    failure: BaseException | None = None
    try:
        if catalogue_state is not None:
            await status.mark_stopping()
            catalogue_state.close()
        # Restart drops every continuation.
        snapshots.close()
    except BaseException as error:
        failure = error
    try:
        # After the delivery task group has exited, never before: the
        # loop projects through this adapter, and a pass already on a
        # worker thread runs to completion. Off the event loop because
        # ``close()`` is synchronous and joins the adapter's own thread.
        if owned_index is not None:
            await anyio.to_thread.run_sync(owned_index.close, limiter=limiter)
            if isinstance(owned_index, PostgresIndex):
                # After close, so after any worker the cancelled lifespan left
                # running: what it confirmed or failed to write is reported
                # here, once (the reports are taken, never read twice).
                _report_drift(owned_index, metrics, logger, instance_id)
    except BaseException as error:
        failure = failure or error
    handle.close()
    released = True
    try:
        await anyio.to_thread.run_sync(owner.release, limiter=limiter)
    except Exception as error:
        released = False
        logger.emit(
            LogEvent.STORE_RELEASE_FAILED,
            level=logging.ERROR,
            transport=None,
            instance_id=instance_id,
            exception_type=type(error).__name__,
        )
    if failure is not None:
        raise failure
    if catalogue_state is not None and released:
        logger.emit(
            LogEvent.RUNTIME_STOPPED,
            transport=None,
            instance_id=instance_id,
        )


@dataclass(frozen=True, slots=True)
class _StartFailure:
    code: RuntimeFailureCode
    refusal: str
    catalogue: bool = False
    detail: str | None = None
    credential: str | None = None


_UNAVAILABLE = _StartFailure(RuntimeFailureCode.DATA_UNAVAILABLE, "data_unavailable")


def _start_failure(error: BaseException) -> _StartFailure:
    """The one map from an exception leaving the lifespan's start, at any
    step, to its start failure: closed codes only, never the exception's
    text. A group of one (a failure inside a task group) is its member;
    anything not named here is ``data_unavailable``."""
    while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    if isinstance(error, LeaseError):
        return _StartFailure(
            _lease_failure_code(error),
            error.code,
            # As the verification's own instance_mismatch names it.
            catalogue=error.code == "instance_mismatch",
            detail=shown_detail(error.detail),
        )
    if isinstance(error, VerificationError):
        return _StartFailure(
            _verification_failure_code(error),
            error.code,
            catalogue=True,
            detail=shown_detail(error.detail),
        )
    if isinstance(error, AdapterCredentialError):
        return _StartFailure(
            RuntimeFailureCode.CREDENTIALS_UNAVAILABLE,
            error.code,
            credential=error.credential,
        )
    if isinstance(error, EmbeddingError):
        return _StartFailure(RuntimeFailureCode.CREDENTIALS_UNAVAILABLE, error.code)
    if isinstance(error, CatalogueStorageError):
        # Outbox rows the sample cannot read: the catalogue's content.
        return _StartFailure(
            RuntimeFailureCode.CATALOGUE_INVALID, "catalogue_invalid", catalogue=True
        )
    if isinstance(
        error, (StoreError, StoreFenced, StoreContention, StoreCommitUnknown)
    ):
        # The store unreachable, or its ownership taken, after it was owned.
        return _StartFailure(
            RuntimeFailureCode.DATA_UNAVAILABLE, "data_unavailable", catalogue=True
        )
    return _UNAVAILABLE


def _report_store_certificates(
    logger: SafeLogger, instance_id: UUID, owner: Owner, now: datetime
) -> None:
    """One warning line per store TLS certificate that is expiring or could
    not be read (``store_certificate_warnings``)."""
    for role, certificate in store_certificate_warnings(owner.login, now):
        which = StoreCertificate(role)
        if certificate is None:
            logger.emit(
                LogEvent.STORE_CERTIFICATE_UNCHECKED,
                level=logging.WARNING,
                transport=None,
                instance_id=instance_id,
                certificate=which,
            )
            continue
        end = certificate.not_valid_after_utc
        logger.emit(
            LogEvent.STORE_CERTIFICATE_EXPIRING,
            level=logging.WARNING,
            transport=None,
            instance_id=instance_id,
            certificate=which,
            not_after=end,
            days_left=(end - now).days,
        )


def _lease_failure_code(error: LeaseError) -> RuntimeFailureCode:
    """The start failure of an ownership refusal: a lease held elsewhere, a
    start-up refusal of the store (its closed code is the refusal's
    ``detail``, which the log line carries), or the database not
    reachable or not publishable; or a PostgreSQL catalogue bound to
    another instance identifier, refused before publication."""
    if error.code == "already_locked":
        return RuntimeFailureCode.ALREADY_LOCKED
    if error.code == "instance_mismatch":
        return RuntimeFailureCode.INSTANCE_MISMATCH
    if error.detail in STORE_REFUSALS:
        return RuntimeFailureCode.STORE_INVALID
    return RuntimeFailureCode.DATA_UNAVAILABLE


def _verification_failure_code(error: VerificationError) -> RuntimeFailureCode:
    if error.code == "catalogue_unavailable":
        return RuntimeFailureCode.DATA_UNAVAILABLE
    if error.code == "instance_mismatch":
        return RuntimeFailureCode.INSTANCE_MISMATCH
    return RuntimeFailureCode.CATALOGUE_INVALID


def _sample_outbox_state(
    store: CatalogueStore,
    clock: Callable[[], datetime],
) -> tuple[tuple[OutboxQueue, int, float], ...]:
    """Reads both outbox queues' depth and oldest-row age in one read
    connection (P-18), once at startup.

    Both tables' ``created_at`` CHECK (migration 0003,
    ``ck_evidence_outbox_created_at`` / ``ck_projection_outbox_created_at``)
    pins length and the dash/colon/dot/``T``/``Z`` positions and restricts
    every character to the class ``[0-9TZ:.-]`` — but that class also
    permits a separator character at a digit position, so e.g.
    ``9999-99-99T99:99:99.999999Z`` passes the CHECK while being no real
    calendar timestamp: shape-only, not meaning-constraining, the same gap
    documented for the outbox identity GLOB CHECKs in
    ``cairn.evidence.delivery``. Unlike delivery's ``ORDER BY``, which
    never parses ``created_at`` and so needs no guard, this function turns
    the oldest row's value into a ``datetime`` to compute an age, so it
    goes through ``parse_timestamp`` — the established reading guard — and
    a malformed value surfaces as ``CatalogueStorageError`` rather than an
    unguarded ``ValueError``. The caller in ``build_application`` treats
    that as a startup failure: full outbox content validation is Task 12's
    remit, not this one's.
    """
    with store.read() as connection:
        evidence_row = connection.execute(
            "SELECT COUNT(*), MIN(created_at) FROM evidence_outbox"
        ).fetchone()
        projection_row = connection.execute(
            "SELECT COUNT(*), MIN(created_at) FROM projection_outbox"
        ).fetchone()
    now = clock()
    return (
        (OutboxQueue.EVIDENCE, *_depth_and_age(evidence_row, now)),
        (OutboxQueue.PROJECTION, *_depth_and_age(projection_row, now)),
    )


def _depth_and_age(row: object, now: datetime) -> tuple[int, float]:
    depth, oldest_created_at = cast(tuple[int, str | None], row)
    if oldest_created_at is None:
        return depth, 0.0
    oldest = parse_timestamp(oldest_created_at)
    # Clamped for the same reason as delivery's _oldest_age_seconds: a
    # future-dated row is negative, set_outbox_state refuses that with a
    # TypeError, and here that TypeError would abort startup over a gauge
    # rather than over anything wrong with the catalogue.
    return depth, max(0.0, (now - oldest).total_seconds())
