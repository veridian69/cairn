"""Reconciled retrieval: the I-77 ``Retrieve`` command and its P-42 pipeline.

The pipeline order is frozen and mirrors I-66's seam order: authenticate
(the caller's job — an ``Actor`` arrives resolved), authorise, validate
values and limits, screen the query, fan out to the index and — when
exact evidence is enabled — to Attic, reconcile every candidate against
the authoritative catalogue, then order and budget. Neither adapter is
trusted: ``IndexAdapter.search`` returns bare fact identities and
``AtticAdapter.search`` bare evidence identities, and nothing is disclosed
until the catalogue confirms the fact exists, sits on the request scope's
ancestry chain, passes the trust filters, fits under the derived
classification ceiling and is visible on both I-81 temporal axes.
PostgreSQL also matches words in eligible catalogue facts during the
disclosure read. Every source shares the catalogue's disclosure gate.

Unlike the three mutation commands there is no idempotency key and no
writer gate (I-27's read rule, the P-28 ``read-audit-events`` precedent):
the pipeline takes read connections only, and the single write is the
allow event recording the read. That event records the requested scope,
the authorising grant, the disclosed fact identities (the counts) and a
fingerprint of the request's filter parameters — never the query text,
which is screened caller content under I-31 and appears in no stored row,
log or audit byte.

An undelivered projection outbox row means a fact has yet to be indexed.
A query embedding failure leaves the catalogue and Attic available.
Answering such a request emits a safe log event with a closed code and
increments an unlabelled counter. Other index failures answer
``dependency_unavailable`` with the after-delay retry class, also when their
denial cannot be recorded, which is then logged. A store that
is unreachable or fenced leaves as itself, at whichever step it is found,
with no denial event and no write attempted (I-104).
A candidate naming an identity the catalogue has never held is evidence
of index corruption rather than lag, so it increments the ``stale_index``
metric and emits a safe log event carrying only the candidate UUID and the
correlation id (P-47) — an operator signal, never a wire failure, and never
a probe a caller could distinguish from an ordinary discard. A candidate
whose stored row the value layer refuses is *not* that signal: its identity
exists, so what it evidences is catalogue corruption, which offline
verification (I-48) owns; it is discarded silently like every other
unreconcilable candidate.
"""

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from cairn.authority import lexical
from cairn.authority.credentials import CLEARANCE_ORDER, GrantOperation
from cairn.authority.custody import (
    CustodyValueError,
    FactProvenance,
    IngestedProvenance,
    PromotedProvenance,
)
from cairn.authority.gate import (
    AUTHORISATION_DENIED_MESSAGE as _AUTHORISATION_DENIED_MESSAGE,
)
from cairn.authority.gate import INVALID_REQUEST_MESSAGE as _INVALID_REQUEST_MESSAGE
from cairn.authority.gate import NOT_FOUND_MESSAGE as _NOT_FOUND_MESSAGE
from cairn.authority.gate import SECRET_REJECTED_MESSAGE as _SECRET_REJECTED_MESSAGE
from cairn.authority.gate import Actor as Actor
from cairn.authority.gate import Fetch as _Fetch
from cairn.authority.gate import fetch_from as _fetch_from
from cairn.authority.gate import instance_denial_draft as _instance_denial_draft
from cairn.authority.gate import instance_id as _instance_id
from cairn.authority.gate import realm_draft as _realm_draft
from cairn.authority.gate import realm_exists as _realm_exists
from cairn.authority.grants import GrantRecord, is_live, is_scope_prefix
from cairn.authority.mutations import (
    _realm_fingerprint,
    _scope_shape_failure,
    _sorted_grants,
    _stored_scope,
    _stored_timestamp,
)
from cairn.catalogue.audit import (
    ActionKind,
    AuditDraft,
    AuditValueError,
    Classification,
    Outcome,
    Scope,
    TrustClass,
)
from cairn.catalogue.store import (
    CatalogueStore,
    StoreError,
    StoreFenced,
    StoreUnavailable,
)
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import (
    AuditReceipt,
    CatalogueTransactions,
    FailureCode,
    FailureDetail,
    Rejected,
    RetryClass,
    StableFailure,
)
from cairn.evidence.adapter import AtticAdapter, SearchPaging
from cairn.evidence.reconciliation import (
    DisclosedEvidence,
    ScopeDirection,
    reconcile_evidence,
)
from cairn.operations.metrics import Metrics
from cairn.projection.adapter import IndexAdapter, QueryEmbeddingError
from cairn.projection.partition import canonical_partition, canonical_segments_json
from cairn.runtime.logging import LogEvent, QueryEmbeddingCode, SafeLogger
from cairn.screening import (
    POLICY_VERSION,
    SecretScreen,
    audit_reason_code,
    first_finding,
)

_RETRIEVE = "retrieve"

# I-30: the retrieval query is opaque UTF-8, 1 byte to 8 KiB after encoding.
MAX_QUERY_BYTES = 8192
# P-42: the budget is a positive integer of bytes, bounded by the I-30
# assertion ceiling — sixteen maximal 64 KiB fact bodies. An unbounded wire
# integer is not acceptable, and a larger budget could never be consumed.
MAX_BUDGET_BYTES = 1_048_576

# I-80: empty trust filters mean validated only, per spec §6.4. Candidate
# and failed-approach facts are returned only when named explicitly.
_DEFAULT_TRUST_FILTERS = frozenset({TrustClass.VALIDATED})

# The derived ceiling travels as an order for comparison against stored
# classifications; evidence reconciliation takes a Classification, so this
# inverts CLEARANCE_ORDER once rather than at each call.
_CLEARANCE_BY_ORDER = {order: value for value, order in CLEARANCE_ORDER.items()}

# Domain separation for the request fingerprint, by the partition-key
# derivation's precedent: another Cairn digest over the same bytes can
# never share this namespace.
_FINGERPRINT_DOMAIN = b"cairn.retrieve.request/v1\x00"

