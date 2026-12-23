"""The P-41 background delivery loop: lifecycle, resilience and shutdown,
plus the in-memory index tests inject.

Two levels. The loop function is driven directly against a real catalogue
whose outbox rows were written by a real ingest, with counting adapters
standing in for Attic and the retrieval index — so the deliverers do their genuine
work and the test observes only the loop's own behaviour. The composed
application is then exercised through its real lifespan, proving the loop
starts after verification, drains while the server runs, and stops without
abandoning durable work.

Timing stays out of the assertions: intervals are tiny and the tests wait
on an event the adapter sets, rather than sleeping and hoping.
"""

import asyncio
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import anyio
import httpx
import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from support import catalogue_rows
from support.memory_catalogue import hand_over, store_for
from support.pg_custody import Double
from support.store import catalogue_store

import cairn.runtime.composition as composition
import cairn.runtime.delivery as runtime_delivery
from cairn.authority.credentials import mint_token
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.gate import Actor
from cairn.authority.mutations import CairnAuthority, IngestAssertion
from cairn.catalogue.audit import Classification, Scope, TrustClass
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import CatalogueTransactions, Committed
from cairn.catalogue.verification import VerificationError
from cairn.evidence.adapter import (
    FetchedPayload,
    PayloadAbsent,
    PayloadCorrupt,
    PayloadStored,
)
from cairn.evidence.pg_attic import PostgresAttic
from cairn.projection.adapter import (
    CoverageAudit,
    FactProjected,
    IndexAdapter,
    ProjectedFactState,
    ProjectionFailed,
)
from cairn.projection.delivery import DeliveryReport, deliver_projection_outbox
from cairn.projection.memory import (
    MemoryIndex,
)
from cairn.runtime.config import (
    AtticConfig,
    CairnConfig,
    DeliveryConfig,
    HttpConfig,
    PathConfig,
)
from cairn.runtime.delivery import IndexCheck, IndexStartup, run_delivery_loop
from cairn.runtime.logging import SafeLogger, configure_logging
from cairn.screening import SecretScreen

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 5, 12, 0, 0, tzinfo=UTC)
TS = canonical_timestamp(NOW)
FUTURE_TS = canonical_timestamp(datetime(2099, 1, 1, tzinfo=UTC))
REALM = "acme"
PRINCIPAL_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
CREDENTIAL_ID = UUID("aaaaaaaa-bbbb-4aaa-8aaa-aaaaaaaaaaaa")
GRANT_ID = UUID("eeeeeeee-1111-4eee-8eee-eeeeeeeeeeee")


def _config(
    data_path: Path,
    *,
    attic_enabled: bool = False,
    interval_seconds: int = 1,
    chunk_size: int = 1,
    repair_cap: int = 50,
) -> CairnConfig:
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE_ID,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data_path, credentials=data_path / "credentials"),
        attic=AtticConfig(enabled=attic_enabled),
        delivery=DeliveryConfig(
            interval_seconds=interval_seconds,
            chunk_size=chunk_size,
            repair_cap=repair_cap,
        ),
        store=store_for(data_path, INSTANCE_ID, NOW),
    )


# --- adapters ----------------------------------------------------------------


class _CountingAttic:
    """Counts drains and sets an event on each, so a test can wait for a
    pass rather than sleeping past one."""

    def __init__(self, *, raises: bool = False) -> None:
        self.calls = 0
        self.raises = raises
        self.drained = threading.Event()

    def store(
        self, evidence_id: UUID, payload: bytes
    ) -> PayloadStored | PayloadCorrupt:
        self.calls += 1
        self.drained.set()
        if self.raises:
            raise RuntimeError("attic is unwell")
        return PayloadStored()

    def store_in(
        self, tx: object, evidence_id: UUID, payload: bytes, digest: bytes
    ) -> PayloadStored | PayloadCorrupt:
        return self.store(evidence_id, payload)

    def fetch(
        self, evidence_id: UUID
    ) -> FetchedPayload | PayloadAbsent | PayloadCorrupt:
        return PayloadAbsent()

    def search(self, query: str, limit: int) -> tuple[UUID, ...]:
        return ()


class _CountingIndex:
    def __init__(self, *, raises: bool = False) -> None:
        self.calls = 0
        self.raises = raises
        self.drained = threading.Event()

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        self.calls += 1
        self.drained.set()
        if self.raises:
            raise RuntimeError("index is unwell")
        return FactProjected()

    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[UUID, ...]:
        return ()

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        return None


class _DrainedAttic(Double):
    """The real PostgreSQL Attic behind ``support.pg_custody.Double``, setting
    ``drained`` on each delivery as ``_CountingAttic`` does."""

    def __init__(self, transactions: CatalogueTransactions) -> None:
        self.drained = threading.Event()
        super().__init__(
            PostgresAttic(transactions), before=lambda _tx, _call: self.drained.set()
        )


class _RaisingTransactions:
    """Stands in for ``CatalogueTransactions`` and fails every batch fetch —
    the unexpected-failure arm the deliverers do *not* convert into a
    recorded attempt, and therefore the one the loop's guard must absorb."""

    def __init__(self) -> None:
        self.calls = 0
        self.raised = threading.Event()

    def execute_compound(self, work: Callable[[object], object]) -> object:
        self.calls += 1
        self.raised.set()
        raise RuntimeError("catalogue is unwell")


# --- the loop function -------------------------------------------------------


@pytest.mark.postgres
def test_the_loop_drains_both_queues_each_pass(tmp_path: Path) -> None:
    # The Attic is the real PostgreSQL one behind a counting double: delivery
    # on PostgreSQL stores inside the row's transaction, so a plain adapter
    # is refused by design (``attic_not_transactional``).
    config = _config(tmp_path, attic_enabled=True)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=True)
    assert _depth(tmp_path, "evidence_outbox") == 1
    assert _depth(tmp_path, "projection_outbox") == 1
    attic = _DrainedAttic(_transactions(tmp_path))
    index = _CountingIndex()

    _run_loop_until(tmp_path, attic=attic, index=index, until=(attic, index))

    assert attic.calls >= 1
    assert b"loop evidence" in attic.payloads
    assert index.calls >= 1
    assert _depth(tmp_path, "evidence_outbox") == 0
    assert _depth(tmp_path, "projection_outbox") == 0


