"""Attic adapter protocol (I-69): the closed three-operation contract for
exact evidence payload custody, and its frozen result values.

Domain outcomes are always returned as one of these values, never raised:
``store`` succeeds or reports a same-identity byte mismatch; ``fetch``
returns the payload, its absence, or a digest mismatch; ``search`` returns
candidate identities only. Adapter infrastructure failures raise instead —
see ``cairn.evidence.attic.AtticStorageError`` for the real implementation.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from uuid import UUID

if TYPE_CHECKING:
    from cairn.catalogue.transactions import CompoundTransaction
    from cairn.runtime.logging import SafeLogger


@dataclass(frozen=True, slots=True)
class PayloadStored:
    """``store`` succeeded: either a new payload was written, or an
    identical payload was re-stored under the same identity (idempotent
    no-op)."""


@dataclass(frozen=True, slots=True)
class PayloadCorrupt:
    """The identity is bound to bytes other than those in play: on
    ``store``, a genuine identity collision with different bytes; on
    ``fetch``, the stored payload no longer matches its digest. The
    originally stored bytes are never overwritten."""


@dataclass(frozen=True, slots=True)
class FetchedPayload:
    payload: bytes


@dataclass(frozen=True, slots=True)
class PayloadAbsent:
    """No payload is stored under this identity."""


class AtticAdapter(Protocol):
    """Closed three-operation protocol. Attic never authorises anything —
    every result is a candidate for the caller to reconcile against the
    catalogue."""

    def store(
        self, evidence_id: UUID, payload: bytes
    ) -> PayloadStored | PayloadCorrupt: ...

    def fetch(
        self, evidence_id: UUID
    ) -> FetchedPayload | PayloadAbsent | PayloadCorrupt: ...

    def search(self, query: str, limit: int) -> tuple[UUID, ...]: ...


@runtime_checkable
class TransactionalAttic(Protocol):
    """An Attic that stores inside the caller's catalogue transaction, which
    delivery on PostgreSQL requires (design note 1, decision 15). Separate
    from ``AtticAdapter``: the check is only that the member exists, so
    delivery still proves what was written before it confirms."""

    def store_in(
        self,
        tx: "CompoundTransaction",
        evidence_id: UUID,
        payload: bytes,
        digest: bytes,
    ) -> PayloadStored | PayloadCorrupt: ...


@runtime_checkable
class SearchRepairing(Protocol):
    """An Attic whose search rows are built after custody commits, by the
    delivery loop's repair pass, its only caller: PostgreSQL's (design note
    5, decision 2). Returns ``(indexed, due)``."""

    def repair_search(self, *, logger: "SafeLogger | None") -> tuple[int, int]: ...


@runtime_checkable
class SearchPaging(Protocol):
    """An Attic whose search continues after a position, so that retrieval
    can cap its candidates after eligibility rather than before:
    PostgreSQL's (PR 5.4b; SQLite's is not, a known limit). ``search_bound`` is the
    highest payload id that has a search row now, 0 when there is none: a
    ceiling for one scan, not a snapshot of what is below it;
    ``search_after`` returns at most ``limit`` pairs of payload id and
    evidence identity, in payload id order, every payload id above
    ``after`` and at most ``through``; ``after=0`` is the first page."""

    def search_bound(self) -> int: ...

    def search_after(
        self, query: str, limit: int, after: int, through: int
    ) -> tuple[tuple[int, UUID], ...]: ...
