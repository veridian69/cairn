"""Projection delivery (P-40): drains ``projection_outbox`` into the
retrieval index with durable, at-least-once retry.

``cairn.evidence.delivery``'s clauses, restated for this queue, because
I-78 makes them the same contract: a library function only, under the
single-consumer outbox rule (I-25, I-68, I-78); its own dedicated
non-reentrant gate, held for the whole run and deliberately *not* the
catalogue writer gate, which ``execute_compound`` takes itself; each
attempt calls the index outside any catalogue transaction and records the
outcome through a separate short confirming transaction, conditioned on
the ``(work_id, attempts)`` pair observed when the row was read.

Two things differ from the evidence queue, both from I-78:

*Ordering is by ``sequence``*, instead of ``created_at``. That is the whole reason the column exists: two
rows written in one transaction share a timestamp, so ``created_at``
alone leaves their order undefined. A caller that passes a
``DeliveryPosition`` rotates: each run starts after the last row the
previous one attempted and wraps to the head (I-78 as amended), so rows
that keep failing cannot starve newer ones.

*Rows are content-free* (I-68), so the batch reads the fact's **current**
catalogue state in the same short transaction that fetches the row, and
projects that. A fact invalidated between enqueue and delivery therefore
projects as invalidated, and all four work kinds — ingested, promoted,
invalidated, rebuild — are one ``project`` call, because what is
delivered is state rather than an event. An invalidated fact is still projected, never
deleted (P-38): I-81 must find it for an ``as_of`` before its
invalidation, and visibility is reconciliation's decision.

Delivery is operational work: it appends no audit events and emits only
safe logs and metrics. Scope paths never reach either (I-32) — the
partition encoding travels to the adapter and no further.
"""

import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from cairn.catalogue.audit import (
    AuditValueError,
    Classification,
    ScopeSegment,
    TrustClass,
)
from cairn.catalogue.errors import CatalogueStorageError
from cairn.catalogue.timestamps import canonical_timestamp, parse_timestamp
from cairn.catalogue.transactions import CatalogueTransactions, CompoundTransaction
from cairn.operations.metrics import Metrics, OutboxQueue
from cairn.projection.adapter import (
    FactProjected,
    IndexAdapter,
    ProjectedFactState,
    ProjectionFailed,
)
from cairn.projection.partition import canonical_partition
from cairn.runtime.logging import (
    LogEvent,
    SafeLogger,
    is_safe_outbox_identity,
)

_INDEX_UNAVAILABLE = "index_unavailable"
_INDEX_REFUSED = "index_refused"
# ck_projection_outbox_last_failure_code: an adapter's own
# ProjectionFailed.code is caller data until it has passed this, and a code
# the CHECK rejects would abort the confirming transaction — losing the
# retry record over a badly behaved adapter.
_SAFE_FAILURE_CODE = re.compile(r"[a-z][a-z0-9_]{0,61}[a-z0-9]\Z|[a-z]\Z")

# The embedder's codes for a provider that did not serve the request: no usable
# answer, a refused key or a refused certificate. The failure's ``fault`` says
# whether nothing gets through for now, which ends the run at once, or this
# request was refused for its content, which says nothing about the next one.
# Without it (a 500, a timeout, the key, another model or malformed vectors) a
# run ends only after several of them.
_PROVIDER_CODES = frozenset(
    {
        "embedding_unavailable",
        "embedding_invalid",
        "embedding_key_refused",
        "embedding_tls_refused",
    }
)
_PROVIDER_FAILURES_TO_STOP = 3

# Process-local, non-reentrant, and distinct from the evidence queue's
# gate: the two queues drain independently, and one blocking the other
# would make a stalled index delay evidence custody it has no part in.
_DELIVERY_GATE = threading.Lock()


@dataclass(frozen=True, slots=True)
class DeliveryReport:
    """``stopped`` says that the embedding provider stopped serving during
    the run, so that the caller waits before the next one."""

    delivered: int
    failed: int
    remaining: int
    stopped: bool = False


@dataclass(slots=True)
class DeliveryPosition:
    """Where the next run starts reading: after this ``sequence``, zero for
    the head. Held in memory by the delivery loop and changed only under the
    delivery gate; losing it at a restart only starts again at the head."""

    sequence: int = 0


