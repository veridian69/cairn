"""Evidence delivery (P-15): drains ``evidence_outbox`` into the Attic with
durable, at-least-once retry. The delivery loop (``runtime.delivery``) calls
it; it appends no audit events and emits only safe logs and metrics.

Outbox delivery is single-consumer: across processes by
the ownership the caller holds, in-process by the dedicated non-reentrant
delivery gate below, held for the whole run. The gate is not the catalogue
writer gate: a run that held that across Attic I/O would block mutations,
and ``execute_compound`` takes the writer gate itself, so a run already
holding it would deadlock. A batch is read oldest first with no identity
filter, so a row whose ``work_id`` or ``evidence_id`` is schema-legal but
does not parse as a UUID is reachable; it is never handed to the Attic,
counts as neither delivered nor failed, and is logged by its raw work id
where that is safe (``_parse_identities``). The run ends
with one fresh count for the report and the queue gauge.

The payload table is in the catalogue. The transaction for each row
re-reads the row, counts the
outbox entries for its evidence identity, validates the bytes against the
record, stores them with ``attic.store_in`` and deletes the entry with a
DELETE that itself requires the stored copy, all under the full predicate
``(work_id, evidence_id, attempts)``. A refused record or a duplicate is
recorded as ``attic_corruption`` in that transaction instead, before the
adapter is called. Every other failure is classified by one fixed
precedence (``_classify``): fencing raises; contention, an unknown commit,
a cleanup failure, an admission failure and any error once the work has
returned stop the batch with no retry record; a stale row is skipped; a
known abort is recorded once, in a transaction of its own
(``_record_retry``); anything else propagates for the loop to log. A
stopped batch still returns its report.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from cairn.catalogue.errors import CatalogueStorageError
from cairn.catalogue.store import StoreContention, StoreError, StoreFenced
from cairn.catalogue.timestamps import canonical_timestamp, parse_timestamp
from cairn.catalogue.transactions import (
    CatalogueTransactionError,
    CatalogueTransactions,
    CompoundTransaction,
)
from cairn.evidence.adapter import (
    AtticAdapter,
    PayloadCorrupt,
    PayloadStored,
    TransactionalAttic,
)
from cairn.evidence.attic_common import AtticStorageError
from cairn.evidence.pg_attic import record_digest
from cairn.operations.metrics import Metrics, OutboxQueue
from cairn.runtime.logging import LogEvent, SafeLogger, is_safe_outbox_identity

_ATTIC_UNAVAILABLE = "attic_unavailable"
_ATTIC_CORRUPTION = "attic_corruption"

# Process-local, non-reentrant: P-15 requires a dedicated delivery gate, held
# for the whole run, distinct from the catalogue writer gate (see module
# docstring for why re-entrancy or gate-sharing would each be wrong here).
_DELIVERY_GATE = threading.Lock()


@dataclass(frozen=True, slots=True)
class DeliveryReport:
    delivered: int
    failed: int
    remaining: int


def deliver_evidence_outbox(
    transactions: CatalogueTransactions,
    attic: AtticAdapter,
    *,
    clock: Callable[[], datetime],
    limit: int = 100,
    metrics: Metrics | None = None,
    logger: SafeLogger | None = None,
) -> DeliveryReport:
    with _DELIVERY_GATE:
        if not isinstance(attic, TransactionalAttic):
            raise AtticStorageError("attic_not_transactional")
        delivered, failed = _deliver_batch(
            transactions, attic, clock=clock, limit=limit, logger=logger
        )

        # One query serves both the report and the gauge: remaining is a
        # fresh COUNT(*) so the two can never disagree, and a row retained
        # by a failed delivery (fail-closed above) is exactly as reachable
        # here as one still awaiting its first attempt — a retained failure
        # must still count toward depth and still contribute its
        # created_at, or the gauge would under-report the backlog an
        # operator most needs to see.
        remaining, oldest_created_at = transactions.execute_compound(_remaining_state)

    report = DeliveryReport(delivered=delivered, failed=failed, remaining=remaining)
    if metrics is not None:
        # By this point real durable work has already committed — deletes
        # for delivered rows, retry-state updates for failed ones — so a
        # corrupt created_at (the same shape-only-CHECK gap _remaining_state
        # documents) must not cost the caller the report or its completion
        # log: that would discard a mostly-successful run's summary over
        # corruption that can only affect the aggregate age, never a
        # delivery decision already made. Depth is still accurate (COUNT(*)
        # doesn't parse anything) and is not withheld; age is left alone
        # rather than substituted with 0, which the plan reserves to mean
        # "empty queue", a different state to "unreadable".
        try:
            oldest_age_seconds = _oldest_age_seconds(oldest_created_at, clock())
        except CatalogueStorageError:
            _emit_unreadable_age(logger)
        else:
            metrics.set_outbox_state(
                OutboxQueue.EVIDENCE,
                depth=remaining,
                oldest_age_seconds=oldest_age_seconds,
            )
    if logger is not None:
        logger.emit(
            LogEvent.EVIDENCE_DELIVERY_COMPLETED,
            transport=None,
            delivered=report.delivered,
            failed=report.failed,
            remaining=report.remaining,
        )
    return report


class _Stale(Exception):
    """The row is not the one the batch read, or a conditional statement
    under the full predicate matched nothing: another deliverer acted."""


class _Unproven(Exception):
    """Custody of the copy could not be proved, so nothing is confirmed."""


class _AdapterCorrupt(Exception):
    """The adapter answered ``PayloadCorrupt``: whatever it wrote is rolled
    back before the outcome is recorded (decision 6)."""


@dataclass(slots=True)
class _Attempt:
    """What one ``execute_compound`` callback did: whether it was entered,
    and the exception it raised, which the rollback can replace."""

    entered: bool = False
    raised: BaseException | None = None


class _Next(Exception):
    """The row's disposition is decided; the batch goes on."""