def test_startup_retry_runs_evidence_passes_while_projection_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attic, index = _CountingAttic(), _CountingIndex()
    monkeypatch.setattr(runtime_delivery, "INDEX_START_RETRY_SECONDS", 0.01)

    async def exercise() -> None:
        recovered = anyio.Event()
        retried = anyio.Event()
        projected = anyio.Event()
        evidence_only = 0
        attempts = 0

        async def check() -> IndexStartup:
            nonlocal attempts
            attempts += 1
            retried.set()
            return IndexStartup.READY if recovered.is_set() else IndexStartup.RETRY

        async def drain(*args: object, **options: object) -> tuple[int, int]:
            nonlocal evidence_only
            assert options["attic"] is attic
            if options["index"] is None:
                evidence_only += 1
            else:
                assert options["index"] is index
                assert recovered.is_set()
                projected.set()
            return 0, 0

        monkeypatch.setattr(runtime_delivery, "_drain_once", drain)
        async with anyio.create_task_group() as group:
            group.start_soon(
                lambda: run_delivery_loop(
                    cast(CatalogueTransactions, _RaisingTransactions()),
                    attic=attic,
                    index=index,
                    interval_seconds=30,
                    clock=lambda: NOW,
                    retry_index=check,
                )
            )
            with anyio.fail_after(5):
                await retried.wait()
                assert evidence_only > 0
                assert not projected.is_set()
                recovered.set()
                await projected.wait()
            assert attempts >= 2
            group.cancel_scope.cancel()

    anyio.run(exercise)