@dataclass(slots=True)
class _ProviderFailures:
    """Counts the provider's failures since the last projected fact. Once
    they reach the limit the run is ``stopped``; one that says that nothing gets
    through is enough. A fact that fails for a reason of its own neither counts
    nor clears the count: it says nothing about the provider."""

    count: int = 0
    stopped: bool = False

    def note(self, result: object) -> None:
        if isinstance(result, FactProjected):
            self.count = 0
        elif (
            isinstance(result, ProjectionFailed)
            and result.code in _PROVIDER_CODES
            and result.fault != "content"
        ):
            self.count += 1
            self.stopped = (
                result.fault == "unreachable"
                or self.count >= _PROVIDER_FAILURES_TO_STOP
            )


def _record_outcome(
    transactions: CatalogueTransactions,
    work_id: UUID,
    attempts: int,
    clock: Callable[[], datetime],
    result: object,
) -> tuple[int, int]:
    """The single place a projection outcome becomes a confirm: anything
    that is not an explicit ``FactProjected`` or ``ProjectionFailed`` —
    including an exception's sentinel — records as ``index_unavailable``
    (fail-closed)."""
    if isinstance(result, FactProjected):
        if _confirm_delivered(transactions, work_id, attempts):
            return (1, 0)
        return (0, 0)
    failure_code = (
        _safe_failure_code(result)
        if isinstance(result, ProjectionFailed)
        else _INDEX_UNAVAILABLE
    )
    if _confirm_failure(transactions, work_id, attempts, clock, failure_code):
        return (0, 1)
    return (0, 0)


def deliver_projection_outbox(
    transactions: CatalogueTransactions,
    index: IndexAdapter,
    *,
    clock: Callable[[], datetime],
    limit: int = 100,
    metrics: Metrics | None = None,
    logger: SafeLogger | None = None,
    position: DeliveryPosition | None = None,
) -> DeliveryReport:
    """Attempt at most ``limit`` rows once each. With no ``position`` the
    run starts at the head.

    The run ends early when the provider limits the rate or cannot be reached,
    and at the third other provider failure with no fact projected in between,
    because the rest would most likely fail too and each request may cost
    money. A request refused for its content does not count. The next run goes
    on after the last row attempted."""
    with _DELIVERY_GATE:
        after = position.sequence if position is not None else 0
        raw_batch, sequences, next_after = transactions.execute_compound(
            lambda tx: _fetch_batch(tx, limit, after)
        )
        batch, unreadable_work_ids = _parse_batch(raw_batch)
        for raw_work_id in unreadable_work_ids:
            _emit_unreadable_row(logger, raw_work_id)

        delivered = 0
        failed = 0
        provider = _ProviderFailures()
        last_attempted: UUID | None = None
        for work_id, attempts, state in batch:
            try:
                result: object = index.project(state)
            except Exception:
                result = None
            provider.note(result)
            d, f = _record_outcome(transactions, work_id, attempts, clock, result)
            delivered += d
            failed += f
            last_attempted = work_id
            if provider.stopped:
                break

        # Only now: a run the catalogue interrupted starts again where it did.
        if position is not None:
            if provider.stopped and last_attempted != batch[-1][0]:
                next_after = sequences.get(str(last_attempted), next_after)
            position.sequence = next_after

        remaining, oldest_created_at = transactions.execute_compound(_remaining_state)

    report = DeliveryReport(
        delivered=delivered,
        failed=failed,
        remaining=remaining,
        stopped=provider.stopped,
    )
    if metrics is not None:
        # As in the evidence deliverer: durable work has already committed,
        # so an unreadable created_at costs the run its age gauge, never its
        # report. Depth is exact regardless — COUNT(*) parses nothing.
        try:
            oldest_age_seconds = _oldest_age_seconds(oldest_created_at, clock())
        except CatalogueStorageError:
            _emit_unreadable_age(logger)
        else:
            metrics.set_outbox_state(
                OutboxQueue.PROJECTION,
                depth=remaining,
                oldest_age_seconds=oldest_age_seconds,
            )
    if logger is not None:
        logger.emit(
            LogEvent.PROJECTION_DELIVERY_COMPLETED,
            transport=None,
            delivered=report.delivered,
            failed=report.failed,
            remaining=report.remaining,
        )
    return report


