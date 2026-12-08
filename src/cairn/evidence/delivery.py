"""Evidence delivery (P-15): drains ``evidence_outbox`` into the Attic with
durable, at-least-once retry. The delivery loop (``runtime.delivery``) calls
it; it appends no audit events and emits only safe logs and metrics.

**Both backends.** Outbox delivery is single-consumer: across processes by
the ownership the caller holds, in-process by the dedicated non-reentrant
delivery gate below, held for the whole run. The gate is not the catalogue
writer gate: a run that held that across Attic I/O would block mutations,
and ``execute_compound`` takes the writer gate itself, so a run already
holding it would deadlock. A batch is read oldest first with no identity
filter, so a row whose ``work_id`` or ``evidence_id`` is schema-legal but
does not parse as a UUID is reachable; it is never handed to the Attic,
counts as neither delivered nor failed, and is logged by its raw work id
where that is safe (``_parse_batch``, ``_parse_identities``). The run ends
with one fresh count for the report and the queue gauge.

**SQLite.** The Attic is a file of its own. Each row is stored with
``attic.store`` outside any catalogue transaction, then confirmed in a short
transaction of its own: on success the outbox row is deleted, on failure
its retry state is updated, each conditional on the ``(work_id, attempts)``
read with the batch. A crash between the two leaves a stored payload beside
its outbox row, which the next pass re-stores as an idempotent no-op.

**PostgreSQL** (design note 1). The payload table is in the catalogue, so
each row is delivered in one transaction: it re-reads the row, counts the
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

from cairn.catalogue.sqlite import (
    CatalogueStorageError,
    canonical_timestamp,
    parse_timestamp,
)
from cairn.catalogue.store import StoreContention, StoreError, StoreFenced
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
from cairn.evidence.attic import AtticStorageError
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
        if transactions.dialect == "postgres":
            # Refused before anything is sent: an Attic that cannot store
            # inside the transaction cannot be delivered to atomically, and
            # its ``store()`` is never a fallback.
            if not isinstance(attic, TransactionalAttic):
                raise AtticStorageError("attic_not_transactional")
            delivered, failed = _deliver_postgres(
                transactions, attic, clock=clock, limit=limit, logger=logger
            )
        else:
            delivered, failed = _deliver_sqlite(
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


def _deliver_sqlite(
    transactions: CatalogueTransactions,
    attic: AtticAdapter,
    *,
    clock: Callable[[], datetime],
    limit: int,
    logger: SafeLogger | None,
) -> tuple[int, int]:
    raw_batch = transactions.execute_compound(lambda tx: _fetch_batch(tx, limit))
    batch, unreadable_work_ids = _parse_batch(raw_batch)
    for raw_work_id in unreadable_work_ids:
        _emit_unreadable_row(logger, raw_work_id)

    delivered = 0
    failed = 0
    for work_id, evidence_id, payload, attempts in batch:
        try:
            result = attic.store(evidence_id, payload)
        except Exception:
            if _confirm_failure(
                transactions, work_id, attempts, clock, _ATTIC_UNAVAILABLE
            ):
                failed += 1
            continue
        if isinstance(result, PayloadStored):
            if _confirm_delivered(transactions, work_id, attempts):
                delivered += 1
            continue
        # Fail-closed: only an explicit PayloadStored counts as success.
        # PayloadCorrupt keeps its own failure code; anything else —
        # including a value the AtticAdapter Protocol doesn't actually
        # enforce at runtime — is treated as unavailable rather than
        # trusted, since store is the one place the only copy of the
        # payload bytes changes hands (I-69: every adapter is untrusted).
        failure_code = (
            _ATTIC_CORRUPTION
            if isinstance(result, PayloadCorrupt)
            else _ATTIC_UNAVAILABLE
        )
        if _confirm_failure(transactions, work_id, attempts, clock, failure_code):
            failed += 1
    return delivered, failed


# --- PostgreSQL: one transaction per row (design note 1) -----------------------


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


def _deliver_postgres(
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


def _fetch_batch(
    tx: CompoundTransaction, limit: int
) -> tuple[tuple[str, str, bytes, int], ...]:
    # evidence_outbox's columns read here: work_id/evidence_id's GLOB CHECKs
    # (migration 0003) pin length and dash/version/variant positions, and
    # restrict every character to the class [0-9a-f-] — but that class
    # includes the dash itself, so a `?`-matched position can legally hold a
    # dash instead of a hex digit. The CHECK is therefore shape-only, not
    # meaning-constraining, and UUID() can raise on a schema-legal row; see
    # _parse_batch, the reading guard this gap requires. payload is an
    # opaque BLOB passed through unparsed; attempts is a plain
    # CHECK(>= 0) integer with no further structure to violate. created_at
    # drives ORDER BY in SQL directly rather than being parsed into a
    # datetime, so its own shape-only CHECK needs no reading guard here
    # either. This SELECT has no identity filter — it scans oldest-first
    # regardless of content — so every row's work_id/evidence_id is
    # genuinely reachable, unlike a lookup keyed by an already-validated
    # identity (see reconcile_evidence, which is exactly such a lookup and
    # needs no equivalent guard).
    rows = tx.query(
        "SELECT work_id, evidence_id, payload, attempts FROM evidence_outbox "
        "ORDER BY created_at ASC LIMIT ?",
        (limit,),
    )
    return cast(tuple[tuple[str, str, bytes, int], ...], rows)


def _parse_batch(
    raw_batch: tuple[tuple[str, str, bytes, int], ...],
) -> tuple[tuple[tuple[UUID, UUID, bytes, int], ...], tuple[str | None, ...]]:
    """Splits a raw batch into rows whose identities parse as real UUIDs and
    the raw work_id of every row that doesn't — or ``None`` in its place
    when even that raw value isn't safe to log (see
    ``is_safe_outbox_identity``): the schema's shape CHECK is supposed to
    bound it, but a catalogue restored from a pre-STRICT schema might not
    actually satisfy it, and this function must not depend on the logging
    layer to catch that — it must never hand the logger a value that could
    make ``emit`` raise. A row in the unreadable group is never passed to
    Attic at all — there is no identity left to trust it with — so it is
    neither delivered nor failed, just skipped; the caller logs it and it
    remains in the outbox, counted by the next ``_remaining_state``."""
    parsed: list[tuple[UUID, UUID, bytes, int]] = []
    unreadable: list[str | None] = []
    for work_id, evidence_id, payload, attempts in raw_batch:
        try:
            parsed.append((UUID(work_id), UUID(evidence_id), payload, attempts))
        except ValueError:
            unreadable.append(work_id if is_safe_outbox_identity(work_id) else None)
    return tuple(parsed), tuple(unreadable)


def _emit_unreadable_row(logger: SafeLogger | None, work_id: str | None) -> None:
    if logger is not None:
        logger.emit(
            LogEvent.EVIDENCE_OUTBOX_ROW_UNREADABLE, work_id=work_id, transport=None
        )


def _emit_unreadable_age(logger: SafeLogger | None) -> None:
    if logger is not None:
        logger.emit(LogEvent.EVIDENCE_OUTBOX_AGE_UNREADABLE, transport=None)


def _remaining_state(tx: CompoundTransaction) -> tuple[int, str | None]:
    # Reads the same created_at column _fetch_batch orders by, but this
    # query parses it (see _oldest_age_seconds) rather than only ordering
    # by it — so unlike _fetch_batch, this one does need the reading guard.
    # ck_evidence_outbox_created_at (migration 0003) pins length and the
    # dash/colon/dot/T/Z positions and restricts every character to the
    # class [0-9TZ:.-], but that class also permits a separator character
    # at a digit position, so e.g. '9999-99-99T99:99:99.999999Z' passes
    # the CHECK while being no real calendar timestamp: shape-only, not
    # meaning-constraining, the same gap as the identity GLOB CHECKs
    # _parse_batch guards against.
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


def _confirm_delivered(
    transactions: CatalogueTransactions, work_id: UUID, attempts: int
) -> bool:
    def work(tx: CompoundTransaction) -> bool:
        rows = tx.query(
            "DELETE FROM evidence_outbox WHERE work_id = ? AND attempts = ? "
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
            "UPDATE evidence_outbox SET attempts = attempts + 1, "
            "last_attempt_at = ?, last_failure_code = ? "
            "WHERE work_id = ? AND attempts = ? RETURNING work_id",
            (canonical_timestamp(clock()), failure_code, str(work_id), attempts),
        )
        return len(rows) == 1

    return transactions.execute_compound(work)