class _Stop(Exception):
    """The batch stops with what it has; no retry is recorded."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(type(cause).__name__)
        self.kind = type(cause).__name__


def _fetch_identities(
    tx: CompoundTransaction, limit: int
) -> tuple[tuple[str, str, int], ...]:
    """The batch, identities only: each row's bytes are re-read inside its
    own transaction (decision 3), so none is held across the batch."""
    rows = tx.query(
        "SELECT work_id, evidence_id, attempts FROM evidence_outbox "
        "ORDER BY created_at ASC LIMIT ?",
        (limit,),
    )
    return cast(tuple[tuple[str, str, int], ...], rows)


def _parse_identities(
    raw_batch: tuple[tuple[str, str, int], ...],
) -> tuple[tuple[tuple[UUID, UUID, int], ...], tuple[str | None, ...]]:
    """``_parse_batch`` for a batch of identities, without the payload."""
    parsed: list[tuple[UUID, UUID, int]] = []
    unreadable: list[str | None] = []
    for work_id, evidence_id, attempts in raw_batch:
        try:
            parsed.append((UUID(work_id), UUID(evidence_id), attempts))
        except ValueError:
            unreadable.append(work_id if is_safe_outbox_identity(work_id) else None)
    return tuple(parsed), tuple(unreadable)


def _classify(error: Exception, attempt: _Attempt) -> BaseException | None:
    """The rules both boundaries share, first match wins: an interruption
    the work met (not an ``Exception``) propagates; fencing raises;
    contention, an unknown commit, a cleanup failure (the rollback's error
    replaced the work's), an admission failure and any error once the work
    returned stop the batch. Returns what is left to decide, the work's own
    exception, or raises."""
    recorded = attempt.raised
    # An interruption the work met is never replaced: if the rollback raised
    # instead, the interruption still propagates, ahead of every rule.
    if recorded is not None and not isinstance(recorded, Exception):
        raise recorded
    for cause in (error, recorded):
        if isinstance(cause, StoreFenced):
            raise cause
    if isinstance(error, StoreContention) or isinstance(recorded, StoreContention):
        raise _Stop(error)
    if (
        isinstance(error, CatalogueTransactionError)
        and error.code == "commit_outcome_unknown"
    ):
        raise _Stop(error)
    if recorded is not None and error is not recorded:
        raise _Stop(error)
    if not attempt.entered:
        if isinstance(error, StoreError):
            raise _Stop(error)
        return None
    if recorded is None:
        raise _Stop(error)
    return recorded


def _deliver_batch(
    transactions: CatalogueTransactions,
    attic: TransactionalAttic,
    *,
    clock: Callable[[], datetime],
    limit: int,
    logger: SafeLogger | None,
) -> tuple[int, int]:
    raw_batch = transactions.execute_compound(lambda tx: _fetch_identities(tx, limit))
    batch, unreadable_work_ids = _parse_identities(raw_batch)
    for raw_work_id in unreadable_work_ids:
        _emit_unreadable_row(logger, raw_work_id)
    delivered = 0
    failed = 0
    try:
        for work_id, evidence_id, attempts in batch:
            try:
                outcome = _deliver_row(
                    transactions, attic, clock, work_id, evidence_id, attempts
                )
            except _Next:
                continue
            if outcome == "delivered":
                delivered += 1
            else:
                failed += 1
    except _Stop as stop:
        if logger is not None:
            logger.emit(
                LogEvent.EVIDENCE_DELIVERY_FAILED,
                exception_type=stop.kind,
                transport=None,
            )
    return delivered, failed


def _deliver_row(
    transactions: CatalogueTransactions,
    attic: TransactionalAttic,
    clock: Callable[[], datetime],
    work_id: UUID,
    evidence_id: UUID,
    attempts: int,
) -> str:
    """``delivered`` or ``failed`` for a committed outcome; raises ``_Next``
    for a row that counts as neither, ``_Stop`` to stop the batch."""
    attempt = _Attempt()
    key = (str(work_id), str(evidence_id), attempts)

    def work(tx: CompoundTransaction) -> str:
        attempt.entered = True
        try:
            rows = tx.query(
                "SELECT evidence_id, attempts, payload FROM evidence_outbox "
                "WHERE work_id = ?",
                (key[0],),
            )
            if len(rows) != 1 or (rows[0][0], rows[0][1]) != key[1:]:
                raise _Stale
            payload = cast(bytes, rows[0][2])
            # The re-read bytes are the only bytes used from here.
            ((count,),) = tx.query(
                "SELECT count(*) FROM evidence_outbox WHERE evidence_id = ?",
                (key[1],),
            )
            digest = record_digest(tx, evidence_id, payload) if count == 1 else None
            if digest is None:
                # A refused record or a duplicate: nothing is stored or
                # deleted, and the corruption is recorded here, before the
                # adapter is called (decision 4).
                updated = tx.query(
                    "UPDATE evidence_outbox SET attempts = attempts + 1, "
                    "last_attempt_at = ?, last_failure_code = ? "
                    "WHERE work_id = ? AND evidence_id = ? AND attempts = ? "
                    "RETURNING work_id",
                    (canonical_timestamp(clock()), _ATTIC_CORRUPTION, *key),
                )
                if len(updated) != 1:
                    raise _Stale
                return "failed"
            result = attic.store_in(tx, evidence_id, payload, digest)
            if type(result) is PayloadCorrupt:
                raise _AdapterCorrupt
            if type(result) is not PayloadStored:
                raise _Unproven
            # The confirmation proves the copy (decision 7): it removes the
            # entry only beside a stored row with the entry's own bytes and
            # the record's digest. The entry's bytes cannot change inside the
            # transaction (trg_evidence_outbox_identity_frozen, the gate row).
            deleted = tx.query(
                "DELETE FROM evidence_outbox WHERE work_id = ? AND evidence_id = ? "
                "AND attempts = ? AND EXISTS (SELECT 1 FROM attic_payloads p "
                "WHERE p.evidence_id = evidence_outbox.evidence_id "
                "AND p.payload = evidence_outbox.payload AND p.digest = ?) "
                "RETURNING work_id",
                (*key, digest),
            )
            if len(deleted) != 1:
                raise _Unproven
            return "delivered"
        except BaseException as error:
            attempt.raised = error
            raise

    try:
        return transactions.execute_compound(work)
    except Exception as error:
        recorded = _classify(error, attempt)
        if isinstance(recorded, _Stale):
            raise _Next from None
        if isinstance(recorded, _AdapterCorrupt):
            code = _ATTIC_CORRUPTION
        elif isinstance(recorded, _Unproven | StoreError | AtticStorageError):
            code = _ATTIC_UNAVAILABLE
        else:
            raise
    if _record_retry(transactions, clock, key, code):
        return "failed"
    raise _Next


def _record_retry(
    transactions: CatalogueTransactions,
    clock: Callable[[], datetime],
    key: tuple[str, str, int],
    code: str,
) -> bool:
    """One retry record under the full predicate, in a transaction of its
    own, at most once per row: True when it updated the row, False when the
    row had moved on. A failure of its own work stops the batch; it never
    calls itself."""
    attempt = _Attempt()

    def work(tx: CompoundTransaction) -> bool:
        attempt.entered = True
        try:
            rows = tx.query(
                "UPDATE evidence_outbox SET attempts = attempts + 1, "
                "last_attempt_at = ?, last_failure_code = ? "
                "WHERE work_id = ? AND evidence_id = ? AND attempts = ? "
                "RETURNING work_id",
                (canonical_timestamp(clock()), code, *key),
            )
            return len(rows) == 1
        except BaseException as error:
            attempt.raised = error
            raise

    try:
        return transactions.execute_compound(work)
    except Exception as error:
        recorded = _classify(error, attempt)
        if isinstance(recorded, StoreError):
            raise _Stop(error) from None
        raise


def _emit_unreadable_row(logger: SafeLogger | None, work_id: str | None) -> None:
    if logger is not None:
        logger.emit(
            LogEvent.EVIDENCE_OUTBOX_ROW_UNREADABLE, work_id=work_id, transport=None
        )


def _emit_unreadable_age(logger: SafeLogger | None) -> None:
    if logger is not None:
        logger.emit(LogEvent.EVIDENCE_OUTBOX_AGE_UNREADABLE, transport=None)


def _remaining_state(tx: CompoundTransaction) -> tuple[int, str | None]:
    # Keep the depth independent of timestamp decoding. The caller validates
    # the oldest timestamp separately before computing the queue's age.
    rows = tx.query("SELECT COUNT(*), MIN(created_at) FROM evidence_outbox")
    return cast(tuple[int, str | None], rows[0])


def _oldest_age_seconds(oldest_created_at: str | None, now: datetime) -> float:
    if oldest_created_at is None:
        return 0.0
    # Clamped, because a future-dated row makes this negative and
    # set_outbox_state refuses a negative age with a TypeError — which would
    # escape here, after the run's deletes and retry updates have already
    # committed, and cost the caller its report over a gauge. A row can be
    # future-dated without any corruption at all: the timestamp is written by
    # whichever process ingested it, and a clock stepping backwards between
    # that write and this read is ordinary operational reality. Zero is the
    # honest reading of "nothing has been waiting", and it is the same value
    # an empty queue reports — unlike a corrupt created_at, which is
    # unreadable rather than young and is left to _emit_unreadable_age.
    return max(0.0, (now - parse_timestamp(oldest_created_at)).total_seconds())