_DEPENDENCY_UNAVAILABLE_MESSAGE = "Dependency unavailable."


# --- command and result (closed, frozen; I-77) -------------------------------


@dataclass(frozen=True, slots=True)
class Retrieve:
    scope: Scope
    query: str
    budget: int
    trust_filters: frozenset[TrustClass] = frozenset()
    as_of: datetime | None = None


@dataclass(frozen=True, slots=True)
class RetrievedFact:
    """Exactly the I-67 stored fields, nothing invented for the wire.

    ``provenance`` is the stored columns in their two lawful forms:
    ``IngestedProvenance`` for ingested facts, ``PromotedProvenance`` for
    promoted ones.

    ``invalidated_at`` is present only where an invalidation row exists
    **and is visible at the request's** ``as_of`` (P-42), which in v0.1
    means it is never present on a hit. I-79 discards any fact whose
    invalidation the request can see, so a surviving hit's invalidation
    is always in the request's future, and disclosing it would let a
    point-in-time read learn something recorded after the instant it
    asked about. The field stays in the closed hit shape because I-77
    froze that shape as the I-67 stored fields; a later version that
    checks an invalidation's own scope and clearance before disclosing it
    would fill this in without changing the wire.
    """

    fact_id: UUID
    body: str
    scope: Scope
    classification: Classification
    trust: TrustClass
    provenance: FactProvenance
    valid_from: datetime | None
    valid_to: datetime | None
    recorded_at: datetime
    invalidated_at: datetime | None


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    """``budget_exhausted`` means assembly stopped because the next fact in
    the deterministic order would not fit — "there was more", as distinct
    from "that is everything" (I-82)."""

    hits: tuple[RetrievedFact, ...]
    budget_consumed: int
    budget_exhausted: bool


@dataclass(frozen=True, slots=True)
class UnrecordedRejected(Rejected):
    """A dependency failure whose denial could not be recorded, so there is
    no receipt. Never a refusal over authority, which fails closed."""

    audit_receipt: None = None  # type: ignore[assignment]


# --- the pipeline ------------------------------------------------------------


def retrieve(
    store: CatalogueStore,
    transactions: CatalogueTransactions,
    actor: Actor,
    command: Retrieve,
    *,
    index: IndexAdapter | None,
    screen: SecretScreen,
    correlation_id: UUID,
    clock: Callable[[], datetime],
    attic: AtticAdapter | None = None,
    metrics: Metrics | None = None,
    logger: SafeLogger | None = None,
) -> RetrievalResult | Rejected:
    effective_at = clock()
    scope = command.scope

    # Read A, admission: every check before the fan-out, in one read that
    # closes before the index is asked or any audit is written. A retrieve
    # holds at most one store connection at a time (slice 5, design note
    # 4, decision 5). Only values leave it: the admitting grant and ceiling
    # (PostgreSQL slice 6, design note 3a, decision 1).
    admission = _admit_retrieve(
        store,
        actor,
        command,
        effective_at=effective_at,
        index_enabled=index is not None,
        screen=screen,
        correlation_id=correlation_id,
    )
    if isinstance(admission, _Refusal):
        return transactions.reject(admission.draft, admission.failure)
    # The value checks prove index is present past this point.
    assert index is not None
    as_of = command.as_of if command.as_of is not None else effective_at
    trust_filters = (
        command.trust_filters if command.trust_filters else _DEFAULT_TRUST_FILTERS
    )

    # P-42: fan out with the partition keys of the request scope's
    # ancestry chain, the realm root through the request scope itself.
    # The limit is the budget: a disclosed fact costs at least one body
    # byte, so no query can disclose more than ``budget`` facts — a
    # deterministic bound owed nothing by the adapter. The index is told
    # A's ceiling, the trust filters and the time, so that a fact admission
    # would refuse on one of them takes no place under that limit; read D
    # still decides what is disclosed. No read is open.
    # On PostgreSQL a query embedding failure leaves catalogue words and
    # the Attic available. Other index failures are audited against the
    # admitting grant and end the request, but an outage of the store is not
    # audited (I-104). A BaseException propagates.
    degraded: QueryEmbeddingCode | None = None
    index_failed = False
    try:
        candidates = index.search(
            command.query,
            command.budget,
            _ancestry_partitions(scope),
            classifications=frozenset(
                level
                for level in Classification
                if CLEARANCE_ORDER[level] <= admission.ceiling
            ),
            trust=trust_filters,
            at=as_of,
        )
    except (StoreUnavailable, StoreFenced):
        raise
    except Exception as error:
        candidates = ()
        if isinstance(error, QueryEmbeddingError):
            degraded = _embedding_code(error)
        else:
            index_failed = True
    if index_failed:
        # Outside the handler: whatever leaves the audit write must not hold
        # the index's error, which may carry the query.
        return _refused(
            transactions,
            _deny(
                actor,
                scope,
                admission.grant_id,
                correlation_id,
                "index_unavailable",
                code=FailureCode.DEPENDENCY_UNAVAILABLE,
                message=_DEPENDENCY_UNAVAILABLE_MESSAGE,
                retry=RetryClass.AFTER_DELAY,
            ),
            logger,
        )
    unique = tuple(dict.fromkeys(candidates))

    # P-43: the second retrieval modality. Attic returns evidence
    # identities; each is reconciled by the frozen I-69 rule under A's
    # ceiling, before any fetch, and only the reconciled identities leave:
    # read D maps them to the facts of their assertions, which face the
    # identical I-79/I-80/I-81 filters below. Payload bytes never reach
    # the wire — I-77's hit shape is the stored fact fields, and I-82
    # counts fact bodies — so what the modality contributes is reach, not
    # a second kind of disclosure.
    evidence_ids: tuple[UUID, ...] = ()
    if attic is not None:
        refused: _Refusal | None = None
        try:
            evidence_ids = _attic_candidates(
                store,
                attic,
                scope=scope,
                query=command.query,
                limit=command.budget,
                ceiling=admission.ceiling,
                metrics=metrics,
                logger=logger,
            )
        except StoreError as error:
            if isinstance(error, StoreUnavailable):
                raise
            refused = _store_refusal(
                actor, scope, admission.grant_id, correlation_id, error
            )
        if refused is not None:
            return _refused(transactions, refused, logger)

    # Read D, disclosure: grants, ceiling and invalidations re-evaluated at
    # the request time; this one snapshot governs every candidate and the
    # allow audit (note 3a, decisions 1 to 3).
    disclosure = _disclose(
        store,
        actor,
        command,
        effective_at=effective_at,
        as_of=as_of,
        trust_filters=trust_filters,
        admission=admission,
        index_ids=unique,
        evidence_ids=evidence_ids,
        correlation_id=correlation_id,
    )
    if isinstance(disclosure, _Refusal):
        return _refused(transactions, disclosure, logger)
    authorising, ceiling = disclosure.grant_id, disclosure.ceiling
    stored, present = disclosure.stored, disclosure.present

    # P-47: an identity the catalogue has never held is evidence of index
    # corruption, not lag — an operator signal, never a wire failure, and
    # the served response is unchanged. Emitted per unique candidate in the
    # adapter's own order, carrying only the UUID and the correlation id.
    for candidate in unique:
        if candidate not in present:
            if metrics is not None:
                metrics.observe_stale_index()
            if logger is not None:
                logger.emit(
                    LogEvent.STALE_INDEX_CANDIDATE,
                    transport=None,
                    candidate_id=candidate,
                    correlation_id=correlation_id,
                )

    if disclosure.unreadable and logger is not None:
        logger.emit(
            LogEvent.FACT_BODY_UNREADABLE,
            level=logging.WARNING,
            transport=None,
            correlation_id=correlation_id,
        )

    admitted = [
        _disclosed(fact, as_of)
        for fact in stored
        if _admitted(fact, scope, ceiling, trust_filters, as_of)
    ]
    hits, consumed, exhausted = _assemble(admitted, command.budget)

    allow_draft = replace(
        _realm_draft(
            realm_id=scope.realm,
            actor=actor,
            grant_id=authorising,
            action_kind=ActionKind.DATA,
            action_code=_RETRIEVE,
            requested_scope=scope,
            outcome=Outcome.ALLOW,
            reason_code="retrieval_completed",
            correlation_id=correlation_id,
            affected_fact_ids=tuple(sorted((hit.fact_id for hit in hits), key=str)),
        ),
        # The filters, correlatably but without disclosure: the closed I-54
        # event value has no field that could carry them in the clear, and
        # the fingerprint is the trade the record makes when the alternative
        # is recording nothing. Never the query (I-31).
        safe_request_fingerprint=_request_fingerprint(command),
    )
    transactions.append_audit(allow_draft)

    # Answered without search by meaning. Only once the allow
    # is recorded, and outside the handler, so that no exception is active
    # if the log write itself fails. The reason is in the log line only.
    if degraded is not None:
        if metrics is not None:
            metrics.observe_retrieve_semantic_degraded()
        if logger is not None:
            logger.emit(
                LogEvent.RETRIEVE_SEMANTIC_DEGRADED,
                transport=None,
                adapter_code=degraded.value,
                correlation_id=correlation_id,
            )

    return RetrievalResult(
        hits=hits, budget_consumed=consumed, budget_exhausted=exhausted
    )


