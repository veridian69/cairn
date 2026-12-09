"""The Attic on PostgreSQL: exact evidence payloads in ``cairn.attic_payloads``
(slice 5, design note 1).

``PostgresAttic`` opens nothing of its own. It runs on the server's
``PostgresStore`` through the caller's ``CatalogueTransactions``, and reads
through that object's own store, so that it cannot write one catalogue and
read another. Every
statement it sends is a registered shape and every write passes the store's
fence. Rows of ``attic_payloads`` are never updated or deleted (the
baseline's triggers), so a payload, once written, is the payload.

``store_in`` is for delivery, which stores a payload inside the transaction
that confirms its custody, having read the outbox copy and validated it
against the record (``record_digest``) in that transaction first.
``store()`` is the protocol's own entry point and is for fixtures only: it
validates the record and the outbox entries in one transaction of its own.

Which entry point folds what. ``store()`` and ``fetch()`` turn every seam
failure, ``StoreFenced`` included, into ``AtticStorageError`` with a closed
code (``attic_store_failed``, ``attic_fetch_failed``), as the protocol
requires of an adapter. That loses nothing a caller acts on: ``store()`` is
for fixtures, and delivery on PostgreSQL never calls it; both callers of
``fetch()`` treat any exception from it as a failed fetch of one payload
(``authority/evidence_read.py``, ``evidence/reconciliation.py``); and a
fenced server is stopped by its heartbeat, not by a caller seeing
``StoreFenced`` (``runtime/composition.py``). ``store_in`` and
``record_digest`` catch nothing: inside delivery's transaction fencing must
raise (design note 1, rule 1), so every seam exception reaches the caller
as the store raised it. The closed codes are raised outside the handler,
so they carry no cause, context, statement or value; domain outcomes are
returned.

``repair_search`` fills ``cairn_index.attic_search`` after custody has
committed (design note 5). The delivery loop is its only caller; delivery
itself never touches the search table. ``search_row_verdict`` compares a
present search row with what the same builder computes, for ``cairn
verify`` (PR 5.5c); it reads, and writes nothing.
"""

import hashlib
import logging
import time
from collections.abc import Callable
from typing import Any, Literal
from uuid import UUID

from cairn.catalogue.store import (
    CatalogueStore,
    StoreCommitUnknown,
    StoreContention,
    StoreError,
    StoreFenced,
)
from cairn.catalogue.transactions import (
    CatalogueTransactionError,
    CatalogueTransactions,
    CompoundTransaction,
)
from cairn.evidence.adapter import (
    FetchedPayload,
    PayloadAbsent,
    PayloadCorrupt,
    PayloadStored,
)
from cairn.evidence.attic import _QUERY_MAX_BYTES, AtticStorageError, _stored_identity
from cairn.evidence.fts_fold import fold
from cairn.runtime.logging import LogEvent, SafeLogger

# The length the table's own CHECK admits (ck_attic_payloads_payload), which
# is the record's bound. Checked here so that no CHECK of the table can
# refuse a row this adapter sends: such a refusal would put the row in the
# server's log.
_PAYLOAD_MAX = 1_048_576

# What the seam raises for a statement or transaction that did not complete.
_SEAM_FAILURES = (StoreError, StoreContention, StoreCommitUnknown, StoreFenced)

# The repair pass's bounds (design note 5, decisions 8 and 9): rows per
# candidate read (each payload at most 1 MiB, so at most 10 MiB), the
# seconds after the candidate read in which another row may start, and the
# seconds a payload that was not indexed waits before it is attempted again.
_PAGE = 10
_BUDGET_S = 1.0
_COOLDOWN_S = 600.0

# What became of one due row (``PostgresAttic._index``).
_Outcome = Literal[
    "indexed", "skipped", "failed", "failed_stop", "unknown", "unadmitted"
]