def _virtual_watch(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The index watcher's sleeps on a virtual clock: each advances it by
    exactly the delay asked for and yields once. Returns the clock."""
    now = [0.0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds
        await anyio.lowlevel.checkpoint()

    monkeypatch.setattr(runtime_delivery, "_watch_sleep", sleep)
    return now


async def _until(reached: Callable[[], bool]) -> None:
    """Poll a count the loop's passes advance; they set no event."""
    while not reached():  # noqa: ASYNC110 - a counter, not an event
        await anyio.sleep(0.005)


def test_index_checks_follow_the_start_at_their_cadence_and_hold_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the watcher's own clock: the start's retries at 1 s and then 2 s
    later; the first check a full ``INDEX_CHECK_SECONDS`` after the start
    passed, never at once; each later one a full interval after the last,
    or ``INDEX_CHECK_RETRY_SECONDS`` after a ``RECHECK`` (an unanswered or
    suspected check), again after another, and a full interval once a check
    is answered. ``HOLD`` keeps
    projection out of the passes and samples the held backlog while
    evidence still drains; ``SERVE`` releases it."""
    now = _virtual_watch(monkeypatch)
    attic, index = _CountingAttic(), _CountingIndex()
    interval = runtime_delivery.INDEX_CHECK_SECONDS
    soon = runtime_delivery.INDEX_CHECK_RETRY_SECONDS

    async def exercise() -> None:
        starts: list[float] = []
        checks: list[float] = []
        verdicts = [
            IndexCheck.SERVE,
            IndexCheck.RECHECK,
            IndexCheck.RECHECK,
            IndexCheck.SERVE,
            IndexCheck.HOLD,
            *[IndexCheck.SERVE] * 10,
        ]
        passes: list[tuple[int, bool]] = []
        samples: list[int] = []
        done = anyio.Event()

        async def start() -> IndexStartup:
            starts.append(now[0])
            return IndexStartup.READY if len(starts) == 2 else IndexStartup.RETRY

        async def check() -> IndexCheck:
            # Let two passes see the last verdict before the next check.
            seen = len(passes)
            await _until(lambda: len(passes) >= seen + 2)
            checks.append(now[0])
            if len(checks) == 6:
                done.set()
            return verdicts[len(checks) - 1]

        async def drain(*args: object, **options: object) -> tuple[int, int]:
            assert options["attic"] is attic
            passes.append((len(checks), options["index"] is index))
            return 0, 0

        monkeypatch.setattr(runtime_delivery, "_drain_once", drain)
        async with anyio.create_task_group() as group:
            group.start_soon(
                lambda: run_delivery_loop(
                    cast(CatalogueTransactions, _RaisingTransactions()),
                    attic=attic,
                    index=index,
                    interval_seconds=0.01,
                    clock=lambda: NOW,
                    retry_index=start,
                    check_index=check,
                    sample_held=lambda: samples.append(len(checks)),
                )
            )
            with anyio.fail_after(10):
                await done.wait()
                seen = len(passes)
                await _until(lambda: len(passes) >= seen + 2)
            group.cancel_scope.cancel()
        assert starts == [1.0, 3.0]
        assert checks[:6] == [
            3.0 + interval,
            3.0 + 2 * interval,
            3.0 + 2 * interval + soon,
            3.0 + 2 * interval + 2 * soon,
            3.0 + 3 * interval + 2 * soon,
            3.0 + 4 * interval + 2 * soon,
        ]
        by_count: dict[int, set[bool]] = {}
        for count, projected in passes:
            by_count.setdefault(count, set()).add(projected)
        assert all(by_count[count] == {True} for count in (1, 2, 3, 4))
        assert by_count[5] == {False}  # held
        assert by_count[6] == {True}
        # Sampled while held only (a sample on a worker thread can read the
        # count after the release).
        assert samples and min(samples) == 5

    anyio.run(exercise)


def test_a_slow_index_check_does_not_hold_up_evidence_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check that does not return (a provider at the end of its timers)
    runs beside the loop: evidence passes go on meanwhile."""
    _virtual_watch(monkeypatch)
    attic, index = _CountingAttic(), _CountingIndex()

    async def exercise() -> None:
        checking, released = anyio.Event(), anyio.Event()
        passes = 0

        async def check() -> IndexCheck:
            checking.set()
            await released.wait()
            return IndexCheck.SERVE

        async def drain(*args: object, **options: object) -> tuple[int, int]:
            nonlocal passes
            passes += 1
            return 0, 0

        monkeypatch.setattr(runtime_delivery, "_drain_once", drain)
        async with anyio.create_task_group() as group:
            group.start_soon(
                lambda: run_delivery_loop(
                    cast(CatalogueTransactions, _RaisingTransactions()),
                    attic=attic,
                    index=index,
                    interval_seconds=0.01,
                    clock=lambda: NOW,
                    check_index=check,
                )
            )
            with anyio.fail_after(5):
                await checking.wait()
                during = passes
                await _until(lambda: passes >= during + 5)
            released.set()
            group.cancel_scope.cancel()

    anyio.run(exercise)


@pytest.mark.parametrize("found", ["at_start", "on_retry"])
def test_a_start_that_finds_drift_holds_projection_and_keeps_checking(
    monkeypatch: pytest.MonkeyPatch, found: str
) -> None:
    """A start that found embedding drift, at once (``held``) or on a
    retry (``HELD``), serves: evidence drains, projection is held from the
    first pass, the held backlog is sampled, and the checks run at their
    cadence (each says ``HOLD``, retrying a drift record the store has
    not yet taken)."""
    now = _virtual_watch(monkeypatch)
    attic, index = _CountingAttic(), _CountingIndex()
    interval = runtime_delivery.INDEX_CHECK_SECONDS

    async def exercise() -> None:
        checks: list[float] = []
        passes: list[bool] = []
        samples: list[int] = []
        done = anyio.Event()

        async def start() -> IndexStartup:
            return IndexStartup.HELD

        async def check() -> IndexCheck:
            checks.append(now[0])
            if len(checks) == 2:
                done.set()
            return IndexCheck.HOLD

        async def drain(*args: object, **options: object) -> tuple[int, int]:
            assert options["attic"] is attic
            passes.append(options["index"] is None)
            return 0, 0

        monkeypatch.setattr(runtime_delivery, "_drain_once", drain)
        async with anyio.create_task_group() as group:
            group.start_soon(
                lambda: run_delivery_loop(
                    cast(CatalogueTransactions, _RaisingTransactions()),
                    attic=attic,
                    index=index,
                    interval_seconds=0.01,
                    clock=lambda: NOW,
                    retry_index=start if found == "on_retry" else None,
                    check_index=check,
                    sample_held=lambda: samples.append(len(checks)),
                    held=found == "at_start",
                )
            )
            with anyio.fail_after(5):
                await done.wait()
                seen = len(passes)
                await _until(lambda: len(passes) >= seen + 2)
            group.cancel_scope.cancel()
        assert passes and all(passes)
        assert samples
        begun = 1.0 if found == "on_retry" else 0.0
        assert checks[:2] == [begun + interval, begun + 2 * interval]

    anyio.run(exercise)


def test_no_check_runs_for_a_refused_index(monkeypatch: pytest.MonkeyPatch) -> None:
    _virtual_watch(monkeypatch)

    async def exercise() -> None:
        drained = anyio.Event()
        passes: list[bool] = []

        async def start() -> IndexStartup:
            return IndexStartup.REFUSED

        async def check() -> IndexCheck:
            raise AssertionError("a refused index is never checked")

        async def drain(*args: object, **options: object) -> tuple[int, int]:
            passes.append(options["index"] is None)
            if len(passes) >= 5:
                drained.set()
            return 0, 0

        monkeypatch.setattr(runtime_delivery, "_drain_once", drain)
        async with anyio.create_task_group() as group:
            group.start_soon(
                lambda: run_delivery_loop(
                    cast(CatalogueTransactions, _RaisingTransactions()),
                    attic=None,
                    index=_CountingIndex(),
                    interval_seconds=0.01,
                    clock=lambda: NOW,
                    retry_index=start,
                    check_index=check,
                )
            )
            with anyio.fail_after(5):
                await drained.wait()
            group.cancel_scope.cancel()
        assert all(passes)

    anyio.run(exercise)


def test_a_raising_drain_is_logged_and_the_loop_survives() -> None:
    """The property that matters at three in the morning: an adapter or
    catalogue defect degrades delivery, it does not take the instance down.
    The failure reaches an operator, and the class name is all that is
    logged — I-32 forbids the message, which may carry scope or body."""
    stream = StringIO()
    logger = configure_logging(stream)
    transactions = _RaisingTransactions()
    attic = _CountingAttic()

    async def exercise() -> None:
        async with anyio.create_task_group() as scope:
            scope.start_soon(
                lambda: run_delivery_loop(
                    cast(CatalogueTransactions, transactions),
                    attic=attic,
                    index=None,
                    interval_seconds=0.01,
                    clock=lambda: NOW,
                    logger=logger,
                )
            )
            await _await_event(transactions.raised)
            # Long enough for several further passes: the loop must keep
            # going rather than having died on the first raise.
            await anyio.sleep(0.15)
            scope.cancel_scope.cancel()

    anyio.run(exercise)

    assert transactions.calls > 1
    logged = stream.getvalue()
    assert '"event": "evidence_delivery_failed"' in logged
    assert '"exception_type": "RuntimeError"' in logged
    assert "catalogue is unwell" not in logged


@pytest.mark.postgres
def test_a_disabled_subsystem_is_not_drained(tmp_path: Path) -> None:
    """Attic disabled: its queue is left alone while the projection queue
    still drains. The evidence row here was written while Attic was on, so
    this is the operator turning it off with work outstanding."""
    config = _config(tmp_path, attic_enabled=True)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=True)
    index = _CountingIndex()

    _run_loop_until(tmp_path, attic=None, index=index, until=(index,))

    assert _depth(tmp_path, "projection_outbox") == 0
    assert _depth(tmp_path, "evidence_outbox") == 1


def test_the_loop_runs_with_both_subsystems_absent() -> None:
    """No adapters at all is a legitimate deployment — the default one —
    and the loop simply sleeps, rather than the lifecycle needing a
    conditional task."""
    transactions = _RaisingTransactions()

    async def exercise() -> None:
        with anyio.move_on_after(0.05):
            await run_delivery_loop(
                cast(CatalogueTransactions, transactions),
                attic=None,
                index=None,
                interval_seconds=0.01,
                clock=lambda: NOW,
            )

    anyio.run(exercise)

    assert transactions.calls == 0


# --- the composed application ------------------------------------------------