_EMBEDDING_CODES = {code.value: code for code in QueryEmbeddingCode}


def _embedding_code(error: QueryEmbeddingError) -> QueryEmbeddingCode:
    """The error's closed code, or ``query_embedding_unrecognised``: only an
    exact ``str`` is looked up, so nothing of the error is called or kept."""
    code = getattr(error, "code", None)
    known = _EMBEDDING_CODES.get(code) if type(code) is str else None
    return known or QueryEmbeddingCode.QUERY_EMBEDDING_UNRECOGNISED


# --- authorisation and validation --------------------------------------------


@dataclass(frozen=True, slots=True)
class _Refusal:
    """A refusal decided in the admitting read and carried out of it whole:
    the audit draft and the stable failure the denial helpers build, which
    ``transactions.reject`` appends once the read has closed. ``cause`` is
    a store failure that reaches the caller as itself (``_refused``)."""

    draft: AuditDraft
    failure: StableFailure
    cause: StoreError | None = None


@dataclass(frozen=True, slots=True)
class _Admission:
    """What an admission carries out of its read: the first covering grant
    in the deterministic order, which the audit names, and the maximum
    read clearance across every covering grant, the I-80 ceiling."""

    grant_id: UUID
    ceiling: int


def _admit_retrieve(
    store: CatalogueStore,
    actor: Actor,
    command: Retrieve,
    *,
    effective_at: datetime,
    index_enabled: bool,
    screen: SecretScreen,
    correlation_id: UUID,
) -> _Refusal | _Admission:
    """Every check before the fan-out, in one read and in P-42's order:
    scope shape, realm, covering live grants, values, the screen, pending
    projection work. It writes nothing and calls no adapter."""
    scope = command.scope

    # Caller-supplied scope shape settled before the scope is used anywhere,
    # including in the event recording its own refusal — the mutation
    # commands' rule, applied to the read. Pure, so settled before any
    # connection; its refusal reads the instance identity in a read of its
    # own.
    shape_failure = _scope_shape_failure(scope)
    if shape_failure is not None:
        fingerprint = _realm_fingerprint(scope.realm)
        with store.read() as connection:
            identity = _instance_id(_fetch_from(connection))
        return _reject_instance(
            identity,
            actor,
            correlation_id,
            shape_failure,
            fingerprint=fingerprint,
        )

    with store.read() as connection:
        fetch = _fetch_from(connection)
        if not _realm_exists(fetch, scope.realm):
            return _reject_instance(
                _instance_id(fetch),
                actor,
                correlation_id,
                "realm_not_found",
                code=FailureCode.NOT_FOUND,
                message=_NOT_FOUND_MESSAGE,
                fingerprint=_realm_fingerprint(scope.realm),
            )

        # I-77: a live retrieve grant whose scope covers the request scope
        # under is_scope_prefix. Every covering grant is kept, not just the
        # first: I-80's classification ceiling is the maximum read_clearance
        # across them, while the first in the deterministic order is the one
        # the audit event names — the same one every evaluation of identical
        # state would name.
        grants = _sorted_grants(fetch, actor.principal_id, scope.realm)
        covering = _covering_retrieve_grants(grants, scope, effective_at)
        if not covering:
            # Instance chain, by the data-plane rule the mutation commands
            # follow: a refusal decided before the actor is proven to have
            # standing may not touch (or meter) a realm chain.
            return _reject_instance(
                _instance_id(fetch),
                actor,
                correlation_id,
                "retrieve_grant_not_held",
                code=FailureCode.AUTHORISATION_DENIED,
                message=_AUTHORISATION_DENIED_MESSAGE,
                fingerprint=_realm_fingerprint(scope.realm),
            )
        authorising = covering[0]
        ceiling = max(CLEARANCE_ORDER[grant.read_clearance] for grant in covering)

        value_failure = _value_failure(command, index_enabled=index_enabled)
        if value_failure is not None:
            return _deny(
                actor, scope, authorising.grant_id, correlation_id, value_failure
            )

        # I-31: the query is screened caller content — screened here, after
        # value validation bounds the scan and before any remote call.
        finding = first_finding(screen, (("query", command.query),))
        if finding is not None:
            return _screen_denial(
                finding.rule,
                finding.field_path,
                actor,
                scope,
                authorising.grant_id,
                correlation_id,
            )

        return _Admission(authorising.grant_id, ceiling)