def record_digest(
    tx: CompoundTransaction, evidence_id: UUID, payload: bytes
) -> bytes | None:
    """The record's digest when ``payload`` is exactly the payload the
    record describes, else None: no record, an external-custody record
    (whose length is NULL), or bytes whose length or SHA-256 differ."""
    rows = tx.query(
        "SELECT payload_length, payload_digest FROM evidence_records "
        "WHERE evidence_id = ?",
        (str(evidence_id),),
    )
    if len(rows) != 1:
        return None
    length, digest = rows[0]
    if type(length) is not int or type(digest) is not bytes:
        return None
    if len(payload) != length or hashlib.sha256(payload).digest() != digest:
        return None
    return digest


class PostgresAttic:
    """``AtticAdapter`` on the catalogue's own PostgreSQL store."""

    def __init__(self, transactions: CatalogueTransactions) -> None:
        self._transactions = transactions
        # The repair pass's process memory, lost at restart by design: the
        # last payload id examined, and when each payload that was not
        # indexed may be attempted again (design note 5, decision 9).
        self._cursor: int | None = None
        self._cooling: dict[int, float] = {}

    def store_in(
        self,
        tx: CompoundTransaction,
        evidence_id: UUID,
        payload: bytes,
        digest: bytes,
    ) -> PayloadStored | PayloadCorrupt:
        """Stores ``payload`` in the caller's transaction.

        Assumes only that ``tx`` is a fenced write transaction and that the
        caller has validated ``payload`` and ``digest`` against the record
        in it. How many outbox entries the identity has is the caller's to
        check. Because a written row can never be corrected, the pair is
        checked once more before anything is sent: bytes of a length the
        table admits, and a digest that is their SHA-256, or
        ``PayloadCorrupt`` with no statement issued.
        That is a second check, not the record's, and it holds for both
        answers below, so ``PayloadStored`` always means a row whose bytes
        hash to its digest. An existing row is never overwritten: it is
        ``PayloadStored`` only when both its bytes and its digest are the
        ones given, so a row whose digest column disagrees with equal bytes
        is corrupt too. Seam exceptions, ``StoreFenced`` among them, pass
        through."""
        if not (
            type(payload) is bytes
            and type(digest) is bytes
            and 1 <= len(payload) <= _PAYLOAD_MAX
            and hashlib.sha256(payload).digest() == digest
        ):
            return PayloadCorrupt()
        rows = tx.query(
            "SELECT payload, digest FROM attic_payloads WHERE evidence_id = ?",
            (str(evidence_id),),
        )
        if not rows:
            tx.execute(
                "INSERT INTO attic_payloads (evidence_id, payload, digest) "
                "VALUES (?, ?, ?)",
                (str(evidence_id), payload, digest),
            )
            return PayloadStored()
        stored_payload, stored_digest = rows[0]
        if (
            type(stored_payload) is bytes
            and type(stored_digest) is bytes
            and stored_payload == payload
            and stored_digest == digest
        ):
            return PayloadStored()
        return PayloadCorrupt()

    def store(
        self, evidence_id: UUID, payload: bytes
    ) -> PayloadStored | PayloadCorrupt:
        """For the protocol and fixtures only; delivery on PostgreSQL never
        calls it.

        Admits the two starting states custody allows beside a record that
        describes ``payload``: no outbox entry (already delivered) or one
        entry holding the same bytes (the imported two-copy state). Anything
        else is ``PayloadCorrupt`` before any write, every row kept. A seam
        failure, fencing included, is ``attic_store_failed``."""

        def work(tx: CompoundTransaction) -> PayloadStored | PayloadCorrupt:
            digest = record_digest(tx, evidence_id, payload)
            if digest is None:
                return PayloadCorrupt()
            entries = tx.query(
                "SELECT payload FROM evidence_outbox WHERE evidence_id = ?",
                (str(evidence_id),),
            )
            if len(entries) > 1 or (entries and entries[0][0] != payload):
                return PayloadCorrupt()
            return self.store_in(tx, evidence_id, payload, digest)

        try:
            return self._transactions.execute_compound(work)
        except (*_SEAM_FAILURES, CatalogueTransactionError):
            pass
        raise AtticStorageError("attic_store_failed")

    def fetch(
        self, evidence_id: UUID
    ) -> FetchedPayload | PayloadAbsent | PayloadCorrupt:
        """The stored bytes, checked against the row's own digest. Whether
        they are the record's is the caller's comparison. A seam failure,
        fencing included, is ``attic_fetch_failed``."""
        try:
            with self._transactions.store.read() as connection:
                row = connection.execute(
                    "SELECT payload, digest FROM attic_payloads WHERE evidence_id = ?",
                    (str(evidence_id),),
                ).fetchone()
        except _SEAM_FAILURES:
            pass
        else:
            return _fetched(row)
        raise AtticStorageError("attic_fetch_failed")

    def search(self, query: str, limit: int) -> tuple[UUID, ...]:
        """The evidence identities whose search row matches ``query``, in
        payload id order, at most ``limit`` (design note 4, decisions 1 to
        3). The query is folded as the indexed text is and bound to
        ``websearch_to_tsquery('simple', ?)``, which raises no syntax
        error: text with no lexemes matches nothing, and a NULL vector
        never matches. SQLite's checks and codes are kept, except that
        ``invalid_query`` is only a query that cannot be encoded as UTF-8.
        A seam failure is ``attic_search_failed``; a stored identity that
        is not a UUID is ``attic_corrupt``. Retrieval treats any of them as
        an Attic search that failed and keeps the index's candidates."""
        _check_search(query, limit)
        try:
            with self._transactions.store.read() as connection:
                rows = connection.execute(
                    "SELECT p.evidence_id FROM attic_search s, attic_payloads p "
                    "WHERE p.id = s.payload_id "
                    "AND s.vector @@ websearch_to_tsquery('simple', ?) "
                    "ORDER BY p.id LIMIT ?",
                    (fold(query), limit),
                ).fetchall()
        except _SEAM_FAILURES:
            pass
        else:
            return tuple(_stored_identity(row[0]) for row in rows)
        raise AtticStorageError("attic_search_failed")

    def search_bound(self) -> int:
        """The highest payload id with a search row, 0 when there is none
        (``SearchPaging``, PR 5.4b). No payload above it can match now; a
        row with no vector counts, and payloads below it may still gain
        their rows later. A seam failure is ``attic_search_failed``."""
        try:
            with self._transactions.store.read() as connection:
                row = connection.execute(
                    "SELECT payload_id FROM attic_search "
                    "ORDER BY payload_id DESC LIMIT 1"
                ).fetchone()
        except _SEAM_FAILURES:
            pass
        else:
            return 0 if row is None else int(row[0])
        raise AtticStorageError("attic_search_failed")

    def search_after(
        self, query: str, limit: int, after: int, through: int
    ) -> tuple[tuple[int, UUID], ...]:
        """A page of ``search`` (``SearchPaging``, PR 5.4b): the matches
        whose payload id is above ``after`` and at most ``through``, each
        with that id, so that retrieval can continue from the last one.
        Payload ids start at 1, so ``after=0`` is the first page. The same
        checks and codes as ``search``; a position or bound that is not an
        ``int`` of at least 0 is ``invalid_limit``."""
        _check_search(query, limit)
        for position in (after, through):
            if type(position) is not int or position < 0:
                raise AtticStorageError("invalid_limit")
        try:
            with self._transactions.store.read() as connection:
                rows = connection.execute(
                    "SELECT p.id, p.evidence_id FROM attic_search s, attic_payloads p "
                    "WHERE p.id = s.payload_id "
                    "AND s.vector @@ websearch_to_tsquery('simple', ?) "
                    "AND p.id > ? AND p.id <= ? ORDER BY p.id LIMIT ?",
                    (fold(query), after, through, limit),
                ).fetchall()
        except _SEAM_FAILURES:
            pass
        else:
            return tuple((row[0], _stored_identity(row[1])) for row in rows)
        raise AtticStorageError("attic_search_failed")

    # --- The search repair (design note 5) -------------------------------------

    def repair_search(
        self,
        *,
        logger: SafeLogger | None,
        clock: Callable[[], float] = time.monotonic,
    ) -> tuple[int, int]:
        """One pass: the due payloads of one candidate read, in id order,
        each given a search row in transactions of its own. Returns
        ``(indexed, due)``: the rows that became Indexed or Unsearchable,
        and 1 if the page was full or the pass stopped before consuming
        it, else 0 (decision 11).

        A row is examined when it is cooling or was attempted, and the
        cursor moves to it; a row whose write was never admitted is not
        examined. The cursor wraps only after a short page has been
        consumed whole. No row starts once ``_BUDGET_S`` has passed since
        the candidate read; a row that has started runs to its end.
        Fencing and any non-store exception propagate."""
        now = clock()
        self._cooling = {key: at for key, at in self._cooling.items() if at > now}
        page = self._candidates()
        started = clock()
        indexed = 0
        for payload_id, evidence_id, payload in page:
            if clock() - started >= _BUDGET_S:
                return indexed, 1
            if payload_id in self._cooling:
                self._cursor = payload_id
                continue
            outcome, error = self._index(payload_id, payload)
            if outcome != "unadmitted":
                self._cursor = payload_id
            if outcome == "indexed":
                indexed += 1
            elif outcome in ("failed", "failed_stop"):
                self._cooling[payload_id] = clock() + _COOLDOWN_S
                _not_indexed(logger, evidence_id, error)
            if outcome in ("failed_stop", "unknown", "unadmitted"):
                return indexed, 1
        if len(page) < _PAGE:
            self._cursor = None
            return indexed, 0
        return indexed, 1

    def _candidates(self) -> list[tuple[int, str, bytes]]:
        """R1: the next due payloads after the cursor, in a read of its own.
        The first page has no lower bound (note 2, decision 4)."""
        with self._transactions.store.read() as connection:
            if self._cursor is None:
                rows = connection.execute(
                    "SELECT p.id, p.evidence_id, p.payload FROM attic_payloads p "
                    "WHERE NOT EXISTS (SELECT 1 FROM attic_search s "
                    "WHERE s.payload_id = p.id) ORDER BY p.id LIMIT ?",
                    (_PAGE,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT p.id, p.evidence_id, p.payload FROM attic_payloads p "
                    "WHERE p.id > ? AND NOT EXISTS (SELECT 1 FROM attic_search s "
                    "WHERE s.payload_id = p.id) ORDER BY p.id LIMIT ?",
                    (self._cursor, _PAGE),
                ).fetchall()
        return rows

    def _index(
        self, payload_id: int, payload: bytes
    ) -> tuple[_Outcome, BaseException | None]:
        """One due row (decisions 4 and 5): C in a read, then one write that
        rechecks (K) and inserts the vector (P) or, only when executing C
        raised a fatal ``54000``, a NULL row (N). Returns the outcome and
        the failure that decided it."""
        text = _search_text(payload)
        try:
            unsearchable = _vector_limited(self._transactions.store, text)
        except StoreError as error:
            if str(error) == "store_no_connection":
                return "unadmitted", error
            return "failed", error
        entered = False

        def work(tx: CompoundTransaction) -> _Outcome:
            nonlocal entered
            entered = True
            if tx.query(
                "SELECT payload_id FROM attic_search WHERE payload_id = ?",
                (payload_id,),
            ):
                return "skipped"
            if unsearchable:
                tx.execute(
                    "INSERT INTO attic_search (payload_id) VALUES (?)", (payload_id,)
                )
            else:
                tx.execute(
                    "INSERT INTO attic_search (payload_id, vector) "
                    "VALUES (?, to_tsvector('simple', ?))",
                    (payload_id, text),
                )
            return "indexed"

        try:
            return self._transactions.execute_compound(work), None
        except CatalogueTransactionError as error:
            if error.code == "commit_outcome_unknown":
                return "unknown", error
            return ("failed" if entered else "unadmitted"), error
        except StoreContention as error:
            return ("failed_stop" if entered else "unadmitted"), error
        except StoreError as error:
            return ("failed" if entered else "unadmitted"), error


def search_row_verdict(
    store: CatalogueStore, payload_id: int, payload: bytes, *, stored_null: bool
) -> Literal["searchable", "unsearchable", "mismatched"]:
    """``cairn verify``'s comparison of one present search row with what the
    builder computes from ``payload`` (design, "Verification"; PR 5.5c), in
    reads of its own. A row with no vector is ``unsearchable`` when C raises
    the limit error, as the repair pass decides it, and ``mismatched`` when
    a vector can be built. A row with a vector is ``searchable`` when it
    equals the vector built from the same folded text, compared on the
    server, and ``mismatched`` when it differs or when building it raises
    the limit error. Any other seam failure, ``store_no_connection``
    included, raises: the check could not finish. Nothing is written, and
    neither the text nor a vector leaves the server or this function."""
    text = _search_text(payload)
    if stored_null:
        return "unsearchable" if _vector_limited(store, text) else "mismatched"
    return "searchable" if _vector_agrees(store, payload_id, text) else "mismatched"


def _search_text(payload: bytes) -> str:
    """The text a payload's vector is built from (decision 6)."""
    return fold(payload.decode("utf-8", errors="replace"))


def _vector_limited(store: CatalogueStore, text: str) -> bool:
    """C, in a read of its own: True only when executing it raised a
    fatal ``54000`` (the vector cannot be represented); any other
    failure raises."""
    with store.read() as connection:
        try:
            connection.execute(
                "SELECT length(to_tsvector('simple', ?))", (text,)
            ).fetchall()
        except StoreError as error:
            if getattr(error, "sqlstate", None) == "54000":
                return True
            raise
    return False


def _vector_agrees(store: CatalogueStore, payload_id: int, text: str) -> bool:
    """Whether the stored vector of ``payload_id`` equals the vector of
    ``text``, compared on the server in a read of its own. False when it
    differs, when the row is gone or has no vector, and when building the
    vector raises the limit error, ``54000``: a vector is stored where none
    can be built. Any other failure raises."""
    with store.read() as connection:
        try:
            rows = connection.execute(
                "SELECT vector = to_tsvector('simple', ?) FROM attic_search "
                "WHERE payload_id = ?",
                (text, payload_id),
            ).fetchall()
        except StoreError as error:
            if getattr(error, "sqlstate", None) == "54000":
                return False
            raise
    # The store reads a boolean as 1 or 0, as SQLite gives it.
    return len(rows) == 1 and rows[0][0] == 1


def _check_search(query: object, limit: object) -> None:
    """The search's argument checks, SQLite's codes: ``query_too_large``
    for a query that is not a ``str`` or whose UTF-8 is over the bound,
    ``invalid_query`` for one with no UTF-8 encoding, ``invalid_limit``."""
    if type(query) is not str:
        raise AtticStorageError("query_too_large")
    try:
        size = len(query.encode("utf-8"))
    except UnicodeEncodeError:
        size = None
    if size is None:
        raise AtticStorageError("invalid_query")
    if size > _QUERY_MAX_BYTES:
        raise AtticStorageError("query_too_large")
    if type(limit) is not int or limit < 1:
        raise AtticStorageError("invalid_limit")


def _not_indexed(
    logger: SafeLogger | None, evidence_id: str, error: BaseException | None
) -> None:
    """The one safe line for a row left due (decision 10): the identity,
    the class name and the SQLSTATE, lower-cased, and nothing else."""
    if logger is None:
        return
    try:
        identity: UUID | None = UUID(evidence_id)
    except ValueError:
        identity = None
    state = getattr(error, "sqlstate", None)
    logger.emit(
        LogEvent.EVIDENCE_SEARCH_NOT_INDEXED,
        level=logging.WARNING,
        transport=None,
        evidence_id=identity,
        exception_type=type(error).__name__,
        adapter_code=state.lower() if isinstance(state, str) else None,
    )


def _fetched(row: Any) -> FetchedPayload | PayloadAbsent | PayloadCorrupt:
    if row is None:
        return PayloadAbsent()
    payload, digest = row
    if (
        type(payload) is not bytes
        or type(digest) is not bytes
        or hashlib.sha256(payload).digest() != digest
    ):
        return PayloadCorrupt()
    return FetchedPayload(payload=payload)