@pytest.mark.postgres
def test_the_loop_drains_a_real_ingest_and_stops_cleanly(tmp_path: Path) -> None:
    """End to end through the real lifespan: an ingest over ``/v1`` queues
    projection work, the loop drains it while the server runs, and shutdown
    leaves nothing outstanding."""
    config = _config(tmp_path)
    token = _seed_instance(config)
    index = _CountingIndex()
    application = _composed(config, index_adapter=index)

    async def exercise() -> None:
        async with LifespanManager(application):
            await _ingest_over_http(application, token)
            await _await_event(index.drained, 10.0)

    asyncio.run(exercise())

    assert index.calls >= 1
    assert _depth(tmp_path, "projection_outbox") == 0


@pytest.mark.postgres
def test_the_loop_does_not_start_before_verification(tmp_path: Path) -> None:
    """A catalogue that fails verification must not have been drained: the
    loop starts after that gate, so a failed start leaves the outbox
    untouched rather than delivering from an instance that never proved it
    owns the data. The failure is the realm's audit head, no longer the
    hash of the chain's last event, with a projection row queued."""
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "UPDATE audit_heads SET last_hash = ? "
            "WHERE chain_kind = 'realm' AND chain_identity = ?",
            (bytes(32), REALM),
        )
    queued = catalogue_rows.rows(tmp_path, "SELECT * FROM projection_outbox")
    assert len(queued) == 1
    index = _CountingIndex()
    application = _composed(config, index_adapter=index)

    async def exercise() -> None:
        with pytest.raises(VerificationError) as caught:
            async with LifespanManager(application):
                pass
        assert caught.value.code == "audit_head_invalid"

    asyncio.run(exercise())

    assert index.calls == 0
    # The same row, untouched: not a replacement, no attempt counted.
    assert catalogue_rows.rows(tmp_path, "SELECT * FROM projection_outbox") == queued


@pytest.mark.postgres
def test_undelivered_rows_survive_a_shutdown(tmp_path: Path) -> None:
    """I-25: shutdown leaves undelivered rows durable. The index refuses
    every projection, so the loop records failed attempts and the row is
    still queued — with its attempt recorded — after the instance stops."""
    config = _config(tmp_path)
    token = _seed_instance(config)
    index = _CountingIndex(raises=True)
    application = _composed(config, index_adapter=index)

    async def exercise() -> None:
        async with LifespanManager(application):
            await _ingest_over_http(application, token)
            await _await_event(index.drained, 10.0)

    asyncio.run(exercise())

    assert _depth(tmp_path, "projection_outbox") == 1
    assert _max_attempts(tmp_path) >= 1