@dataclass(frozen=True, slots=True)
class _Disclosure:
    """What read D carries out: its own first covering grant and ceiling,
    the candidates' stored state, all sources merged, and the index
    candidates the catalogue holds at all (P-47's present set), and whether
    a fact that would be admitted has a body that cannot be read."""

    grant_id: UUID
    ceiling: int
    stored: tuple[RetrievedFact, ...]
    present: frozenset[UUID]
    unreadable: bool


def _disclose(
    store: CatalogueStore,
    actor: Actor,
    command: Retrieve,
    *,
    effective_at: datetime,
    as_of: datetime,
    trust_filters: frozenset[TrustClass],
    admission: _Admission,
    index_ids: tuple[UUID, ...],
    evidence_ids: tuple[UUID, ...],
    correlation_id: UUID,
) -> _Refusal | _Disclosure:
    """Read D (PostgreSQL slice 6, design note 3a, decisions 1 to 3). The
    caller's covering grants are evaluated again at the request time, as A
    evaluated them; with none left the caller is refused exactly as an
    ungranted caller is refused in A. Value and screening checks run in A.
    This read loads index candidates and maps reconciled Attic evidence
    to facts, so a fact committed,
    invalidated or hidden since A is judged by this snapshot alone.
    PostgreSQL also scans the ancestry chain for eligible word matches.

    If D's ceiling is lower than A's, the Attic's whole contribution is
    dropped: its evidence was chosen under A's ceiling, and dropping only
    the now-hidden items would leave a count signal about them where one
    took a place (note 3a, decision 3). The loss is deliberate; a retry
    finds what was lost.

    A store failure here is recorded as one ``catalogue_unavailable``
    denial, against this read's grant once it is known and the admitting
    grant before that. The word scan's failure is answered as
    ``dependency_unavailable``; any other reaches the caller unchanged. An
    outage (``StoreUnavailable``, or ``StoreFenced``, which is no
    ``StoreError``) leaves unrecorded, the word scan's included (I-104)."""
    scope = command.scope
    grant_id = admission.grant_id

    try:
        with store.read() as connection:
            fetch = _fetch_from(connection)
            grants = _sorted_grants(fetch, actor.principal_id, scope.realm)
            covering = _covering_retrieve_grants(grants, scope, effective_at)
            if not covering:
                return _reject_instance(
                    _instance_id(fetch),
                    actor,
                    correlation_id,
                    "retrieve_grant_not_held",
                    code=FailureCode.AUTHORISATION_DENIED,
                    message=_AUTHORISATION_DENIED_MESSAGE,
                    fingerprint=_realm_fingerprint(scope.realm),
                )
            grant_id = covering[0].grant_id
            ceiling = max(CLEARANCE_ORDER[grant.read_clearance] for grant in covering)
            # A fact whose body cannot be read is left out and logged;
            # ``cairn verify`` names it.
            stored, present, unreadable = _load_facts(fetch, index_ids)
            if evidence_ids and ceiling >= admission.ceiling:
                # The present-set is the index modality's stale-index signal
                # (P-47) and means nothing here: these identities came from the
                # catalogue's own join in this snapshot.
                mapped, _, more = _load_facts(
                    fetch, _assertion_fact_ids(fetch, evidence_ids)
                )
                unreadable += more
                # Deduplicated against what the index modality loaded: a fact
                # both modalities reach is one hit costing its body once.
                from_index = {fact.fact_id for fact in stored}
                stored = stored + tuple(
                    fact for fact in mapped if fact.fact_id not in from_index
                )
            seen = {fact.fact_id for fact in stored}
            try:
                word_facts, _, more = _load_facts(
                    fetch,
                    tuple(
                        identity
                        for identity in _ancestry_fact_ids(fetch, scope)
                        if identity not in seen
                    ),
                )
            except StoreError as error:
                if isinstance(error, StoreUnavailable):
                    raise
                # A refusal leaves read D before retrieve writes its audit.
                return _store_refusal(actor, scope, grant_id, correlation_id)
            unreadable += more
            stored += tuple(
                fact
                for fact in word_facts
                if _admitted(fact, scope, ceiling, trust_filters, as_of)
                and lexical.overlap(fact.body, command.query) > 0
            )
    except StoreError as error:
        if isinstance(error, StoreUnavailable):
            raise
        return _store_refusal(actor, scope, grant_id, correlation_id, error)
    return _Disclosure(
        grant_id,
        ceiling,
        stored,
        present,
        any(_admitted(f, scope, ceiling, trust_filters, as_of) for f in unreadable),
    )