def _fetch_batch(
    tx: CompoundTransaction, limit: int, after: int
) -> tuple[tuple[tuple[object, ...], ...], dict[object, int], int]:
    """The rows after ``after`` and, where they leave room, the rows from
    the head up to it; each row's ``sequence`` by its stored ``work_id``; and
    the position the next run starts from, unless it ends early. A batch
    short of ``limit`` is the whole queue, so the next run starts at the
    head. Both reads share one transaction, so rows of one fact carry one
    state wherever the wrap falls."""
    rows = _fetch_after(tx, after, limit)
    if after and len(rows) < limit:
        head = _fetch_after(tx, 0, limit - len(rows))
        rows += tuple(row for row in head if cast(int, row[0]) <= after)
    next_after = cast(int, rows[-1][0]) if rows and len(rows) >= limit else 0
    sequences = {row[1]: cast(int, row[0]) for row in rows}
    return tuple(row[1:] for row in rows), sequences, next_after


def _fetch_after(
    tx: CompoundTransaction, after: int, limit: int
) -> tuple[tuple[object, ...], ...]:
    """One query takes the row and the fact's current state together, in
    the same short transaction, so what is projected is what the catalogue
    holds now (I-68) rather than what it held at enqueue.

    ``fk_projection_outbox_fact`` makes the join total, so a missing fact
    is unreachable and no rule is invented for it. The ``LEFT JOIN`` onto
    ``fact_invalidations`` is what carries P-38's invalidation state.

    The body is read as octets, so that a damaged one makes its own row
    unreadable to ``_parse_batch`` and fails no other.

    Ordering is ``sequence`` (I-78). Every stored column read here is
    shape-CHECKed only, so ``_parse_batch`` guards the meaning — the same
    gap ``cairn.evidence.delivery`` documents at length.
    """
    return tx.query(
        "SELECT p.sequence, p.work_id, p.attempts, f.fact_id, f.realm_id, "
        "f.scope_segments, cairn.octets(f.body), f.classification, f.trust, f.recorded_at, f.valid_from, "
        "f.valid_to, i.invalidated_at "
        "FROM projection_outbox p "
        "JOIN facts f ON f.fact_id = p.fact_id "
        "LEFT JOIN fact_invalidations i ON i.fact_id = f.fact_id "
        "WHERE p.sequence > ? ORDER BY p.sequence ASC LIMIT ?",
        (after, limit),
    )


def _parse_batch(
    raw_batch: tuple[tuple[object, ...], ...],
) -> tuple[
    tuple[tuple[UUID, int, ProjectedFactState], ...],
    tuple[str | None, ...],
]:
    """Splits the batch into rows whose stored values all parse and the
    raw ``work_id`` of every row that does not — or ``None`` where even
    that is unsafe to log.

    A row in the unreadable group is never handed to the index: there is
    no trustworthy state to project. It is neither delivered nor failed,
    stays in the outbox, and is counted by the next ``_remaining_state``,
    exactly as its evidence-queue counterpart is. Rotation passes it as it
    passes a failing row.
    """
    parsed: list[tuple[UUID, int, ProjectedFactState]] = []
    unreadable: list[str | None] = []
    for row in raw_batch:
        raw_work_id = row[0]
        try:
            parsed.append(_parse_row(row))
        except (ValueError, TypeError, AuditValueError, CatalogueStorageError):
            safe = (
                raw_work_id
                if type(raw_work_id) is str and is_safe_outbox_identity(raw_work_id)
                else None
            )
            unreadable.append(safe)
    return tuple(parsed), tuple(unreadable)


def _parse_row(row: tuple[object, ...]) -> tuple[UUID, int, ProjectedFactState]:
    (
        work_id,
        attempts,
        fact_id,
        realm_id,
        scope_segments,
        body,
        classification,
        trust,
        recorded_at,
        valid_from,
        valid_to,
        invalidated_at,
    ) = row
    if type(attempts) is not int or type(body) is not bytes:
        raise TypeError("projection row carries mistyped body octets or attempts")
    if type(realm_id) is not str or type(scope_segments) is not str:
        raise TypeError("projection row carries a non-textual scope")
    if type(classification) is not str or type(trust) is not str:
        raise TypeError("projection row carries a non-textual trust or class")
    return (
        UUID(cast(str, work_id)),
        attempts,
        ProjectedFactState(
            fact_id=UUID(cast(str, fact_id)),
            # The stored column *is* the canonical JSON — every writer goes
            # through the authority module's single encoder — so the
            # partition encoding is assembled from it directly rather than
            # re-serialised from parsed segments, which could differ if the
            # two encoders ever drifted.
            partition_key=canonical_partition(realm_id, scope_segments),
            body=body.decode("utf-8"),
            realm_id=realm_id,
            segments=_stored_segments(scope_segments),
            classification=Classification(classification),
            trust=TrustClass(trust),
            recorded_at=parse_timestamp(cast(str, recorded_at)),
            valid_from=_optional_timestamp(valid_from),
            valid_to=_optional_timestamp(valid_to),
            invalidated_at=_optional_timestamp(invalidated_at),
        ),
    )