@pytest.mark.postgres
def test_the_composed_application_forwards_configured_chunk_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``delivery.chunk_size`` reaches the loop of a composed application,
    where it is the read size above 100."""
    config = _config(tmp_path, chunk_size=200)
    _seed_instance(config)
    limits: list[object] = []
    done = threading.Event()

    def fake_projection(*arguments: object, **keywords: object) -> DeliveryReport:
        limits.append(keywords["limit"])
        done.set()
        return DeliveryReport(delivered=0, failed=0, remaining=0)

    monkeypatch.setattr(runtime_delivery, "deliver_projection_outbox", fake_projection)
    application = _composed(config, index_adapter=_CountingIndex())

    async def exercise() -> None:
        async with LifespanManager(application):
            await _await_event(done, 10.0)

    asyncio.run(exercise())

    assert limits[0] == 200


# --- the in-memory index ------------------------------------------------------


def test_the_memory_index_matches_projected_bodies_within_its_partitions() -> None:
    index = MemoryIndex()
    first = _projected("aaaaaaaa-0000-4000-8000-000000000001", "the build is green")
    second = _projected("aaaaaaaa-0000-4000-8000-000000000002", "the build is RED")
    elsewhere = _projected(
        "aaaaaaaa-0000-4000-8000-000000000003",
        "the build is green",
        partition_key="other",
    )
    for state in (first, second, elsewhere):
        assert index.project(state) == FactProjected()

    assert index.search("BUILD", 10, ("here",)) == (first.fact_id, second.fact_id)
    assert index.search("red", 10, ("here",)) == (second.fact_id,)
    # P-48 as amended, 10 August 2026: ``limit`` is a fetch bound, not a
    # return cap. This line previously asserted that a limit of 1 returned
    # one candidate; truncating here decides candidate membership, which
    # is I-82's at the reconciliation layer, so every match comes back.
    assert index.search("build", 1, ("here",)) == (first.fact_id, second.fact_id)
    assert index.search("build", 10, ("other",)) == (elsewhere.fact_id,)
    assert index.search("absent", 10, ("here",)) == ()


def test_the_memory_index_clears_by_partition_and_entirely() -> None:
    index = MemoryIndex()
    here = _projected("aaaaaaaa-0000-4000-8000-000000000001", "kept")
    there = _projected(
        "aaaaaaaa-0000-4000-8000-000000000002", "dropped", partition_key="other"
    )
    index.project(here)
    index.project(there)

    index.clear(("other",))
    assert index.search("dropped", 10, ("other",)) == ()
    assert index.search("kept", 10, ("here",)) == (here.fact_id,)

    index.clear(None)
    assert index.search("kept", 10, ("here",)) == ()


def test_reprojection_replaces_state_and_keeps_position() -> None:
    index = MemoryIndex()
    first = _projected("aaaaaaaa-0000-4000-8000-000000000001", "first body")
    second = _projected("aaaaaaaa-0000-4000-8000-000000000002", "second body")
    index.project(first)
    index.project(second)

    index.project(_projected(str(first.fact_id), "first body amended"))

    assert index.search("body", 10, ("here",)) == (first.fact_id, second.fact_id)
    assert index.search("amended", 10, ("here",)) == (first.fact_id,)


# --- helpers ------------------------------------------------------------------


def _composed(config: CairnConfig, **options: Any) -> Any:
    """``build_application``, after the test's own stores have handed the
    PostgreSQL catalogue over (``support.memory_catalogue.hand_over``)."""
    hand_over(config.paths.data)
    return composition.build_application(config, **options)


def _seed_instance(config: CairnConfig) -> str:
    """A migrated catalogue with one realm and one actor holding every data
    operation, by the conformance harness's direct-row recipe (bootstrap is
    CLI-only per I-63). Returns the bearer token."""
    data_path = config.paths.data
    config.paths.credentials.mkdir(parents=True, exist_ok=True)
    minted = mint_token(CREDENTIAL_ID, lambda count: bytes(range(count)))
    with catalogue_rows.write(data_path) as connection:
        connection.execute(
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)", (REALM, TS)
        )
        connection.execute(
            "INSERT INTO audit_heads "
            "(chain_kind, chain_identity, last_sequence, last_hash) "
            "VALUES ('realm', ?, 0, ?)",
            (REALM, bytes(32)),
        )
        connection.execute(
            "INSERT INTO principals (principal_id, kind, label, created_at) "
            "VALUES (?, 'human', 'loop-actor', ?)",
            (str(PRINCIPAL_ID), TS),
        )
        connection.execute(
            "INSERT INTO credentials "
            "(credential_id, principal_id, verifier, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (str(CREDENTIAL_ID), str(PRINCIPAL_ID), minted.verifier, TS),
        )
        connection.execute(
            "INSERT INTO grants (grant_id, principal_id, realm_id, scope_segments, "
            "operations, read_clearance, write_classifications, "
            "delegable_operations, issued_by, expires_at, created_at) "
            "VALUES (?, ?, ?, '[]', ?, 'restricted', ?, NULL, NULL, ?, ?)",
            (
                str(GRANT_ID),
                str(PRINCIPAL_ID),
                REALM,
                '["ingest","invalidate","promote","retrieve"]',
                '["internal","public","restricted"]',
                FUTURE_TS,
                TS,
            ),
        )
    return minted.text


def _ingest(data_path: Path, *, with_payload: bool) -> None:
    """One assertion through the real authority, so the outbox rows the loop
    drains are the ones production would write."""
    authority = CairnAuthority(
        catalogue_store(data_path),
        CatalogueTransactions(
            catalogue_store(data_path),
            writer_gate=threading.Lock(),
            clock=lambda: NOW,
            uuid_factory=uuid4,
        ),
        lambda: NOW,
        uuid4,
        exact_evidence_enabled=with_payload,
        screen=SecretScreen(),
    )
    outcome = authority.ingest(
        Actor(principal_id=PRINCIPAL_ID, credential_id=CREDENTIAL_ID),
        IngestAssertion(
            scope=Scope(REALM, ()),
            classification=Classification.INTERNAL,
            source_type=SourceType.AGENT_CLAIM,
            facts=(
                FactDraft(body="the loop drains this", valid_from=None, valid_to=None),
            ),
            requested_trust=TrustClass.CANDIDATE,
            evidence_payload=b"loop evidence" if with_payload else None,
        ),
        idempotency_key=uuid4(),
        correlation_id=uuid4(),
    )
    assert isinstance(outcome, Committed)


async def _ingest_over_http(application: FastAPI, token: str) -> None:
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://cairn"
    ) as client:
        response = await client.post(
            "/v1/ingest",
            headers={
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": str(uuid4()),
            },
            json={
                "scope": {"realm": REALM, "segments": []},
                "classification": "internal",
                "source_type": "human",
                "facts": [{"body": "the loop drains this"}],
            },
        )
        assert response.status_code == 200, response.text


def _run_loop_until(
    data_path: Path,
    *,
    attic: _CountingAttic | _DrainedAttic | None,
    index: _CountingIndex | None,
    until: tuple[_CountingAttic | _DrainedAttic | _CountingIndex, ...],
) -> None:
    transactions = CatalogueTransactions(
        catalogue_store(data_path),
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=uuid4,
    )

    async def exercise() -> None:
        async with anyio.create_task_group() as scope:
            scope.start_soon(
                lambda: run_delivery_loop(
                    transactions,
                    attic=attic,
                    index=index,
                    interval_seconds=0.01,
                    clock=lambda: NOW,
                )
            )
            for adapter in until:
                await _await_event(adapter.drained)
            # One further interval, so the confirming write of the last
            # delivery has landed before the assertions read the outbox.
            await anyio.sleep(0.1)
            scope.cancel_scope.cancel()

    anyio.run(exercise)


def _projected(
    fact_id: str, body: str, *, partition_key: str = "here"
) -> ProjectedFactState:
    return ProjectedFactState(
        fact_id=UUID(fact_id),
        partition_key=partition_key,
        body=body,
        realm_id=REALM,
        segments=(),
        classification=Classification.INTERNAL,
        trust=TrustClass.VALIDATED,
        recorded_at=NOW,
        valid_from=None,
        valid_to=None,
        invalidated_at=None,
    )


async def _await_event(event: threading.Event, seconds: float = 5.0) -> None:
    """Waits on a ``threading.Event`` without blocking the event loop.

    The adapters set theirs from the worker thread a drain runs on, so the
    wait itself goes to a thread too: blocking on ``Event.wait`` here would
    stall the very loop that is supposed to be running the drain.
    """
    assert await anyio.to_thread.run_sync(partial(event.wait, seconds)), (
        "the delivery loop did not reach the adapter within its bound"
    )


def _wait_for_drain(data_path: Path, seconds: float = 10.0) -> None:
    """Polls the outbox from a worker thread until it empties. Used where
    the adapter is the composition's own and so has no event to set."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _depth(data_path, "projection_outbox") == 0:
            return
        time.sleep(0.02)
    raise AssertionError("the projection outbox did not drain within its bound")


def _depth(data_path: Path, table: str) -> int:
    return cast(
        int, catalogue_rows.rows(data_path, f"SELECT COUNT(*) FROM {table}")[0][0]
    )


def _max_attempts(data_path: Path) -> int:
    (row,) = catalogue_rows.rows(
        data_path, "SELECT MAX(attempts) FROM projection_outbox"
    )
    return cast(int, row[0] or 0)