def _covering_retrieve_grants(
    grants: Sequence[GrantRecord], scope: Scope, at: datetime
) -> tuple[GrantRecord, ...]:
    return tuple(
        grant
        for grant in grants
        if grant.realm_id == scope.realm
        and GrantOperation.RETRIEVE in grant.operations
        and is_scope_prefix(grant.segments, scope.segments)
        and is_live(grant, at)
    )


def _value_failure(command: Retrieve, *, index_enabled: bool) -> str | None:
    # P-48: with no index configured, refused before any work — the honest
    # answer, because no retry will ever help, which is exactly what a 503
    # would falsely promise. Mirrors I-69's evidence_disabled.
    if not index_enabled:
        return "retrieval_disabled"
    if type(command.query) is not str or not command.query:
        return "invalid_query"
    try:
        query_bytes = len(command.query.encode("utf-8"))
    except UnicodeEncodeError:
        # A lone surrogate. The exception holds the query; it ends here.
        return "invalid_query"
    if query_bytes > MAX_QUERY_BYTES:
        return "query_too_large"
    if (
        type(command.budget) is not int
        or command.budget < 1
        or command.budget > MAX_BUDGET_BYTES
    ):
        return "invalid_budget"
    if type(command.trust_filters) is not frozenset or any(
        type(value) is not TrustClass for value in command.trust_filters
    ):
        return "invalid_trust_filter"
    if command.as_of is not None and (
        type(command.as_of) is not datetime
        or command.as_of.tzinfo is None
        or command.as_of.utcoffset() is None
    ):
        return "invalid_timestamp"
    if command.as_of is not None:
        # The request fingerprint writes the time in UTC.
        try:
            command.as_of.astimezone(UTC)
        except OverflowError:
            return "invalid_timestamp"
    return None


def _ancestry_partitions(scope: Scope) -> tuple[str, ...]:
    return tuple(
        canonical_partition(
            scope.realm, canonical_segments_json(scope.segments[:depth])
        )
        for depth in range(len(scope.segments) + 1)
    )


def _attic_candidates(
    store: CatalogueStore,
    attic: AtticAdapter,
    *,
    scope: Scope,
    query: str,
    limit: int,
    ceiling: int,
    metrics: Metrics | None,
    logger: SafeLogger | None,
) -> tuple[UUID, ...]:
    """The P-43 modality: Attic candidates reconciled as evidence. Only the
    reconciled evidence identities are returned, never the payload bytes;
    read D maps them to the facts of their assertions (PostgreSQL slice 6,
    design note 3a, decision 1).

    The evidence gate is ``AT_OR_ABOVE`` per P-43 as amended 9 August 2026:
    evidence at the request scope or an ancestor is in reach (`EVIDENCE-01`),
    descendant, sibling and cross-realm evidence is not (`EVIDENCE-02`), and
    unknown, stale and above-clearance candidates are discarded by the same
    I-69 checks that serve `EVIDENCE-03`. Running it in the same direction
    as the I-79 fact filters is what makes the two gates compose to the
    ancestry chain rather than intersect to the request scope alone.

    The ceiling passed to reconciliation is the derived I-80 ceiling of
    read A, so evidence is never fetched above what the caller's grants
    admitted. Each mapped fact then faces the identical fact filters under
    D's ceiling: two independent enforcement points, exactly as I-80 pins
    for classification.

    A reconciled record with no assertion — external-custody evidence, which
    P-43's "only exact evidence is in Attic" does not cover, since a hostile
    adapter may name any identity it likes — maps to no facts and is simply
    dropped. Its payload never reaches the wire either way.

    The serving Attic uses ``SearchPaging`` to apply the cap after
    eligibility. Injected adapters with only the basic search interface
    return a bounded batch for reconciliation.
    """

    def reconciled(
        candidates: Sequence[UUID], most: int | None = None
    ) -> tuple[DisclosedEvidence, ...]:
        return reconcile_evidence(
            store,
            attic,
            realm_id=scope.realm,
            segments=scope.segments,
            read_clearance=_CLEARANCE_BY_ORDER[ceiling],
            candidates=candidates,
            scope_direction=ScopeDirection.AT_OR_ABOVE,
            metrics=metrics,
            logger=logger,
            most=most,
        )

    if isinstance(attic, SearchPaging):
        disclosed = _paged_evidence(attic, query, limit, reconciled)
    else:
        try:
            candidates = attic.search(query, limit)
        except Exception:
            # An Attic outage narrows recall; it must not fail a retrieval
            # the index modality can already answer. The evidence path logs
            # its own failures per candidate; a failed search has no
            # candidate to name.
            return ()
        disclosed = reconciled(candidates) if candidates else ()
    return tuple(evidence.evidence_id for evidence in disclosed)


# Matches per Attic page (PR 5.4b), whatever the caller's budget: one
# larger search and admission read traded against many small ones. With
# pages the size of a one-byte budget, many hidden matches cost a search
# each; at 256 they cost one search and one admission read per 256 matches,
# and the all-rejected test in test_retrieval.py pins
# the store reads per page. A larger page checks more catalogue records
# up front (realm, scope and clearance still precede every fetch), so an
# unreadable record later in a page can log an operator line that a
# smaller page would not have reached.
_ATTIC_PAGE = 256


