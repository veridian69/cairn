"""Retrieval index adapter protocol (P-38): the closed three-operation
contract for the rebuildable retrieval index, and its frozen result values.

Modelled on ``cairn.evidence.adapter`` clause for clause, because the two
adapters answer to the same authority rule: domain outcomes are returned
as frozen values rather than raised, infrastructure failures raise, and
**results are always candidates**. The index never authorises anything —
``search`` returns bare fact identities, never bodies, snippets or scores,
so nothing it returns can bypass the I-79 reconciliation the catalogue
performs before a single hit is disclosed. A hostile index is therefore a
correctness problem the catalogue already solves, not a security boundary
this module has to defend.

``ProjectedFactState`` is what the deliverer reads from the catalogue at
delivery time, per I-68's content-free outbox rows: the fact as it stands
*now*, not as it stood when the work was queued.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from cairn.catalogue.audit import Classification, ScopeSegment, TrustClass


@dataclass(frozen=True, slots=True)
class ProjectedFactState:
    """One fact's current catalogue state, as projected into the index.

    ``partition_key`` is I-78's ``(realm_id, scope_segments)`` pair already
    encoded for the index to use as an opaque namespace — the index learns
    distinct keys, never scope semantics. It carries a scope path and is
    therefore never safe to log (I-32).

    ``invalidated_at`` is present when an invalidation row exists. The fact
    is projected regardless: I-81 point-in-time recall must still find it
    for an ``as_of`` before its invalidation, so the index never deletes
    what the catalogue only ended belief in (P-38).
    """

    fact_id: UUID
    partition_key: str
    body: str
    realm_id: str
    segments: tuple[ScopeSegment, ...]
    classification: Classification
    trust: TrustClass
    recorded_at: datetime
    valid_from: datetime | None
    valid_to: datetime | None
    invalidated_at: datetime | None


@dataclass(frozen=True, slots=True)
class FactProjected:
    """``project`` succeeded: the fact's current state is visible to
    ``search`` under its partition key. Idempotent by fact identity —
    re-projecting the same state is a success no-op, and re-projecting a
    changed state replaces what the index held."""


# What an unserved embedding request says about the next one: nothing gets
# through for now ("unreachable": a rate limit, a 503 or no connection), or the
# provider refused this request for its content. Read by delivery alone, to pace
# itself; never stored, logged or answered.
ProviderFault = Literal["unreachable", "content"]


@dataclass(frozen=True, slots=True)
class ProjectionFailed:
    """The index refused this fact for a reason of its own — the typed
    domain failure the deliverer records as a retryable attempt rather
    than a crash. ``code`` is a safe lowercase identifier, never text
    derived from fact content. ``fault`` is ``None`` where the index cannot
    tell, or no provider was involved."""

    code: str
    fault: ProviderFault | None = None


@dataclass(frozen=True, slots=True)
class CoverageAudit:
    """Startup repair: what one partition's audit sees, per indexed fact.

    ``present`` is every fact identity found, valid or not; ``defective``
    the subset the audit refuses. ``unidentified`` counts entries whose
    identity is not a string, which nothing can repair by fact. Like ``search`` results these are candidates: the repair checks
    every identity against the catalogue before acting on it."""

    present: frozenset[str]
    defective: frozenset[str]
    unidentified: int


@dataclass(frozen=True, slots=True)
class EmbeddingDriftState:
    """Whether semantic search is held for embedding drift, as the index
    knows it in memory, for ``diagnose``.

    * ``held``: refused for drift. The other four describe the row that
      holds: its state, its time, the lowest cosine and that canary's
      position (the query side's canaries first, then the document side's).
    * ``not_held``: the index does not refuse search.
    * ``undetermined``: refused for another reason, or not yet started, so
      nothing can be said about drift.
    * ``no_check``: this route has no drift check.

    Never a canary's text or a vector."""

    status: Literal["held", "not_held", "undetermined", "no_check"]
    drift_state: Literal["pending", "confirmed"] | None = None
    detected_at: str | None = None
    similarity: float | None = None
    canary: int | None = None


class CoverageAuditor(Protocol):
    """Optional fourth capability, outside the closed three-operation
    protocol: an index that can name the facts its audit refuses.
    The deliverer's startup repair and ``repair-index`` use it when the
    adapter has it and skip repair when it does not.

    ``set_coverage_verified`` says whether a startup audit has shown nothing
    is owed beyond what outbox rows already declare (I-99).
    ``PostgresIndex`` accepts it and never reads it: there a fact that is
    owed is missed by meaning and search stays on (slice 6, rulings 2, 3)."""

    def coverage_audit(self, partition_key: str) -> CoverageAudit: ...

    def set_coverage_verified(self, verified: bool) -> None: ...


class QueryEmbeddingError(Exception):
    """The index could not obtain a usable query embedding."""


class IndexAdapter(Protocol):
    """Closed three-operation protocol. The index never authorises
    anything — every result is a candidate for the caller to reconcile
    against the catalogue."""

    def project(
        self, state: ProjectedFactState
    ) -> FactProjected | ProjectionFailed: ...

    def search(
        self,
        query: str,
        limit: int,
        partition_keys: tuple[str, ...],
        *,
        classifications: frozenset[Classification],
        trust: frozenset[TrustClass],
        at: datetime,
    ) -> tuple[UUID, ...]:
        """Candidate fact identities only.

        ``query`` is opaque UTF-8 within the I-30 8 KiB bound, passed
        unparsed — Cairn owns no query syntax. ``partition_keys`` is the
        request scope's ancestry chain; an adapter that ignores it is
        exactly what I-79 defends against, which is why honouring it is a
        performance property and not a security one.

        ``limit`` is a **fetch bound, not a return cap** (P-48 as amended,
        10 August 2026). It bounds the work an adapter asks of each
        partition; the adapter then returns every deduplicated candidate
        it found, applying no cross-partition truncation and no ranking.
        Ranking and budget are I-82's, at the reconciliation layer, and
        the caller already treats this bound as owed nothing by the
        adapter. An adapter that truncates is deciding candidate
        membership, which is upstream of everything reconciliation
        orders — with an ancestry chain fetched in order, truncation lets
        the realm root starve the request's own scope. This paragraph
        exists because its absence let exactly that ship through two
        reviews.

        ``classifications``, ``trust`` and ``at`` are what the caller may
        read: its clearance, its trust filters and the time asked about. An
        adapter that cuts at ``limit`` makes the cut over such facts alone,
        so that no other fact takes a place. Reconciliation still decides
        what is disclosed.

        ``QueryEmbeddingError`` identifies failure to embed the query so
        PostgreSQL Retrieve can continue with the catalogue and Attic.
        """
        ...

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        """Remove the named partitions, or everything for ``None``.

        Exists solely for the P-45 rebuild. Nothing in the serving path
        may call it.
        """
        ...