def test_a_progressing_pass_continues_without_the_interval_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P-86's trough: at interval 5 the loop slept after every pass even
    with rows queued, idling the provider pipe between passes. A pass that
    delivered something with work still remaining now rolls straight into
    the next pass; the interval only paces an idle or stalled queue. The
    interval here is far longer than the test's own bound, so reaching the
    second pass at all proves the sleep was skipped."""
    second_pass = threading.Event()
    passes: list[float] = []

    def fake_projection(*arguments: object, **keywords: object) -> DeliveryReport:
        passes.append(time.monotonic())
        if len(passes) >= 2:
            second_pass.set()
            return DeliveryReport(delivered=1, failed=0, remaining=0)
        return DeliveryReport(delivered=1, failed=0, remaining=5)

    monkeypatch.setattr(runtime_delivery, "deliver_projection_outbox", fake_projection)

    async def exercise() -> None:
        async with anyio.create_task_group() as scope:
            scope.start_soon(
                lambda: run_delivery_loop(
                    cast(CatalogueTransactions, _RaisingTransactions()),
                    attic=None,
                    index=cast(IndexAdapter, object()),
                    interval_seconds=30.0,
                    clock=lambda: NOW,
                )
            )
            await _await_event(second_pass)
            scope.cancel_scope.cancel()

    anyio.run(exercise)

    assert len(passes) >= 2
    assert passes[1] - passes[0] < 5.0


def test_a_stalled_pass_still_sleeps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows remaining with nothing delivered is an adapter outage, not
    progress — continuing immediately would hammer a dead adapter in a hot
    loop. The pass count over a fixed window stays near what the interval
    allows."""
    passes: list[float] = []

    def fake_projection(*arguments: object, **keywords: object) -> DeliveryReport:
        passes.append(time.monotonic())
        return DeliveryReport(delivered=0, failed=1, remaining=5)

    monkeypatch.setattr(runtime_delivery, "deliver_projection_outbox", fake_projection)

    async def exercise() -> None:
        with anyio.move_on_after(0.5):
            await run_delivery_loop(
                cast(CatalogueTransactions, _RaisingTransactions()),
                attic=None,
                index=cast(IndexAdapter, object()),
                interval_seconds=0.1,
                clock=lambda: NOW,
            )

    anyio.run(exercise)

    assert 1 <= len(passes) <= 8


def test_the_outbox_fetch_ceiling_follows_chunk_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass reads 100 rows, or ``chunk_size`` where that is larger."""
    seen: list[int] = []
    done = threading.Event()

    def fake_projection(*arguments: object, **keywords: object) -> DeliveryReport:
        seen.append(cast(int, keywords.get("limit")))
        done.set()
        return DeliveryReport(delivered=0, failed=0, remaining=0)

    monkeypatch.setattr(runtime_delivery, "deliver_projection_outbox", fake_projection)

    for chunk_size, expected_limit in ((200, 200), (2, 100)):
        seen.clear()
        done.clear()

        async def exercise(chunk_size: int = chunk_size) -> None:
            async with anyio.create_task_group() as scope:
                scope.start_soon(
                    lambda: run_delivery_loop(
                        cast(CatalogueTransactions, _RaisingTransactions()),
                        attic=None,
                        index=cast(IndexAdapter, object()),
                        interval_seconds=30.0,
                        clock=lambda: NOW,
                        chunk_size=chunk_size,
                    )
                )
                await _await_event(done)
                scope.cancel_scope.cancel()

        anyio.run(exercise)

        assert seen and seen[0] == expected_limit


@pytest.mark.postgres
def test_a_full_pass_of_failing_rows_does_not_starve_a_newer_fact(
    tmp_path: Path,
) -> None:
    """More failing rows than the loop's pass of 100 at the head of the
    queue: the loop keeps its place, so the fact behind them is reached."""
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    ((poison,),) = catalogue_rows.rows(tmp_path, "SELECT fact_id FROM facts")
    with catalogue_rows.write(tmp_path) as connection:
        for _ in range(150):
            connection.execute(
                "INSERT INTO projection_outbox "
                "(work_id, kind, fact_id, mutation_id, created_at, attempts) "
                "VALUES (?, 'fact-rebuild', ?, NULL, ?, 0)",
                (str(uuid4()), poison, TS),
            )
    _ingest(tmp_path, with_payload=False)

    class _Poisoned(_CountingIndex):
        def project(
            self, state: ProjectedFactState
        ) -> FactProjected | ProjectionFailed:
            if str(state.fact_id) == poison:
                return ProjectionFailed(code="index_refused")
            return super().project(state)

    index = _Poisoned()

    _run_loop_until(tmp_path, attic=None, index=index, until=(index,))

    assert index.calls == 1
    assert _depth(tmp_path, "projection_outbox") == 151


class _Waits:
    """Stands in for ``_IndexState.changed``, which the loop waits on for one
    interval: each wait advances a virtual clock by it and returns at once."""

    def __init__(self, interval: float, until: Callable[[], bool]) -> None:
        self.now = 0.0
        self.count = 0
        self._interval = interval
        self._until = until

    async def wait(self) -> None:
        if self._until():
            raise _Drained
        self.count += 1
        self.now += self._interval


class _Drained(Exception):
    pass


class _LimitedProvider(_CountingIndex):
    """Serves 60 requests in each minute of the virtual clock and refuses the
    rest; every request takes 0.2 s."""

    waits: _Waits

    def __init__(self) -> None:
        super().__init__()
        self.served: dict[int, int] = {}

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        self.calls += 1
        minute = int(self.waits.now // 60)
        self.waits.now += 0.2
        if self.served.get(minute, 0) >= 60:
            return ProjectionFailed("embedding_unavailable", "unreachable")
        self.served[minute] = self.served.get(minute, 0) + 1
        return FactProjected()


def _deliver_on_virtual_time(
    transactions: CatalogueTransactions, index: IndexAdapter, waits: _Waits
) -> None:
    state = runtime_delivery._IndexState(started=True)
    state.changed = cast(anyio.Event, waits)

    async def exercise() -> None:
        with pytest.raises(_Drained):
            await runtime_delivery._deliver(
                transactions,
                state,
                attic=None,
                index=index,
                interval_seconds=5.0,
                clock=lambda: NOW,
                chunk_size=1,
                repair_cap=0,
                uuid_factory=uuid4,
                metrics=None,
                logger=None,
                sample_held=None,
            )

    anyio.run(exercise)


def test_a_run_the_provider_cut_short_is_followed_by_the_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even when it delivered something first; the pass after the wait, with
    the provider serving again, goes straight on to the next."""
    reports = [
        DeliveryReport(delivered=60, failed=3, remaining=500, stopped=True),
        DeliveryReport(delivered=100, failed=0, remaining=400),
        DeliveryReport(delivered=100, failed=3, remaining=300),
        DeliveryReport(delivered=300, failed=0, remaining=0),
    ]
    waited_before: list[int] = []

    def fake_projection(*arguments: object, **keywords: object) -> DeliveryReport:
        waited_before.append(waits.count)
        return reports[len(waited_before) - 1]

    waits = _Waits(5.0, lambda: len(waited_before) == len(reports))
    monkeypatch.setattr(runtime_delivery, "deliver_projection_outbox", fake_projection)

    _deliver_on_virtual_time(
        cast(CatalogueTransactions, _RaisingTransactions()),
        cast(IndexAdapter, object()),
        waits,
    )

    assert waited_before == [0, 1, 1, 1]