def _paged_evidence(
    attic: SearchPaging,
    query: str,
    limit: int,
    reconciled: Callable[[Sequence[UUID], int], tuple[DisclosedEvidence, ...]],
) -> tuple[DisclosedEvidence, ...]:
    """The first ``limit`` matches that survive reconciliation, in payload
    id order (PR 5.4b): pages of ``_ATTIC_PAGE`` matches, each reconciled
    as one search's candidates are, fetching only until ``limit`` have
    survived, and stopping then or when a page comes back short. That is
    what one capped search returns when nothing the caller may not see
    matches, so such a match cannot displace one it may see.

    The scan is bounded once, before the first page, by the highest
    payload id that then has a search row, in a read of its own (0 when
    the table is empty, which means no page at all); every page stops at
    that ceiling. So a payload id above the ceiling is never seen by this
    request and cannot extend the scan. Membership below the ceiling is
    not frozen: each page is a fresh read, so a payload under the ceiling
    that gains its search row while the scan runs, ahead of the cursor,
    can still be a candidate. A row with no vector counts towards the
    ceiling and matches nothing.
    Each page is then a search read and one admission read of its own, and
    none is held across another or across a fetch. The work is pages of
    ``_ATTIC_PAGE`` over the matching payloads up to the bound, with no cap
    on pages, since a cap would let hidden matches displace a visible one
    again. A candidate the catalogue checks reject (unknown, another realm,
    out of scope, above the ceiling) is never fetched; the fetches are at
    most ``limit`` plus the admitted candidates met on the way whose
    payload is absent, fails to fetch or does not match its digest. A
    search that fails, for the bound or on any page, is a failed search:
    the modality contributes nothing, as when the one search of an Attic
    without paging fails, not whatever the earlier pages found."""
    found: list[DisclosedEvidence] = []
    try:
        through = attic.search_bound()
    except Exception:
        return ()
    after = 0
    while len(found) < limit and after < through:
        try:
            page = attic.search_after(query, _ATTIC_PAGE, after, through)
        except Exception:
            return ()
        if page:
            candidates = [identity for _, identity in page]
            found.extend(reconciled(candidates, limit - len(found)))
        if len(page) < _ATTIC_PAGE:
            break
        after = page[-1][0]
    return tuple(found)


