"""The I-25 background delivery loop (P-41).

One asynchronous task, started by the lifespan after startup verification
and cancelled at shutdown, draining both outboxes — evidence first, then
projection — every ``delivery.interval_seconds``, with PostgreSQL's Attic
search repair between the two. Slices 4 and 5 built the
deliverers and deferred the loop that calls them; this is that loop, and
nothing else. All delivery semantics stay in the two library functions,
which own their own non-reentrant gates.

Three properties this module exists to hold:

**A drain never kills the server.** Each pass is wrapped: a deliverer that
raises is logged safely and the loop sleeps and tries again. Delivery is
best-effort catch-up over durable rows, so the correct response to an
adapter outage is to retry later, not to take down an instance that is
still serving reads and accepting custody.

**Delivery runs off the event loop.** Both deliverers are synchronous and
take the writer gate, so they run under ``anyio.to_thread`` exactly as the
request write paths do (P-29). The shared ``CatalogueTransactions`` means
the loop's confirming writes queue on the same inner gate as everything
else rather than racing it.

**Shutdown is cancellation between passes, not mid-transaction.** Cancelling
the task scope interrupts the sleep; a pass already running in a worker
thread is not interrupted, because ``anyio.to_thread.run_sync`` without
cancellation support lets the thread finish. So the active confirming
transaction commits or rolls back on its own terms and undelivered rows stay
durable, which is what I-25 requires.

Readiness is deliberately unaffected by outbox depth: the ingest
acknowledgement proved custody, and searchability is a later, separate
promise. An instance with a deep outbox is behind, not unhealthy — and
I-83 already tells a *reader* when that lag would affect its answer.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from functools import partial
from uuid import UUID, uuid4

import anyio

from cairn.catalogue.transactions import CatalogueTransactions
from cairn.evidence.adapter import AtticAdapter, SearchRepairing
from cairn.evidence.delivery import deliver_evidence_outbox
from cairn.operations.metrics import Metrics
from cairn.projection.adapter import IndexAdapter
from cairn.projection.delivery import DeliveryPosition, deliver_projection_outbox
from cairn.projection.repair import coverage_auditor, repair_index, rows_remain
from cairn.runtime.logging import LogEvent, SafeLogger


class IndexStartup(Enum):
    """What a retried index start tells the loop: started, retry, refused
    for good, or started with projection held (the start found embedding
    drift, which serves search by words and keeps the outbox's rows)."""

    READY = auto()
    RETRY = auto()
    REFUSED = auto()
    HELD = auto()


INDEX_START_RETRY_SECONDS = 1.0
INDEX_START_RETRY_MAX_SECONDS = 30.0


class IndexCheck(Enum):
    """What a periodic index check tells the loop: hold projection (the
    index has refused, as on embedding drift), serve it, or serve it and
    check again soon (the provider did not answer the check, or a mismatch
    awaits its confirming round)."""

    HOLD = auto()
    SERVE = auto()
    RECHECK = auto()


# The embedding drift check's cadence, from the index's start (the start has
# just checked), and the sooner one after an unanswered check or while a
# mismatch awaits confirmation.
INDEX_CHECK_SECONDS = 3600.0
INDEX_CHECK_RETRY_SECONDS = 60.0
# The index watcher's sleep, a test seam for its cadence.
_watch_sleep = anyio.sleep


@dataclass
class _IndexState:
    """What the index watcher has found, read by the delivery loop."""

    started: bool
    refused: bool = False
    held: bool = False
    changed: anyio.Event = field(default_factory=anyio.Event)

    def update(self, **values: bool) -> None:
        for name, value in values.items():
            setattr(self, name, value)
        self.changed.set()
        self.changed = anyio.Event()


async def run_delivery_loop(
    transactions: CatalogueTransactions,
    *,
    attic: AtticAdapter | None,
    index: IndexAdapter | None,
    interval_seconds: float,
    clock: Callable[[], datetime],
    chunk_size: int = 1,
    repair_cap: int = 0,
    uuid_factory: Callable[[], UUID] = uuid4,
    metrics: Metrics | None = None,
    logger: SafeLogger | None = None,
    retry_index: Callable[[], Awaitable[IndexStartup]] | None = None,
    check_index: Callable[[], Awaitable[IndexCheck]] | None = None,
    sample_held: Callable[[], None] | None = None,
    held: bool = False,
) -> None:
    """Drain both outboxes forever, one pass per interval.

    ``attic`` and ``index`` are ``None`` when their subsystem is disabled,
    and that queue is simply not drained — mirroring how absence, not a
    null object, represents a disabled adapter everywhere else (P-14). With
    the index disabled no projection rows are written either (P-39), so the
    skipped queue stays empty rather than growing unattended.

    The index's provider calls run in a watcher task beside the loop, never
    on its path, so a slow provider delays neither queue's draining. When
    ``retry_index`` is set, the watcher retries the start, with backoff,
    and projection waits until it passes; a permanent refusal stops it.
    When ``check_index`` is set, the watcher calls it every
    ``INDEX_CHECK_SECONDS`` once the index has started (sooner after
    ``RECHECK``), and projection is held while it says ``HOLD`` (embedding
    drift): the outbox keeps the rows, nothing is projected into a space
    whose provider has changed, and ``sample_held`` keeps the projection
    backlog's gauges current. ``held`` starts the loop so, for a start that
    found drift; a retried start that finds it answers ``HELD``.

    Returns only by cancellation. With both adapters absent it still runs,
    sleeping: the caller's lifecycle is simpler for the task always
    existing, and an idle loop costs one sleeping task.

    P-86 measured the interval as a trough: at chunk 100 the corpus spent
    minutes asleep between passes that each had a full queue waiting. A
    pass that delivered something with rows still remaining therefore
    rolls straight into the next pass; the interval paces only an idle
    queue — or a stalled one, because remaining rows with *nothing*
    delivered is an adapter outage, and continuing immediately would
    hammer a dead adapter in a hot loop. A projection run that the
    embedding provider cut short counts as stalled whatever it delivered
    first: a rate limit lets a few requests through and refuses the rest. A
    change the watcher finds ends the wait at once.

    I-99: an index that can audit its own coverage gets one
    targeted repair of at most ``repair_cap`` facts before the first
    drain, so a graph torn by a host hard reset heals without an operator.
    It runs here, not beside the loop, because this task is the graph's
    only writer. The caller has already marked the index unverified, so
    semantic search fails closed until the audit completes and no fact it
    found torn or absent has an outbox row left, whichever row repairs it:
    graded memory recall does not read the outbox, so a queued repair is
    not yet coverage. Over the cap the index stays unverified until an
    operator repairs and restarts. An audit that raises is logged and
    retried before each later pass, so an index unreachable at boot does
    not stay unverified once it returns.
    """
    state = _IndexState(started=retry_index is None, held=held)
    async with anyio.create_task_group() as group:
        if index is not None and (retry_index or check_index) is not None:
            group.start_soon(_watch_index, state, retry_index, check_index)
        await _deliver(
            transactions,
            state,
            attic=attic,
            index=index,
            interval_seconds=interval_seconds,
            clock=clock,
            chunk_size=chunk_size,
            repair_cap=repair_cap,
            uuid_factory=uuid_factory,
            metrics=metrics,
            logger=logger,
            sample_held=sample_held,
        )


async def _watch_index(
    state: _IndexState,
    retry_index: Callable[[], Awaitable[IndexStartup]] | None,
    check_index: Callable[[], Awaitable[IndexCheck]] | None,
) -> None:
    """The start's retries, then the periodic checks, off the drain path."""
    if retry_index is not None:
        delay = INDEX_START_RETRY_SECONDS
        while True:
            await _watch_sleep(delay)
            startup = await retry_index()
            if startup is IndexStartup.RETRY:
                delay = min(delay * 2, INDEX_START_RETRY_MAX_SECONDS)
                continue
            if startup is IndexStartup.REFUSED:
                state.update(refused=True)
                return
            state.update(started=True, held=startup is IndexStartup.HELD)
            break
    if check_index is None:
        return
    delay = INDEX_CHECK_SECONDS
    while True:
        await _watch_sleep(delay)
        verdict = await check_index()
        if verdict is IndexCheck.HOLD:
            state.update(held=True)
        elif state.held:
            state.update(held=False)
        recheck = verdict is IndexCheck.RECHECK
        delay = INDEX_CHECK_RETRY_SECONDS if recheck else INDEX_CHECK_SECONDS


async def _deliver(
    transactions: CatalogueTransactions,
    state: _IndexState,
    *,
    attic: AtticAdapter | None,
    index: IndexAdapter | None,
    interval_seconds: float,
    clock: Callable[[], datetime],
    chunk_size: int,
    repair_cap: int,
    uuid_factory: Callable[[], UUID],
    metrics: Metrics | None,
    logger: SafeLogger | None,
    sample_held: Callable[[], None] | None,
) -> None:
    auditor = coverage_auditor(index) if index is not None else None
    audited = auditor is None or repair_cap <= 0
    affected: frozenset[str] | None = None
    position = DeliveryPosition()
    while True:
        changed = state.changed
        if state.refused:
            index = None
            auditor = None
        if state.started and not audited and auditor is not None:
            report = await _guarded(
                partial(
                    repair_index,
                    transactions,
                    auditor,
                    uuid_factory=uuid_factory,
                    cap=repair_cap,
                    logger=logger,
                ),
                LogEvent.PROJECTION_REPAIR_FAILED,
                logger,
            )
            if report is not None:
                audited = True
                if report.over_cap:
                    auditor.set_coverage_verified(False)
                else:
                    affected = report.affected
        projecting = state.started and not state.held
        delivered, remaining = await _drain_once(
            transactions,
            attic=attic,
            index=index if projecting else None,
            clock=clock,
            chunk_size=chunk_size,
            metrics=metrics,
            logger=logger,
            position=position,
        )
        if state.held and index is not None and sample_held is not None:
            await _guarded(sample_held, LogEvent.PROJECTION_DELIVERY_FAILED, logger)
        if affected is not None and auditor is not None:
            owing = await _guarded(
                partial(rows_remain, transactions, affected),
                LogEvent.PROJECTION_REPAIR_FAILED,
                logger,
            )
            if owing is False:
                affected = None
                auditor.set_coverage_verified(True)
        if delivered > 0 and remaining > 0:
            continue
        with anyio.move_on_after(interval_seconds):
            await changed.wait()


async def _drain_once(
    transactions: CatalogueTransactions,
    *,
    attic: AtticAdapter | None,
    index: IndexAdapter | None,
    clock: Callable[[], datetime],
    chunk_size: int = 1,
    metrics: Metrics | None,
    logger: SafeLogger | None,
    position: DeliveryPosition | None = None,
) -> tuple[int, int]:
    """One pass over both queues. Evidence first: exact evidence is custody
    the catalogue has already promised, where a projection row only affects
    searchability, so the queue whose lag is more consequential drains
    first when a pass is cut short by cancellation.

    Between the two, an Attic that builds its search rows after custody
    (``SearchRepairing``, PostgreSQL's) runs one repair pass, so that it
    sees what this pass delivered (design note 5, decision 3). It takes no
    delivery gate, and its ``(indexed, due)`` count as delivered and
    remaining (decision 11).

    Returns the pass's total ``(delivered, remaining)`` across both queues
    so the loop can pace itself; a drain that raised, or a projection run
    that ended early because the embedding provider stopped serving,
    contributes nothing to either, which reads as a stall and keeps the
    interval in force.
    ``position`` is where projection resumes (I-78 as amended).
    """
    delivered = 0
    remaining = 0
    if attic is not None:
        evidence_report = await _guarded(
            lambda: deliver_evidence_outbox(
                transactions,
                attic,
                clock=clock,
                metrics=metrics,
                logger=logger,
            ),
            LogEvent.EVIDENCE_DELIVERY_FAILED,
            logger,
        )
        if evidence_report is not None:
            delivered += evidence_report.delivered
            remaining += evidence_report.remaining
    if isinstance(attic, SearchRepairing):
        repair = await _guarded(
            partial(attic.repair_search, logger=logger),
            LogEvent.EVIDENCE_SEARCH_REPAIR_FAILED,
            logger,
        )
        if repair is not None:
            delivered += repair[0]
            remaining += repair[1]
    if index is not None:
        projection_report = await _guarded(
            lambda: deliver_projection_outbox(
                transactions,
                index,
                clock=clock,
                # ``chunk_size`` is only a read size, and at least 100.
                limit=max(100, chunk_size),
                metrics=metrics,
                logger=logger,
                position=position,
            ),
            LogEvent.PROJECTION_DELIVERY_FAILED,
            logger,
        )
        if projection_report is not None and not projection_report.stopped:
            delivered += projection_report.delivered
            remaining += projection_report.remaining
    return delivered, remaining


async def _guarded[ReportT](
    drain: Callable[[], ReportT],
    event: LogEvent,
    logger: SafeLogger | None,
) -> ReportT | None:
    """Run one drain on a worker thread; log and swallow anything it raises.
    Returns the drain's report, or ``None`` when it raised.

    The catch is deliberately broad and deliberately not a bug-hider: the
    deliverers already convert every *expected* adapter failure into a
    recorded retryable attempt, so anything reaching here is unexpected —
    a defect, a corrupt row past its CHECK, an adapter breaking its
    contract. None of those is a reason to stop serving, and all of them
    are reasons an operator should see an event. ``exception_type`` is the
    class name only: I-32 forbids the message, which may carry scope paths
    or fact content.

    ``BaseException`` is not caught, so cancellation propagates and
    shutdown still works.
    """
    try:
        return await anyio.to_thread.run_sync(drain)
    except Exception as error:
        if logger is not None:
            logger.emit(event, exception_type=type(error).__name__, transport=None)
        return None