@pytest.mark.postgres
def test_a_rate_limit_costs_few_refused_requests_and_no_time(tmp_path: Path) -> None:
    """200 rows at 60 a minute need four windows, so 180 s at least. At most
    one request is refused for each 5 s waited."""
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    ((fact,),) = catalogue_rows.rows(tmp_path, "SELECT fact_id FROM facts")
    with catalogue_rows.write(tmp_path) as connection:
        for _ in range(199):
            connection.execute(
                "INSERT INTO projection_outbox "
                "(work_id, kind, fact_id, mutation_id, created_at, attempts) "
                "VALUES (?, 'fact-rebuild', ?, NULL, ?, 0)",
                (str(uuid4()), fact, TS),
            )
    index = _LimitedProvider()
    waits = _Waits(5.0, lambda: _depth(tmp_path, "projection_outbox") == 0)
    index.waits = waits

    _deliver_on_virtual_time(_transactions(tmp_path), index, waits)

    refused = index.calls - 200
    assert refused <= waits.count
    assert index.calls < 250
    assert waits.now < 200


# --- startup repair after a host hard reset -----------------------------------


class _AuditingIndex(_CountingIndex):
    """Startup repair: a counting index that also audits coverage and takes the
    verification gate. By default it holds nothing, so every fact with no
    outbox row is owed. Each audit sets ``audited``; each projection records
    how many audits had already run. ``audit_failures`` makes that many
    leading audits raise, and ``audit_raises`` makes every audit raise.
    ``verified`` records each ``set_coverage_verified`` call as
    ``(verified, audits_so_far)``; ``verified_true`` is set on a True call."""

    def __init__(self, *, audit_raises: bool = False, audit_failures: int = 0) -> None:
        super().__init__()
        self.audit_raises = audit_raises
        self.audit_failures = audit_failures
        self.audits = 0
        self.audited = threading.Event()
        self.audits_at_projection: list[int] = []
        self.verified: list[tuple[bool, int]] = []
        self.verified_true = threading.Event()

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        self.audits_at_projection.append(self.audits)
        return super().project(state)

    def coverage_audit(self, partition_key: str) -> CoverageAudit:
        self.audits += 1
        self.audited.set()
        if self.audit_raises or self.audits <= self.audit_failures:
            raise RuntimeError("audit is unwell")
        return CoverageAudit(frozenset(), frozenset(), 0)

    def set_coverage_verified(self, verified: bool) -> None:
        self.verified.append((verified, self.audits))
        if verified:
            self.verified_true.set()


def _transactions(data_path: Path) -> CatalogueTransactions:
    return CatalogueTransactions(
        catalogue_store(data_path),
        writer_gate=threading.Lock(),
        clock=lambda: NOW,
        uuid_factory=uuid4,
    )


def _drain_all(data_path: Path) -> None:
    """Delivers every pending row, so the facts left behind have no row, as
    after a lost write whose outbox row was already deleted."""
    deliver_projection_outbox(
        _transactions(data_path), _CountingIndex(), clock=lambda: NOW, limit=1000
    )
    assert _depth(data_path, "projection_outbox") == 0


def _run_loop_with_repair(
    data_path: Path,
    index: _CountingIndex,
    *,
    repair_cap: int,
    until: tuple[threading.Event, ...],
    logger: SafeLogger | None = None,
) -> None:
    transactions = _transactions(data_path)

    async def exercise() -> None:
        async with anyio.create_task_group() as scope:
            scope.start_soon(
                lambda: run_delivery_loop(
                    transactions,
                    attic=None,
                    index=index,
                    interval_seconds=0.01,
                    clock=lambda: NOW,
                    repair_cap=repair_cap,
                    logger=logger,
                )
            )
            for event in until:
                await _await_event(event)
            await anyio.sleep(0.1)
            scope.cancel_scope.cancel()

    anyio.run(exercise)