def _stored_segments(value: str) -> tuple[ScopeSegment, ...]:
    """Mirrors ``cairn.evidence.reconciliation._stored_segments``: the
    schema pins minified-JSON-array shape and nothing about each element,
    so ``[{"kind": 7, "id": 1}]`` is a legal row whose construction must
    fail as a typed ``AuditValueError`` rather than a bare ``TypeError``
    escaping from ``re``."""
    documents = json.loads(value)
    if type(documents) is not list:
        raise AuditValueError("invalid_scope")
    segments: list[ScopeSegment] = []
    for document in documents:
        if type(document) is not dict or set(document) != {"kind", "id"}:
            raise AuditValueError("invalid_scope")
        segments.append(ScopeSegment(kind=document["kind"], identifier=document["id"]))
    return tuple(segments)


def _optional_timestamp(value: object) -> datetime | None:
    if value is None:
        return None
    if type(value) is not str:
        raise TypeError("timestamp column is not textual")
    return parse_timestamp(value)


def _safe_failure_code(result: ProjectionFailed) -> str:
    code = result.code
    if type(code) is not str or _SAFE_FAILURE_CODE.fullmatch(code) is None:
        # The adapter refused, which is real and must be recorded; only its
        # spelling is untrustworthy, so the refusal is kept under this
        # module's own code rather than discarded.
        return _INDEX_REFUSED
    return code


def _emit_unreadable_row(logger: SafeLogger | None, work_id: str | None) -> None:
    if logger is not None:
        logger.emit(
            LogEvent.PROJECTION_OUTBOX_ROW_UNREADABLE, work_id=work_id, transport=None
        )


def _emit_unreadable_age(logger: SafeLogger | None) -> None:
    if logger is not None:
        logger.emit(LogEvent.PROJECTION_OUTBOX_AGE_UNREADABLE, transport=None)


def _remaining_state(tx: CompoundTransaction) -> tuple[int, str | None]:
    rows = tx.query("SELECT COUNT(*), MIN(created_at) FROM projection_outbox")
    return cast(tuple[int, str | None], rows[0])


def _oldest_age_seconds(oldest_created_at: str | None, now: datetime) -> float:
    if oldest_created_at is None:
        return 0.0
    # Clamped for the reason the evidence deliverer documents: a clock that
    # stepped backwards between the write and this read is ordinary
    # operational reality, and a negative age would cost the run its report.
    return max(0.0, (now - parse_timestamp(oldest_created_at)).total_seconds())


def _confirm_delivered(
    transactions: CatalogueTransactions, work_id: UUID, attempts: int
) -> bool:
    def work(tx: CompoundTransaction) -> bool:
        rows = tx.query(
            "DELETE FROM projection_outbox WHERE work_id = ? AND attempts = ? "
            "RETURNING work_id",
            (str(work_id), attempts),
        )
        return len(rows) == 1

    return transactions.execute_compound(work)


def _confirm_failure(
    transactions: CatalogueTransactions,
    work_id: UUID,
    attempts: int,
    clock: Callable[[], datetime],
    failure_code: str,
) -> bool:
    def work(tx: CompoundTransaction) -> bool:
        rows = tx.query(
            "UPDATE projection_outbox SET attempts = attempts + 1, "
            "last_attempt_at = ?, last_failure_code = ? "
            "WHERE work_id = ? AND attempts = ? RETURNING work_id",
            (canonical_timestamp(clock()), failure_code, str(work_id), attempts),
        )
        return len(rows) == 1

    return transactions.execute_compound(work)