def _assertion_fact_ids(
    fetch: _Fetch, evidence_ids: tuple[UUID, ...]
) -> tuple[UUID, ...]:
    """``evidence_records.assertion_id`` → ``facts.assertion_id``, once each,
    in a deterministic order, in chunks of ``_SELECT_CHUNK`` identities: a
    broad Attic query can admit more than one statement may bind. Ordering
    here is courtesy only — I-82 re-orders every admitted fact by
    ``recorded_at`` before assembly — but a stable input keeps the
    pipeline's intermediate values reproducible."""
    found: set[UUID] = set()
    for start in range(0, len(evidence_ids), _SELECT_CHUNK):
        chunk = evidence_ids[start : start + _SELECT_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        rows = fetch(
            "SELECT facts.fact_id FROM facts JOIN evidence_records "
            "ON evidence_records.assertion_id = facts.assertion_id "
            f"WHERE evidence_records.evidence_id IN ({placeholders}) "
            "ORDER BY facts.fact_id",
            [str(evidence_id) for evidence_id in chunk],
        )
        found.update(UUID(cast(str, row[0])) for row in rows)
    return tuple(sorted(found, key=str))


def _assemble(
    admitted: list[RetrievedFact], budget: int
) -> tuple[tuple[RetrievedFact, ...], int, bool]:
    """I-82 ordering and budgeting: ``recorded_at`` ascending with the
    fact-identity tiebreak, then whole facts appended until the next in that
    order would exceed the remaining budget — assembly stops there, so a
    later, smaller fact is never smuggled past the one that stopped it, and
    no fact body is ever split. The exhausted flag is exactly "assembly
    stopped for budget"."""
    ordered = sorted(admitted, key=lambda fact: (fact.recorded_at, str(fact.fact_id)))
    hits: list[RetrievedFact] = []
    consumed = 0
    exhausted = False
    for fact in ordered:
        cost = len(fact.body.encode("utf-8"))
        if consumed + cost > budget:
            exhausted = True
            break
        hits.append(fact)
        consumed += cost
    return tuple(hits), consumed, exhausted


def _request_fingerprint(command: Retrieve) -> bytes:
    document = {
        "budget": command.budget,
        "trust_filters": sorted(value.value for value in command.trust_filters),
        "as_of": (
            None if command.as_of is None else canonical_timestamp(command.as_of)
        ),
    }
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(_FINGERPRINT_DOMAIN + encoded.encode("utf-8")).digest()


# --- the catalogue read path -------------------------------------------------

# Chunking bounds the candidate
# reads far under every deployed limit.
_SELECT_CHUNK = 400


def _ancestry_fact_ids(fetch: _Fetch, scope: Scope) -> tuple[UUID, ...]:
    """Every fact identity on the ancestry chain, for read D's word scan."""
    segments = tuple(
        canonical_segments_json(scope.segments[:depth])
        for depth in range(len(scope.segments) + 1)
    )
    placeholders = ",".join("?" for _ in segments)
    rows = fetch(
        f"SELECT fact_id FROM facts WHERE realm_id = ? AND scope_segments IN ({placeholders})",
        (scope.realm, *segments),
    )
    try:
        return tuple(UUID(cast(str, row[0])) for row in rows)
    except (AttributeError, ValueError):
        pass
    raise StoreError("store_value_unreadable")


def _load_candidates(
    fetch: _Fetch,
    fact_ids: tuple[UUID, ...],
    may_read: Callable[[RetrievedFact], bool],
) -> tuple[tuple[RetrievedFact, ...], frozenset[UUID]]:
    """``_load_facts`` for a read that needs every body it asks for: one that
    is not valid UTF-8 fails the read if the caller ``may_read`` its fact.
    Otherwise the fact is not among the loaded, so that the caller is refused
    as for any fact it may not read and does not learn that this one exists."""
    loaded, present, unreadable = _load_facts(fetch, fact_ids)
    if any(may_read(fact) for fact in unreadable):
        raise StoreError("store_value_unreadable")
    return loaded, present


def _load_facts(
    fetch: _Fetch, fact_ids: tuple[UUID, ...]
) -> tuple[tuple[RetrievedFact, ...], frozenset[UUID], tuple[RetrievedFact, ...]]:
    """The stored state of every candidate the catalogue knows, the set
    of identities it holds at all, and apart from the first the facts whose
    body is not valid UTF-8, each with an empty body in its place. An empty
    body is never stored, and no caller may disclose or rank one: they are
    given so that a caller can count them, or use what is not the body.

    The set is what separates P-47's two cases: an identity outside it has
    never been in the catalogue — the stale-index signal — while a row the
    value layer refuses is *present* but unreconcilable, so it is discarded
    silently and left to offline verification (I-48), which owns catalogue
    corruption reporting.
    """
    loaded: list[RetrievedFact] = []
    unreadable: list[RetrievedFact] = []
    present: set[UUID] = set()
    scopes: dict[tuple[str, str], Scope] = {}
    for start in range(0, len(fact_ids), _SELECT_CHUNK):
        chunk = fact_ids[start : start + _SELECT_CHUNK]
        placeholders = ",".join("?" * len(chunk))
        parameters = [str(fact_id) for fact_id in chunk]
        invalidations: dict[str, str] = {
            cast(str, row[0]): cast(str, row[1])
            for row in fetch(
                "SELECT fact_id, invalidated_at FROM fact_invalidations "
                f"WHERE fact_id IN ({placeholders})",
                parameters,
            )
        }
        rows = fetch(
            # As octets, so that one damaged body fails neither the statement
            # nor the other facts' rows.
            "SELECT fact_id, realm_id, scope_segments, cairn.octets(body), trust, "
            "classification, assertion_id, derived_from, promoted_by, "
            "evidence_id, valid_from, valid_to, recorded_at "
            f"FROM facts WHERE fact_id IN ({placeholders})",
            parameters,
        )
        for row in rows:
            present.add(UUID(cast(str, row[0])))
            try:
                body = cast(bytes, row[3]).decode("utf-8")
            except UnicodeDecodeError:
                body = ""
            try:
                fact = _stored_fact(row, body, invalidations, scopes)
            except (CustodyValueError, AuditValueError):
                continue
            (loaded if body else unreadable).append(fact)
    return tuple(loaded), frozenset(present), tuple(unreadable)


def _stored_fact(
    row: tuple[object, ...],
    body: str,
    invalidations: dict[str, str],
    scopes: dict[tuple[str, str], Scope],
) -> RetrievedFact:
    (
        fact_id,
        realm_id,
        scope_segments,
        _,
        trust,
        classification,
        assertion_id,
        derived_from,
        promoted_by,
        evidence_id,
        valid_from,
        valid_to,
        recorded_at,
    ) = cast(
        tuple[
            str,
            str,
            str,
            bytes,
            str,
            str,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
            str,
        ],
        row,
    )
    # Only the scope and the timestamps go through reading guards; the rest
    # use the catalogue values directly. ck_facts_provenance_form pins
    # the two lawful column forms, so the branch below is exhaustive.
    provenance: FactProvenance
    if assertion_id is not None:
        provenance = IngestedProvenance(assertion_id=UUID(assertion_id))
    else:
        provenance = PromotedProvenance(
            derived_from=UUID(cast(str, derived_from)),
            promoted_by=UUID(cast(str, promoted_by)),
            evidence_id=UUID(cast(str, evidence_id)),
        )
    invalidated_at = invalidations.get(fact_id)
    key = (realm_id, scope_segments)
    scope = scopes.get(key)
    if scope is None:
        # Every row with the same stored scope shares its validated value.
        scope = _stored_scope(realm_id, scope_segments)
        scopes[key] = scope
    return RetrievedFact(
        fact_id=UUID(fact_id),
        body=body,
        scope=scope,
        classification=Classification(classification),
        trust=TrustClass(trust),
        provenance=provenance,
        valid_from=None if valid_from is None else _stored_timestamp(valid_from),
        valid_to=None if valid_to is None else _stored_timestamp(valid_to),
        recorded_at=_stored_timestamp(recorded_at),
        invalidated_at=(
            None if invalidated_at is None else _stored_timestamp(invalidated_at)
        ),
    )


def _admitted(
    fact: RetrievedFact,
    scope: Scope,
    ceiling: int,
    trust_filters: frozenset[TrustClass],
    as_of: datetime,
) -> bool:
    """The I-79 fact filters: ancestry, trust, ceiling and both temporal
    axes. Every refusal is a silent discard — no public failure discloses
    what an index candidate turned out to be."""
    if fact.scope.realm != scope.realm:
        return False
    # SCOPE-01's inherited-ancestor rule: a fact is visible at its own scope
    # and every descendant, so the fact's scope must prefix the request's.
    if not is_scope_prefix(fact.scope.segments, scope.segments):
        return False
    if fact.trust not in trust_filters:
        return False
    if CLEARANCE_ORDER[fact.classification] > ceiling:
        return False
    # I-81 world validity: as_of within [valid_from, valid_to), null-open.
    if fact.valid_from is not None and as_of < fact.valid_from:
        return False
    if fact.valid_to is not None and as_of >= fact.valid_to:
        return False
    # I-81 belief validity: recorded at or before as_of, not yet invalidated.
    if as_of < fact.recorded_at:
        return False
    if fact.invalidated_at is not None and as_of >= fact.invalidated_at:
        return False
    return True


def _disclosed(fact: RetrievedFact, as_of: datetime) -> RetrievedFact:
    """P-42: hide an invalidation the request's ``as_of`` cannot see.

    Stated as the visibility predicate rather than as an unconditional
    null, even though ``_admitted`` above guarantees every survivor falls
    into the hidden case: the rule is "disclose what was believed at
    ``as_of``", and writing the rule rather than its current consequence
    keeps this correct if the filters ever change. The fact keeps its real
    invalidation state until here, because that is what ``_admitted``
    filters on — only the disclosed copy forgets it.
    """
    if fact.invalidated_at is not None and as_of < fact.invalidated_at:
        return replace(fact, invalidated_at=None)
    return fact


# --- denial helpers ----------------------------------------------------------


def _reject_instance(
    identity: str,
    actor: Actor,
    correlation_id: UUID,
    reason_code: str,
    *,
    code: FailureCode = FailureCode.INVALID_REQUEST,
    message: str = _INVALID_REQUEST_MESSAGE,
    fingerprint: bytes | None = None,
) -> _Refusal:
    """A refusal with no realm chain to record it on, by the mutation
    commands' rule: no refusal decided before the actor is proven to have
    standing may touch — or meter — a realm chain. ``identity`` is the
    instance's, read in the admitting snapshot or, for a scope-shape
    refusal, in a read of its own."""
    draft = _instance_denial_draft(
        identity,
        actor,
        _RETRIEVE,
        reason_code,
        correlation_id,
        action_kind=ActionKind.DATA,
        safe_request_fingerprint=fingerprint,
    )
    failure = StableFailure(
        code=code,
        safe_message=message,
        correlation_id=correlation_id,
        retry=RetryClass.NEVER,
    )
    return _Refusal(draft, failure)


def _deny(
    actor: Actor,
    scope: Scope,
    grant_id: UUID,
    correlation_id: UUID,
    reason_code: str,
    *,
    code: FailureCode = FailureCode.INVALID_REQUEST,
    message: str = _INVALID_REQUEST_MESSAGE,
    retry: RetryClass = RetryClass.NEVER,
) -> _Refusal:
    draft = _realm_draft(
        realm_id=scope.realm,
        actor=actor,
        grant_id=grant_id,
        action_kind=ActionKind.DATA,
        action_code=_RETRIEVE,
        requested_scope=scope,
        outcome=Outcome.DENY,
        reason_code=reason_code,
        correlation_id=correlation_id,
    )
    failure = StableFailure(
        code=code,
        safe_message=message,
        correlation_id=correlation_id,
        retry=retry,
    )
    return _Refusal(draft, failure)


def _store_refusal(
    actor: Actor,
    scope: Scope,
    grant_id: UUID,
    correlation_id: UUID,
    cause: StoreError | None = None,
) -> _Refusal:
    refusal = _deny(
        actor,
        scope,
        grant_id,
        correlation_id,
        "catalogue_unavailable",
        code=FailureCode.DEPENDENCY_UNAVAILABLE,
        message=_DEPENDENCY_UNAVAILABLE_MESSAGE,
        retry=RetryClass.AFTER_DELAY,
    )
    return replace(refusal, cause=cause)


def _refused(
    transactions: CatalogueTransactions, refusal: _Refusal, logger: SafeLogger | None
) -> Rejected:
    """Records the refusal and answers it. A refusal over authority whose
    denial cannot be recorded fails closed: the audit write's failure leaves.
    A dependency failure keeps its own outcome instead, its ``cause`` raised
    or its stable failure returned, and the audit write's failure is logged
    by its class name alone."""
    if refusal.failure.code is not FailureCode.DEPENDENCY_UNAVAILABLE:
        return transactions.reject(refusal.draft, refusal.failure)
    receipt: AuditReceipt | None = None
    unrecorded: str | None = None
    try:
        receipt = transactions.append_audit(refusal.draft)
    except Exception as error:
        unrecorded = type(error).__name__
    if unrecorded is not None and logger is not None:
        with suppress(Exception):  # A failed log write is no answer either.
            logger.emit(
                LogEvent.RETRIEVE_DENIAL_UNRECORDED,
                level=logging.ERROR,
                transport=None,
                exception_type=unrecorded,
                correlation_id=refusal.failure.correlation_id,
            )
    if refusal.cause is not None:
        raise refusal.cause
    if receipt is None:
        return UnrecordedRejected(refusal.failure)
    return Rejected(failure=refusal.failure, audit_receipt=receipt)


def _screen_denial(
    rule: str,
    field_path: str,
    actor: Actor,
    scope: Scope,
    grant_id: UUID,
    correlation_id: UUID,
) -> _Refusal:
    """The retrieval secret denial, by the custody commands' I-74 shape: the
    event's reason_code names the rule and nothing else; the field path
    travels back to the caller in ``detail`` and never into the chain."""
    draft = _realm_draft(
        realm_id=scope.realm,
        actor=actor,
        grant_id=grant_id,
        action_kind=ActionKind.DATA,
        action_code=_RETRIEVE,
        requested_scope=scope,
        outcome=Outcome.DENY,
        reason_code=audit_reason_code(rule),
        correlation_id=correlation_id,
    )
    failure = StableFailure(
        code=FailureCode.SECRET_REJECTED,
        safe_message=_SECRET_REJECTED_MESSAGE,
        correlation_id=correlation_id,
        retry=RetryClass.NEVER,
        detail=FailureDetail(policy=POLICY_VERSION, rule=rule, field_path=field_path),
    )
    return _Refusal(draft, failure)