@pytest.mark.postgres
def test_startup_repair_runs_once_before_the_first_drain(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    _drain_all(tmp_path)
    index = _AuditingIndex()

    _run_loop_with_repair(tmp_path, index, repair_cap=50, until=(index.verified_true,))

    assert index.audits == 1
    assert index.audits_at_projection == [1]
    assert index.calls == 1
    assert index.verified == [(True, 1)]
    assert _depth(tmp_path, "projection_outbox") == 0


@pytest.mark.postgres
def test_the_index_stays_unverified_until_the_repair_rows_drain(
    tmp_path: Path,
) -> None:
    """Graded memory recall does not read the
    outbox, so an enqueued repair is not yet coverage. Verification waits
    until the owed fact has actually projected and its row is gone."""
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    _drain_all(tmp_path)

    class _RefusesTwice(_AuditingIndex):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0
            self.succeeded = 0
            self.succeeded_at_verify: list[int] = []

        def project(
            self, state: ProjectedFactState
        ) -> FactProjected | ProjectionFailed:
            self.attempts += 1
            if self.attempts <= 2:
                return ProjectionFailed(code="index_refused")
            self.succeeded += 1
            return super().project(state)

        def set_coverage_verified(self, verified: bool) -> None:
            self.succeeded_at_verify.append(self.succeeded)
            super().set_coverage_verified(verified)

    index = _RefusesTwice()

    _run_loop_with_repair(tmp_path, index, repair_cap=50, until=(index.verified_true,))

    assert index.attempts == 3
    assert index.verified == [(True, 1)]
    assert index.succeeded_at_verify == [1]
    assert _depth(tmp_path, "projection_outbox") == 0


@pytest.mark.postgres
def test_a_fact_left_to_its_own_failing_row_keeps_the_index_unverified(
    tmp_path: Path,
) -> None:
    """The audit leaves a torn fact that already
    has a custody row to that row. Until that row delivers, the fact is
    still missing, so verification must wait on it as on a repair row."""
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    assert _depth(tmp_path, "projection_outbox") == 1

    class _RefusesTwice(_AuditingIndex):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0
            self.succeeded_at_verify: list[int] = []

        def project(
            self, state: ProjectedFactState
        ) -> FactProjected | ProjectionFailed:
            self.attempts += 1
            if self.attempts <= 2:
                return ProjectionFailed(code="index_refused")
            return super().project(state)

        def set_coverage_verified(self, verified: bool) -> None:
            self.succeeded_at_verify.append(max(0, self.attempts - 2))
            super().set_coverage_verified(verified)

    index = _RefusesTwice()

    _run_loop_with_repair(tmp_path, index, repair_cap=50, until=(index.verified_true,))

    assert index.attempts == 3
    assert index.verified == [(True, 1)]
    assert index.succeeded_at_verify == [1]
    assert _depth(tmp_path, "projection_outbox") == 0


@pytest.mark.postgres
def test_a_repair_over_the_loop_cap_enqueues_nothing_and_logs_it(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    _ingest(tmp_path, with_payload=False)
    assert _depth(tmp_path, "projection_outbox") == 2
    _drain_all(tmp_path)
    index = _AuditingIndex()
    stream = StringIO()

    _run_loop_with_repair(
        tmp_path,
        index,
        repair_cap=1,
        until=(index.audited,),
        logger=configure_logging(stream),
    )

    # Over the cap the index stays unverified, and the later passes in the
    # wait window do not audit again: the one audit is the whole repair.
    assert index.audits == 1
    assert index.verified == [(False, 1)]
    assert index.calls == 0
    assert _depth(tmp_path, "projection_outbox") == 0
    assert '"event": "projection_repair_over_cap"' in stream.getvalue()


@pytest.mark.postgres
def test_a_zero_cap_switches_startup_repair_off(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    _drain_all(tmp_path)
    index = _AuditingIndex()
    transactions = _transactions(tmp_path)

    async def exercise() -> None:
        with anyio.move_on_after(0.1):
            await run_delivery_loop(
                transactions,
                attic=None,
                index=index,
                interval_seconds=0.01,
                clock=lambda: NOW,
                repair_cap=0,
            )

    anyio.run(exercise)

    assert index.audits == 0
    assert index.verified == []
    assert index.calls == 0


@pytest.mark.postgres
def test_a_failing_repair_is_logged_and_the_loop_still_drains(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    index = _AuditingIndex(audit_raises=True)
    stream = StringIO()

    _run_loop_with_repair(
        tmp_path,
        index,
        repair_cap=50,
        until=(index.drained,),
        logger=configure_logging(stream),
    )

    # Every pass retries the audit, and none verifies the index.
    assert index.audits >= 1
    assert index.verified == []
    assert index.calls == 1
    assert _depth(tmp_path, "projection_outbox") == 0
    logged = stream.getvalue()
    assert '"event": "projection_repair_failed"' in logged
    assert '"exception_type": "RuntimeError"' in logged
    assert "audit is unwell" not in logged


@pytest.mark.postgres
def test_a_raising_audit_is_retried_on_the_next_pass_and_then_verifies(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    index = _AuditingIndex(audit_failures=1)
    stream = StringIO()

    _run_loop_with_repair(
        tmp_path,
        index,
        repair_cap=50,
        until=(index.verified_true,),
        logger=configure_logging(stream),
    )

    assert index.audits == 2
    assert index.verified == [(True, 2)]
    assert stream.getvalue().count('"event": "projection_repair_failed"') == 1


@pytest.mark.postgres
def test_an_index_without_an_audit_is_unaffected_by_startup_repair(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    index = _CountingIndex()
    stream = StringIO()

    _run_loop_with_repair(
        tmp_path,
        index,
        repair_cap=50,
        until=(index.drained,),
        logger=configure_logging(stream),
    )

    assert index.calls == 1
    assert _depth(tmp_path, "projection_outbox") == 0
    assert "projection_repair" not in stream.getvalue()


@pytest.mark.postgres
def test_the_composed_application_repairs_within_the_configured_cap(
    tmp_path: Path,
) -> None:
    """composition.py forwards ``delivery.repair_cap`` from configuration, so
    two targets under a cap of two are both re-projected by the lifespan."""
    config = _config(tmp_path, repair_cap=2)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    _ingest(tmp_path, with_payload=False)
    _drain_all(tmp_path)
    index = _AuditingIndex()
    application = _composed(config, index_adapter=index)

    async def exercise() -> None:
        async with LifespanManager(application):
            await _await_event(index.drained, 10.0)
            await anyio.to_thread.run_sync(_wait_for_drain, tmp_path)
            # Verification follows the drain check, after the outbox empties.
            await _await_event(index.verified_true, 10.0)

    asyncio.run(exercise())

    assert index.audits == 1
    assert index.verified == [(False, 0), (True, 1)]
    assert index.calls == 2


@pytest.mark.postgres
def test_the_composed_application_leaves_the_index_verified_when_repair_is_off(
    tmp_path: Path,
) -> None:
    """A zero cap means no startup audit, so composition never marks the
    index unverified: search keeps its default, with nothing to wait for."""
    config = _config(tmp_path, repair_cap=0)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    _ingest(tmp_path, with_payload=False)
    _drain_all(tmp_path)
    index = _AuditingIndex()
    application = _composed(config, index_adapter=index)

    async def exercise() -> None:
        async with LifespanManager(application):
            await anyio.sleep(0.1)

    asyncio.run(exercise())

    assert index.audits == 0
    assert index.verified == []


@pytest.mark.postgres
def test_the_composed_application_refuses_a_repair_above_the_configured_cap(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path, repair_cap=1)
    _seed_instance(config)
    _ingest(tmp_path, with_payload=False)
    _ingest(tmp_path, with_payload=False)
    _drain_all(tmp_path)
    index = _AuditingIndex()
    application = _composed(config, index_adapter=index)

    async def exercise() -> None:
        async with LifespanManager(application):
            await _await_event(index.audited, 10.0)
            await anyio.sleep(0.1)

    asyncio.run(exercise())

    assert index.audits == 1
    assert index.verified == [(False, 0), (False, 1)]
    assert index.calls == 0
    assert _depth(tmp_path, "projection_outbox") == 0
