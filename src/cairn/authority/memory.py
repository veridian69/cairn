"""Attributed shared memory with current-authority history and immutable opinions.

Recall, recall pages and suggest rank through cairn.authority.recall_pipeline
(``fused/v2`` when the staged PostgreSQL source answered, else
``fused/v1``): identifier, body-word and, when a semantic source answers,
body-vector lists, fused by a convex
combination of normalised scores (v2) or by reciprocal rank (v1), ties newest
then UUID. ``_score`` (content-token
overlap, a 0.5 semantic bonus, recency in (0, 0.25]) now only fills the
relevance score of facts that ``history`` discloses. A graded request pins a
catalogue read view before grants and body checks; it does not promise
current-at-response authority or a cross-store transaction. There is no age
cutoff, usage reinforcement or mutation on recall. Catalogue candidates remain
available when an optional semantic index is absent, behind, or returns opaque
UUID order. By default (relevant_only) a fact is eligible, whatever its age,
when it shares an identifier with the query, qualifies as a semantic member,
or shares a word: on fused/v2 a content token held by few facts in scope, on
fused/v1 a raw word when a grading source answered, otherwise a content
token. PostgreSQL requires a place in the bounded vector list for
semantic membership. Legacy evidence can confer membership beyond that depth.
Recall pages freeze the resulting ranking for continuations.
Budgets count the sum of canonical JSON bytes of disclosed records (not envelope
punctuation). Facts are admitted before bounded relationship context; exact
per-fact flags disclose visible disagreements and omissions without vetoing facts.
"""

import hashlib
import json
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
from enum import Enum
from typing import cast
from uuid import UUID

from cairn.authority import descriptor_cache, lexical, recall_pipeline, semantic_ranking
from cairn.authority.credentials import CLEARANCE_ORDER, GrantOperation
from cairn.authority.custody import (
    CustodyValueError,
    FactProvenance,
    IngestedProvenance,
    PromotedProvenance,
    SourceType,
    validate_reason,
)
from cairn.authority.gate import (
    SECRET_REJECTED_MESSAGE,
    Actor,
    Fetch,
    fetch_from,
    instance_denial_draft,
    instance_id,
    realm_draft,
    secret_detail,
)
from cairn.authority.grants import GrantRecord, find_authorising_grant, is_scope_prefix
from cairn.authority.housekeeping_types import Suggest, SuggestionResult
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_types import (
    MAX_EXCERPT_SEARCH_BYTES,
    MAX_FACT_SUPERSEDES,
    MAX_HISTORY_RECORDS,
    MAX_HIT_BYTES,
    MAX_OMITTED_FOLDED,
    MAX_SOURCE_PRINCIPALS,
    MIN_HIT_BYTES,
    RECALL_DETAILS,
    RECALL_INTENTS,
    Disagree,
    History,
    MemoryCorrection,
    MemoryDescriptors,
    MemoryDisagreement,
    MemoryExcerpt,
    MemoryFact,
    MemoryFactRecord,
    MemoryHistory,
    MemoryResolution,
    Recall,
    RecallOmitted,
    RecallResult,
    RelationshipRecorded,
    Resolve,
)
from cairn.authority.mutations import (
    _scope_shape_failure,
    _sorted_grants,
    _stored_scope,
)
from cairn.authority.retrieval import (
    _SELECT_CHUNK,
    MAX_BUDGET_BYTES,
    MAX_QUERY_BYTES,
    RetrievedFact,
    _admitted,
    _ancestry_partitions,
    _covering_retrieve_grants,
    _load_candidates,
    _load_facts,
)
from cairn.catalogue import descriptors as descriptor_rules
from cairn.catalogue.audit import (
    ActionKind,
    AuditValueError,
    Classification,
    Outcome,
    Scope,
    TrustClass,
)
from cairn.catalogue.errors import CatalogueStorageError
from cairn.catalogue.store import (
    CatalogueStore,
    StoreConnection,
    StoreError,
    Utf8Text,
)
from cairn.catalogue.timestamps import canonical_timestamp, parse_timestamp
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    FailureCode,
    FailureDetail,
    MutationOutcome,
    MutationReceipt,
    MutationRejection,
    Rejected,
    RetryClass,
    StableFailure,
    _GuardedTransaction,
    _MutationTransaction,
)
from cairn.projection.adapter import IndexAdapter
from cairn.projection.models import EmbeddingRecipe
from cairn.projection.partition import canonical_segments_json
from cairn.projection.semantic_evidence import (
    INVALID_EVIDENCE_CODE,
    SemanticEvidence,
    SemanticEvidenceSource,
    StagedEvidenceSource,
    StatementEvidenceSource,
)
from cairn.runtime.logging import LogEvent, SafeLogger
from cairn.screening import SecretScreen, audit_reason_code, first_finding

__all__ = [
    "CairnMemory",
    "Disagree",
    "History",
    "MemoryCorrection",
    "MemoryDisagreement",
    "MemoryFact",
    "MemoryFactRecord",
    "MemoryHistory",
    "MemoryResolution",
    "Recall",
    "RecallResult",
    "RelationshipRecorded",
    "Resolve",
]
_ALL_TRUST = frozenset(TrustClass)
_SEMANTIC_LIMIT = 256
_AssertionRow = tuple[str, str, str, str, str, str]
_PreparedOrigin = tuple[FactProvenance | None, _AssertionRow | None]
_PreparedProvenance = dict[
    UUID, _PreparedOrigin | ValueError | CatalogueStorageError | StoreError
]


def _default(value: object) -> object:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return canonical_timestamp(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, frozenset):
        return sorted(value)
    raise TypeError(type(value).__name__)


def _json(value: object) -> bytes:
    return json.dumps(
        value,
        default=_default,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def _size(
    value: MemoryFact
    | MemoryCorrection
    | MemoryDisagreement
    | MemoryResolution
    | MemoryDescriptors,
) -> int:
    return len(_json(memory_value(value)))


def _min_excerpt_size(hit: MemoryFact, body_bytes: int) -> int:
    """A lower bound on the disclosed size of ``hit`` as any excerpt: empty
    text and one-digit offsets are the least an excerpt can cost."""
    return _size(replace(hit, excerpt=MemoryExcerpt("", 0, 0), body_bytes=body_bytes))


def _cut(
    hit: MemoryFact, query: str, limit: int, room: int, allowance: int
) -> tuple[MemoryFact | None, int]:
    """``hit`` with its body replaced by the best window when the body is
    longer than ``limit``, otherwise ``hit`` unchanged; and the body bytes
    the search for that window takes, 0 without one.

    No hit and 0 when the excerpt could not fit ``room`` bytes whatever the
    query: the budget skips it, and no window is searched. No hit and more
    than ``allowance`` when the search would take more than that: it is not
    made, and whether the excerpt would fit is unknown."""
    encoded = hit.fact.body.encode("utf-8")
    if len(encoded) <= limit:
        return hit, 0
    least = _min_excerpt_size(hit, len(encoded))
    if least > room or (
        # Read the body only when its shortest window could decide.
        least + limit > room
        and least + lexical.shortest_window(hit.fact.body, limit) > room
    ):
        return None, 0
    if len(encoded) > allowance:
        return None, len(encoded)
    start, end = lexical.best_window(hit.fact.body, query, limit)
    return replace(
        hit,
        excerpt=MemoryExcerpt(encoded[start:end].decode("utf-8"), start, end),
        body_bytes=len(encoded),
    ), len(encoded)


def _settle(hit: MemoryFact, query: str) -> MemoryFact:
    """``hit`` with the edges of its excerpt, if it has one, moved to
    boundaries near them. Never larger than ``hit``."""
    if hit.excerpt is None:
        return hit
    body = hit.fact.body
    start, end = lexical.settle_window(body, query, hit.excerpt.start, hit.excerpt.end)
    text = body.encode("utf-8")[start:end].decode("utf-8")
    return replace(hit, excerpt=MemoryExcerpt(text, start, end))


def _score(fact: RetrievedFact, now: datetime, query: str, semantic: bool) -> float:
    age_days = max(0.0, (now - fact.recorded_at).total_seconds() / 86400)
    shared = lexical.overlap(fact.body, query)
    bonus = 0.5 if semantic else 0.0
    return shared + bonus + 0.25 / (1 + age_days / 30)


def _visible(
    scope: Scope, classification: Classification, request: Scope, ceiling: int
) -> bool:
    return (
        scope.realm == request.realm
        and is_scope_prefix(scope.segments, request.segments)
        and CLEARANCE_ORDER[classification] <= ceiling
    )


def _can_read(fact: RetrievedFact, scope: Scope, ceiling: int, now: datetime) -> bool:
    return fact.recorded_at <= now and _visible(
        fact.scope, fact.classification, scope, ceiling
    )


def _evidence(
    fetch: Fetch, identity: UUID, scope: Scope, ceiling: int, now: datetime
) -> Classification | None:
    rows = fetch(
        "SELECT realm_id, scope_segments, classification, recorded_at FROM evidence_records WHERE evidence_id = ?",
        (str(identity),),
    )
    if not rows:
        return None
    realm, segments, classification, recorded = cast(tuple[str, str, str, str], rows[0])
    level = Classification(classification)
    return (
        level
        if _visible(_stored_scope(realm, segments), level, scope, ceiling)
        and parse_timestamp(recorded) <= now
        else None
    )


def _fact_origin(
    fetch: Fetch, fact: RetrievedFact, scope: Scope, ceiling: int, now: datetime
) -> tuple[FactProvenance | None, str | None]:
    source = fact
    seen: set[UUID] = set()
    while isinstance(source.provenance, PromotedProvenance):
        link = source.provenance
        if source.fact_id in seen or len(seen) >= MAX_HISTORY_RECORDS:
            break
        seen.add(source.fact_id)
        readable, _, unreadable = _load_facts(fetch, (link.derived_from,))
        # Only the parent's provenance is used, never its body.
        loaded = readable or unreadable
        if (
            not loaded
            or not _can_read(loaded[0], scope, ceiling, now)
            or _evidence(fetch, link.evidence_id, scope, ceiling, now) is None
        ):
            return None, None
        source = loaded[0]
    assertion_id = (
        str(source.provenance.assertion_id)
        if isinstance(source.provenance, IngestedProvenance)
        else None
    )
    return fact.provenance, assertion_id


def _load_assertion_rows(
    fetch: Fetch, assertion_ids: Iterable[str]
) -> dict[str, _AssertionRow]:
    ids = tuple(dict.fromkeys(assertion_ids))
    found: dict[str, _AssertionRow] = {}
    for start in range(0, len(ids), _SELECT_CHUNK):
        chunk = ids[start : start + _SELECT_CHUNK]
        slots = ",".join("?" for _ in chunk)
        for row in fetch(
            "SELECT assertion_id, principal_id, source_type, realm_id, scope_segments, "
            f"classification, recorded_at FROM assertions WHERE assertion_id IN ({slots})",
            chunk,
        ):
            found[cast(str, row[0])] = cast(_AssertionRow, row[1:])
    return found


def _history_pairs(
    fetch: Fetch, identity: UUID, scope: Scope, ceiling: int, now: datetime
) -> tuple[tuple[object, ...], ...]:
    """Apply disclosure before the traversal limit, so hidden fan-in cannot
    change the public exhaustion signal or displace an authorised neighbour."""
    ancestry = tuple(
        canonical_segments_json(scope.segments[:n])
        for n in range(len(scope.segments) + 1)
    )
    levels = tuple(
        level.value for level in Classification if CLEARANCE_ORDER[level] <= ceiling
    )
    scope_slots = ",".join("?" for _ in ancestry)
    level_slots = ",".join("?" for _ in levels)
    parameters: tuple[object, ...] = (
        scope.realm,
        *ancestry,
        *levels,
        canonical_timestamp(now),
    )

    def visible(alias: str) -> str:
        return f"{alias}.realm_id = ? AND {alias}.scope_segments IN ({scope_slots}) AND {alias}.classification IN ({level_slots}) AND {alias}.recorded_at <= ?"

    return fetch(
        f"SELECT i.fact_id, i.superseded_by FROM fact_invalidations i JOIN facts a ON a.fact_id = i.fact_id LEFT JOIN facts b ON b.fact_id = i.superseded_by "
        f"WHERE (i.fact_id = ? OR i.superseded_by = ?) AND i.invalidated_at <= ? AND {visible('a')} AND (i.superseded_by IS NULL OR ({visible('b')})) "
        "UNION "
        f"SELECT d.left_fact_id, d.right_fact_id FROM memory_disagreements d JOIN facts a ON a.fact_id = d.left_fact_id JOIN facts b ON b.fact_id = d.right_fact_id "
        f"WHERE (d.left_fact_id = ? OR d.right_fact_id = ?) AND {visible('d')} AND {visible('a')} AND {visible('b')} "
        # The second column is NULL for an invalidation with no successor.
        "ORDER BY 1, 2 NULLS FIRST LIMIT ?",
        (
            str(identity),
            str(identity),
            canonical_timestamp(now),
            *parameters,
            *parameters,
            str(identity),
            str(identity),
            *parameters,
            *parameters,
            *parameters,
            MAX_HISTORY_RECORDS + 1,
        ),
    )


def _stored_reason(octets: bytes) -> str | None:
    """None for one that is not valid UTF-8."""
    with suppress(UnicodeDecodeError):
        return octets.decode("utf-8")
    return None


def _fact_descriptors(
    connection: StoreConnection, fact_id: UUID
) -> MemoryDescriptors | None:
    """A fact's descriptors with their author."""
    rows = connection.execute(
        "SELECT d.descriptor, d.recorded_at, a.principal_id FROM fact_descriptors d "
        "JOIN facts f ON f.fact_id = d.fact_id "
        "JOIN assertions a ON a.assertion_id = f.assertion_id "
        "WHERE d.fact_id = ?",
        (str(fact_id),),
    ).fetchall()
    if not rows:
        return None
    raw, recorded_at, principal_id = rows[0]
    document = cast(dict[str, object], json.loads(bytes(cast(bytes, raw))))
    return MemoryDescriptors(
        fact_id,
        UUID(cast(str, principal_id)),
        cast("str | None", document.get("subject")),
        tuple(cast(list[str], document.get("questions", []))),
        tuple(cast(list[str], document.get("identifiers", []))),
        parse_timestamp(cast(str, recorded_at)),
    )


@dataclass(frozen=True, slots=True)
class _SearchKeys:
    """What ranking reads of one fact's descriptors, author and derived
    together: subjects and questions as one text, and identifiers. Search
    keys, never disclosed."""

    text: str
    identifiers: tuple[str, ...]


def _search_keys(
    connection: StoreConnection, allowed: frozenset[UUID], namespace: str
) -> dict[UUID, _SearchKeys]:
    """The descriptors of the facts in ``allowed`` and of no other fact
    (PostgreSQL only), read in the disclosure read after admission and the
    trust filter: the only fact identities either statement binds are the
    allowed set's, in chunks of the shared loader's size: every author row
    (``fact_descriptors``) and every derived row
    (``fact_derived_descriptors``) of a recipe in ``SEARCH_KEY_RECIPES``,
    treated alike. The database is asked for those recipes by name, so a row
    of any other is never fetched: one this release does not know (the
    verifier reports it), or ``statements/v1``, which holds no search keys and
    up to 8 KB a fact. A descriptor that does not parse as stored is skipped
    (the verifier reports it). Parsing goes through ``descriptor_cache`` under
    ``namespace`` (the realm), which returns exactly what parsing returns. A source whose subject and
    questions equal an earlier source's adds identifiers only."""
    if type(allowed) is not frozenset:
        raise TypeError("allowed must be a frozenset")
    ordered = sorted(allowed, key=lambda identity: identity.int)
    recipes = sorted(descriptor_rules.SEARCH_KEY_RECIPES)
    found: dict[UUID, list[tuple[str, bytes]]] = {}
    # Author first, then derived by recipe: a fixed order for the text.
    for start in range(0, len(ordered), _SELECT_CHUNK):
        chunk = [str(identity) for identity in ordered[start : start + _SELECT_CHUNK]]
        placeholders = ",".join("?" * len(chunk))
        for fact_id, raw in connection.execute(
            f"SELECT fact_id, descriptor FROM fact_descriptors WHERE fact_id IN ({placeholders})",
            chunk,
        ).fetchall():
            found.setdefault(UUID(cast(str, fact_id)), []).append(
                ("", bytes(cast(bytes, raw)))
            )
        for recipe in recipes:
            for fact_id, raw in connection.execute(
                f"SELECT fact_id, descriptor FROM fact_derived_descriptors WHERE recipe = ? AND fact_id IN ({placeholders})",
                (recipe, *chunk),
            ).fetchall():
                found.setdefault(UUID(cast(str, fact_id)), []).append(
                    (recipe, bytes(cast(bytes, raw)))
                )
    keys: dict[UUID, _SearchKeys] = {}
    for identity, described in found.items():
        if identity not in allowed:
            continue
        lines: list[str] = []
        named: dict[str, None] = {}
        # A source whose subject and questions repeat an earlier source's
        # (a derived copy of the author's, say) adds no text: the same
        # words are not counted twice.
        texts: set[tuple[str | None, tuple[str, ...]]] = set()
        for _source, raw in sorted(described, key=lambda pair: pair[0]):
            parsed = descriptor_cache.parsed(raw, namespace)
            if parsed is None:
                continue
            subject, questions, identifiers = parsed
            if (subject, questions) not in texts:
                texts.add((subject, questions))
                if subject is not None:
                    lines.append(subject)
                lines.extend(questions)
            named.update(dict.fromkeys(identifiers))
        if lines or named:
            keys[identity] = _SearchKeys("\n".join(lines), tuple(named))
    return keys


def _superseded(
    fetch: Fetch,
    identities: Iterable[UUID],
    scope: Scope,
    ceiling: int,
    now: datetime,
    *,
    cap: int = MAX_FACT_SUPERSEDES,
) -> dict[UUID, tuple[UUID, ...]]:
    """For each fact, the facts invalidated with it as their replacement, at
    or before ``now``, that the caller may see by history's rule; sorted, at
    most ``cap`` each (the lowest ids), never the fact itself. In the
    caller's disclosure snapshot, one read per chunk. A hidden predecessor is
    simply not listed."""
    ids = tuple(dict.fromkeys(str(identity) for identity in identities))
    ancestry = tuple(
        canonical_segments_json(scope.segments[:n])
        for n in range(len(scope.segments) + 1)
    )
    levels = tuple(
        level.value for level in Classification if CLEARANCE_ORDER[level] <= ceiling
    )
    timestamp = canonical_timestamp(now)
    visibility = (
        "a.realm_id = ? "
        f"AND a.scope_segments IN ({','.join('?' for _ in ancestry)}) "
        f"AND a.classification IN ({','.join('?' for _ in levels)}) "
        "AND a.recorded_at <= ?"
    )
    visible_values = (scope.realm, *ancestry, *levels, timestamp)
    found: dict[UUID, list[UUID]] = {}
    for start in range(0, len(ids), _SELECT_CHUNK):
        chunk = ids[start : start + _SELECT_CHUNK]
        rows = fetch(
            "SELECT r.fact_id, i.fact_id FROM facts r "
            "JOIN fact_invalidations i ON i.superseded_by = r.fact_id "
            "JOIN facts a ON a.fact_id = i.fact_id "
            f"WHERE r.fact_id IN ({','.join('?' for _ in chunk)}) "
            f"AND i.fact_id <> r.fact_id AND i.invalidated_at <= ? AND {visibility} "
            # The same visibility rule selects the inclusive upper bound on
            # the reverse index. If there are fewer visible IDs, every ID
            # that passes the outer filter fits under the maximum UUID.
            "AND i.fact_id <= COALESCE(("
            "SELECT p.fact_id FROM fact_invalidations p "
            "JOIN facts a ON a.fact_id = p.fact_id "
            "WHERE p.superseded_by = r.fact_id AND p.fact_id <> r.fact_id "
            f"AND p.invalidated_at <= ? AND {visibility} "
            "ORDER BY p.fact_id LIMIT ? OFFSET ?), ?) ORDER BY 1, 2",
            (
                *chunk,
                timestamp,
                *visible_values,
                timestamp,
                *visible_values,
                1,
                cap - 1,
                "ffffffff-ffff-ffff-ffff-ffffffffffff",
            ),
        )
        for replacement, predecessor in rows:
            found.setdefault(UUID(cast(str, replacement)), []).append(
                UUID(cast(str, predecessor))
            )
    return {identity: tuple(listed) for identity, listed in found.items()}


def _flag_context(
    fetch: Fetch,
    facts: list[MemoryFact],
    scope: Scope,
    ceiling: int,
    now: datetime,
    links: list[MemoryDisagreement],
    resolutions: list[MemoryResolution],
) -> list[MemoryFact]:
    """Exact visibility-filtered existential checks, returning no relationship
    bodies. Discovery is bounded separately; duplicates cannot enlarge Python
    materialisation here."""
    ancestry = tuple(
        canonical_segments_json(scope.segments[:n])
        for n in range(len(scope.segments) + 1)
    )
    levels = tuple(
        level.value for level in Classification if CLEARANCE_ORDER[level] <= ceiling
    )
    scope_slots = ",".join("?" for _ in ancestry)
    level_slots = ",".join("?" for _ in levels)
    visibility_parameters: tuple[object, ...] = (
        scope.realm,
        *ancestry,
        *levels,
        canonical_timestamp(now),
    )

    def visible(alias: str) -> str:
        return f"{alias}.realm_id = ? AND {alias}.scope_segments IN ({scope_slots}) AND {alias}.classification IN ({level_slots}) AND {alias}.recorded_at <= ?"

    link_ids = tuple(str(link.relationship_id) for link in links)
    resolution_ids = tuple(
        str(resolution.relationship_id) for resolution in resolutions
    )
    # An empty list leaves its clause true. A comparison, not a bare 1,
    # because PostgreSQL does not take an integer for a boolean.
    missing_link = (
        "1 = 1"
        if not link_ids
        else "d.relationship_id NOT IN (" + ",".join("?" for _ in link_ids) + ")"
    )
    missing_resolution = (
        "1 = 1"
        if not resolution_ids
        else "r.relationship_id NOT IN (" + ",".join("?" for _ in resolution_ids) + ")"
    )
    base = (
        "SELECT 1 FROM memory_disagreements d JOIN facts a ON a.fact_id = d.left_fact_id JOIN facts b ON b.fact_id = d.right_fact_id "
        f"WHERE (d.left_fact_id = ? OR d.right_fact_id = ?) AND {visible('d')} AND {visible('a')} AND {visible('b')}"
    )
    omitted = (
        f" AND ({missing_link} OR EXISTS ("
        "SELECT 1 FROM memory_resolutions r JOIN evidence_records e ON e.evidence_id = r.evidence_id "
        f"WHERE r.disagreement_id = d.relationship_id AND {missing_resolution} "
        f"AND r.classification IN ({level_slots}) AND r.recorded_at <= ? AND {visible('e')} LIMIT 1))"
    )
    result: list[MemoryFact] = []
    for fact in facts:
        identity = str(fact.fact.fact_id)
        parameters = (
            identity,
            identity,
            *visibility_parameters,
            *visibility_parameters,
            *visibility_parameters,
        )
        has_disagreement = bool(fetch(base + " LIMIT 1", parameters))
        incomplete = has_disagreement and bool(
            fetch(
                base + omitted + " LIMIT 1",
                (
                    *parameters,
                    *link_ids,
                    *resolution_ids,
                    *levels,
                    canonical_timestamp(now),
                    *visibility_parameters,
                ),
            )
        )
        result.append(
            replace(
                fact,
                has_disagreement=has_disagreement,
                disagreement_context_incomplete=incomplete,
            )
        )
    return result


@dataclass(frozen=True, slots=True)
class _Semantic:
    """What the index step hands the disclosure read: values only, never a
    connection, grant, ceiling or fact row (PostgreSQL slice 6, design note
    3, decision 2). ``ids`` are the prospective semantic members: the evidence's
    candidates when it validated, else the legacy index's answer.

    A staged source hands over ``prepared``, its checked
    request and query vector, instead of advice; the disclosure read adds
    ``scored``, its rows in that read's snapshot, and ``_candidates`` cuts
    them over the facts it admitted."""

    advice: SemanticEvidence | None
    ids: frozenset[UUID]
    degraded: bool
    prepared: object | None = None
    scored: object | None = None


@dataclass(slots=True)
class _Held:
    """The authority (grants and ceiling) a disclosure read's body used,
    for ``_disclosures`` to re-check after it. ``failed`` says that the
    body ended because a semantic read failed its transaction."""

    authority: object = None
    failed: bool = False


@dataclass(slots=True)
class _Candidates:
    """``ranked`` is the one fused ranking of the allowed set: its hits
    are the eligible facts in order, folded duplicates left out."""

    admitted: dict[UUID, RetrievedFact]
    allowed: set[UUID]
    catalogue_ids: tuple[UUID, ...]
    semantic_ids: set[UUID]
    ranked: recall_pipeline.Ranked
    semantic_degraded: bool
    # History intent only: the predecessors placed among the hits, loaded in
    # this same read and shown by history's rule; not eligible facts.
    predecessors: dict[UUID, RetrievedFact]
    # Facts that pass scope, clearance, time and the filters but whose stored body
    # is not valid UTF-8. They are in none of the above.
    unreadable: int


def _writers(
    fetch: Fetch,
    facts: Iterable[RetrievedFact],
    scope: Scope,
    ceiling: int,
    now: datetime,
) -> dict[UUID, UUID]:
    """The asserting principal of each ingested fact, where the caller may
    see the assertion by the rule ``_fact`` discloses it under; folding
    reads nothing the caller could not. A promoted fact has none here."""
    assertion_of = {
        fact.fact_id: str(fact.provenance.assertion_id)
        for fact in facts
        if isinstance(fact.provenance, IngestedProvenance)
    }
    rows = _load_assertion_rows(fetch, assertion_of.values())
    found: dict[UUID, UUID] = {}
    for fact_id, assertion_id in assertion_of.items():
        row = rows.get(assertion_id)
        if row is None:
            continue
        owner, _, realm, segments, classification, recorded = row
        if (
            _visible(
                _stored_scope(realm, segments),
                Classification(classification),
                scope,
                ceiling,
            )
            and parse_timestamp(recorded) <= now
        ):
            found[fact_id] = UUID(owner)
    return found


def _source_principals_valid(value: object) -> bool:
    return (
        type(value) is frozenset
        and len(value) <= MAX_SOURCE_PRINCIPALS
        and all(type(identity) is UUID for identity in value)
    )


class CairnMemory:
    def __init__(
        self,
        store: CatalogueStore,
        transactions: CatalogueTransactions,
        clock: Callable[[], datetime],
        uuid_factory: Callable[[], UUID],
        screen: SecretScreen,
        index: IndexAdapter | None = None,
        *,
        semantic_evidence: SemanticEvidenceSource | None = None,
        embedding_recipe: EmbeddingRecipe | None = None,
        logger: SafeLogger | None = None,
    ) -> None:
        self._store = store
        self._transactions = transactions
        self._clock = clock
        self._uuid_factory = uuid_factory
        self._screen = screen
        self._index = index
        self._semantic_evidence = semantic_evidence
        self._embedding_recipe = embedding_recipe
        self._logger = logger

    def _refuse(
        self,
        fetch: Fetch,
        actor: Actor,
        correlation_id: UUID,
        action: str,
        code: FailureCode = FailureCode.AUTHORISATION_DENIED,
        reason: str = "memory_authorisation_denied",
        *,
        scope: Scope | None = None,
        detail: FailureDetail | None = None,
    ) -> MutationRejection:
        # Supply scope only after _access establishes live retrieve standing
        # in this snapshot. No request bodies or hidden object IDs enter denials.
        messages = {
            FailureCode.AUTHORISATION_DENIED: "The requested operation is not authorised.",
            FailureCode.INVALID_REQUEST: "The request is invalid.",
            FailureCode.SECRET_REJECTED: SECRET_REJECTED_MESSAGE,
        }
        return MutationRejection(
            StableFailure(
                code, messages[code], correlation_id, RetryClass.NEVER, detail
            ),
            realm_draft(
                realm_id=scope.realm,
                actor=actor,
                grant_id=None,
                action_kind=ActionKind.DATA,
                action_code=action,
                requested_scope=scope,
                outcome=Outcome.DENY,
                reason_code=reason,
                correlation_id=correlation_id,
            )
            if scope is not None
            else instance_denial_draft(
                instance_id(fetch),
                actor,
                action,
                reason,
                correlation_id,
                action_kind=ActionKind.DATA,
            ),
        )

    def _access(
        self,
        fetch: Fetch,
        actor: Actor,
        scope: Scope,
        now: datetime,
        correlation_id: UUID,
        action: str,
    ) -> tuple[tuple[GrantRecord, ...], int]:
        if _scope_shape_failure(scope) is not None:
            raise self._refuse(
                fetch,
                actor,
                correlation_id,
                action,
                FailureCode.INVALID_REQUEST,
                "invalid_scope",
            )
        # No separate realm check: a grant names a stored realm (foreign key),
        # so a realm that does not exist has none and is refused by the same
        # statements as one the caller holds no grant in (I-105).
        try:
            grants = _sorted_grants(fetch, actor.principal_id, scope.realm)
        except (AuditValueError, CustodyValueError):
            raise self._refuse(fetch, actor, correlation_id, action) from None
        covering = _covering_retrieve_grants(grants, scope, now)
        if not covering:
            raise self._refuse(fetch, actor, correlation_id, action)
        return grants, max(CLEARANCE_ORDER[g.read_clearance] for g in covering)

    def _reject(self, error: MutationRejection) -> Rejected:
        return self._transactions.reject(error.denial_draft, error.failure)

    def _budget(
        self,
        fetch: Fetch,
        actor: Actor,
        budget: int,
        correlation_id: UUID,
        action: str,
        *,
        scope: Scope,
    ) -> None:
        if type(budget) is not int or not 1 <= budget <= MAX_BUDGET_BYTES:
            raise self._refuse(
                fetch,
                actor,
                correlation_id,
                action,
                FailureCode.INVALID_REQUEST,
                "invalid_budget",
                scope=scope,
            )

    def _screen_text(
        self,
        fetch: Fetch,
        actor: Actor,
        field_path: str,
        text: str,
        correlation_id: UUID,
        action: str,
        *,
        scope: Scope,
    ) -> None:
        finding = first_finding(self._screen, ((field_path, text),))
        if finding is not None:
            raise self._refuse(
                fetch,
                actor,
                correlation_id,
                action,
                FailureCode.SECRET_REJECTED,
                audit_reason_code(finding.rule),
                scope=scope,
                detail=secret_detail(finding),
            )

    def _prepare_provenance(
        self,
        fetch: Fetch,
        facts: Iterable[RetrievedFact],
        scope: Scope,
        ceiling: int,
        now: datetime,
    ) -> _PreparedProvenance:
        """Prepare attribution within the caller's disclosure snapshot."""
        origins: dict[UUID, tuple[FactProvenance | None, str | None]] = {}
        prepared: _PreparedProvenance = {}
        for fact in facts:
            try:
                origins[fact.fact_id] = _fact_origin(fetch, fact, scope, ceiling, now)
            except (ValueError, CatalogueStorageError, StoreError) as error:
                if isinstance(error, StoreError) and error.args != (
                    "store_value_unreadable",
                ):
                    raise
                # A page's byte budget may stop before this fact is rendered.
                prepared[fact.fact_id] = error
        rows = _load_assertion_rows(
            fetch,
            (identity for _, identity in origins.values() if identity is not None),
        )
        for fact_id, (provenance, identity) in origins.items():
            prepared[fact_id] = (
                provenance,
                None if identity is None else rows.get(identity),
            )
        return prepared

    def _fact(
        self,
        fetch: Fetch,
        fact: RetrievedFact,
        scope: Scope,
        ceiling: int,
        now: datetime,
        query: str = "",
        semantic: bool = False,
        *,
        relevance_score: float | None = None,
        prepared: _PreparedProvenance | None = None,
        supersedes: tuple[UUID, ...] = (),
    ) -> MemoryFact:
        principal = None
        source_type = None
        if prepared is None:
            provenance, assertion_id = _fact_origin(fetch, fact, scope, ceiling, now)
            assertion = None
            if assertion_id is not None:
                rows = fetch(
                    "SELECT principal_id, source_type, realm_id, scope_segments, classification, recorded_at FROM assertions WHERE assertion_id = ?",
                    (assertion_id,),
                )
                if rows:
                    assertion = cast(_AssertionRow, rows[0])
        else:
            origin = prepared[fact.fact_id]
            if isinstance(origin, (ValueError, CatalogueStorageError, StoreError)):
                raise origin
            provenance, assertion = origin
        if assertion is not None:
            owner, kind, realm, segments, classification, recorded = assertion
            if (
                _visible(
                    _stored_scope(realm, segments),
                    Classification(classification),
                    scope,
                    ceiling,
                )
                and parse_timestamp(recorded) <= now
            ):
                principal, source_type = UUID(owner), SourceType(kind)
            else:
                provenance = None
        score = (
            _score(fact, now, query, semantic)
            if relevance_score is None
            else relevance_score
        )
        values = {field.name: getattr(fact, field.name) for field in fields(fact)}
        values["provenance"] = provenance
        if fact.invalidated_at is not None and fact.invalidated_at > now:
            values["invalidated_at"] = None
        return MemoryFact(
            MemoryFactRecord(**values),
            principal,
            source_type,
            score,
            supersedes=supersedes,
        )

    def _links(
        self,
        fetch: Fetch,
        facts: dict[UUID, RetrievedFact],
        scope: Scope,
        ceiling: int,
        now: datetime,
        limit: int = MAX_HISTORY_RECORDS,
    ) -> tuple[list[MemoryDisagreement], list[MemoryResolution], bool, list[UUID]]:
        """The records, whether ``limit`` cut them, and the visible ones left
        out because their reason is not valid UTF-8. Each of those takes its
        place within ``limit``, and ``_flag_context`` finds it missing."""
        disagreements: list[MemoryDisagreement] = []
        resolutions: list[MemoryResolution] = []
        damaged: list[UUID] = []
        if not facts:
            return disagreements, resolutions, False, damaged
        ids = tuple(str(identity) for identity in facts)
        placeholders = ",".join("?" for _ in ids)
        identity_clause = f" AND left_fact_id IN ({placeholders}) AND right_fact_id IN ({placeholders})"
        # The scope in SQL too: a hidden row's reason is then never read, and
        # the row takes no place within the bound.
        ancestry = tuple(
            canonical_segments_json(scope.segments[:n])
            for n in range(len(scope.segments) + 1)
        )
        ancestry_slots = ",".join("?" for _ in ancestry)
        levels = tuple(
            level.value for level in Classification if CLEARANCE_ORDER[level] <= ceiling
        )
        level_slots = ",".join("?" for _ in levels)
        bound = " LIMIT ?"
        bounds = (limit + 1,)
        for row in fetch(
            f"SELECT relationship_id, realm_id, scope_segments, left_fact_id, right_fact_id, classification, principal_id, cairn.octets(reason), recorded_at FROM memory_disagreements WHERE realm_id = ? AND scope_segments IN ({ancestry_slots}){identity_clause} AND classification IN ({level_slots}) AND recorded_at <= ? ORDER BY relationship_id"
            + bound,
            (
                scope.realm,
                *ancestry,
                *ids,
                *ids,
                *levels,
                canonical_timestamp(now),
                *bounds,
            ),
        ):
            (
                identity,
                realm,
                segments,
                left,
                right,
                classification,
                owner,
                octets,
                recorded,
            ) = cast(tuple[str, str, str, str, str, str, str, bytes, str], row)
            link_scope = _stored_scope(realm, segments)
            if (
                UUID(left) not in facts
                or UUID(right) not in facts
                or not _visible(
                    link_scope, Classification(classification), scope, ceiling
                )
                or parse_timestamp(recorded) > now
            ):
                continue
            if len(disagreements) + len(resolutions) + len(damaged) >= limit:
                return disagreements, resolutions, True, damaged
            reason = _stored_reason(octets)
            if reason is None:
                damaged.append(UUID(identity))
                continue
            disagreement = MemoryDisagreement(
                UUID(identity),
                link_scope,
                UUID(left),
                UUID(right),
                Classification(classification),
                UUID(owner),
                reason,
                parse_timestamp(recorded),
            )
            disagreements.append(disagreement)
            for resolution in fetch(
                f"SELECT r.relationship_id, r.evidence_id, r.selected_fact_id, r.classification, r.principal_id, cairn.octets(r.reason), r.recorded_at FROM memory_resolutions r JOIN evidence_records e ON e.evidence_id = r.evidence_id WHERE r.disagreement_id = ? AND r.classification IN ({level_slots}) AND r.recorded_at <= ? AND e.realm_id = ? AND e.scope_segments IN ({ancestry_slots}) AND e.classification IN ({level_slots}) AND e.recorded_at <= ? ORDER BY r.relationship_id"
                + bound,
                (
                    identity,
                    *levels,
                    canonical_timestamp(now),
                    scope.realm,
                    *ancestry,
                    *levels,
                    canonical_timestamp(now),
                    *bounds,
                ),
            ):
                rid, evidence, selected, level, principal, why, at = cast(
                    tuple[str, str, str | None, str, str, bytes, str], resolution
                )
                if (
                    CLEARANCE_ORDER[Classification(level)] > ceiling
                    or parse_timestamp(at) > now
                    or _evidence(fetch, UUID(evidence), scope, ceiling, now) is None
                ):
                    continue
                if len(disagreements) + len(resolutions) + len(damaged) >= limit:
                    return disagreements, resolutions, True, damaged
                explanation = _stored_reason(why)
                if explanation is None:
                    damaged.append(UUID(rid))
                    continue
                resolutions.append(
                    MemoryResolution(
                        UUID(rid),
                        link_scope,
                        UUID(identity),
                        UUID(evidence),
                        None if selected is None else UUID(selected),
                        Classification(level),
                        UUID(principal),
                        explanation,
                        parse_timestamp(at),
                    )
                )
        return disagreements, resolutions, False, damaged

    def _report_damaged_links(
        self, relationships: Iterable[UUID], correlation_id: UUID
    ) -> None:
        """Tells the operator which records a read left out."""
        if self._logger is not None:
            for identity in relationships:
                self._logger.emit(
                    LogEvent.RELATIONSHIP_REASON_UNREADABLE,
                    level=logging.WARNING,
                    transport=None,
                    correlation_id=correlation_id,
                    relationship_id=identity,
                )

    def _report_unreadable(self, correlation_id: UUID) -> None:
        """Tells the operator that a read left out a damaged fact."""
        if self._logger is not None:
            self._logger.emit(
                LogEvent.FACT_BODY_UNREADABLE,
                level=logging.WARNING,
                transport=None,
                correlation_id=correlation_id,
            )

    def _semantic_failure(self, correlation_id: UUID) -> Callable[[], None]:
        """One closed event per request, including suggest's internal recalls."""
        reported = False

        def report() -> None:
            nonlocal reported
            if self._logger is not None and not reported:
                reported = True
                self._logger.emit(
                    LogEvent.RECALL_SEMANTIC_DEGRADED,
                    transport=None,
                    adapter_code=INVALID_EVIDENCE_CODE,
                    correlation_id=correlation_id,
                )

        return report

    def _semantic(
        self,
        query: str,
        scope: Scope,
        on_invalid: Callable[[], None],
        *,
        queue: bool = True,
    ) -> _Semantic:
        """The index step, called with no catalogue read open. A failure,
        the adapter's own timeout included, degrades recall lexically; a
        BaseException propagates."""
        if isinstance(self._semantic_evidence, StagedEvidenceSource):
            # Only the embedding happens here; the scoring and
            # the cut belong to the disclosure read (``_disclosure``).
            try:
                prepared = self._semantic_evidence.prepare_evidence(
                    query, _SEMANTIC_LIMIT, _ancestry_partitions(scope), queue=queue
                )
            except Exception:
                return _Semantic(None, frozenset(), True)
            return _Semantic(None, frozenset(), False, prepared)
        if self._semantic_evidence is not None:
            try:
                partitions = _ancestry_partitions(scope)
                advice = semantic_ranking.validate(
                    self._semantic_evidence.search_with_evidence(
                        query, _SEMANTIC_LIMIT, partitions
                    ),
                    query,
                    partitions,
                    recipe=self._embedding_recipe,
                )
            except Exception:
                # Failed advice has no usable payload, regardless of the cause.
                on_invalid()
                return _Semantic(None, frozenset(), True)
            return _Semantic(advice, frozenset(advice.candidate_ids), False)
        if self._index is not None:
            try:
                # An adapter handed to composition, never ``PostgresIndex``,
                # which is always the evidence source too. It is told of no
                # exclusion; admission alone decides.
                found = frozenset(
                    self._index.search(
                        query,
                        256,
                        _ancestry_partitions(scope),
                        classifications=frozenset(Classification),
                        trust=_ALL_TRUST,
                        at=self._clock(),
                    )
                )
            except Exception:
                # The external accelerator cannot make catalogue memory unavailable.
                return _Semantic(None, frozenset(), True)
            return _Semantic(None, found, False)
        return _Semantic(None, frozenset(), False)

    def _disclosures(
        self,
        semantic: _Semantic,
        recheck: Callable[[Fetch], tuple[tuple[GrantRecord, ...], int]],
        trust_filters: frozenset[TrustClass],
        now: datetime,
    ) -> Iterator[tuple[StoreConnection, _Semantic, _Held]]:
        """The disclosure read (read D), entered by ``for``: the loop body is
        read D's work, and it records in ``_Held`` the authority it used.

        A staged source's scoring runs first on read D's connection, so that
        grades, admission and disclosure share one REPEATABLE READ snapshot,
        and the cut to ``GRADE_LIMIT`` is made over the admitted facts alone.
        The source is told the clearance of that snapshot (``recheck``, asked
        there first: a refusal propagates), the trust filters and ``now``, so
        that it scores no fact admission would refuse on one of them;
        admission itself is unchanged and decides what is disclosed.
        A read connection has no savepoint and a failed
        statement fails its transaction, so a failure entering this read or
        scoring in it ends the read before anything else is asked, as the
        index's own read failed on main, and a fresh read discloses
        lexically, marked degraded; that fresh read's own failure propagates.
        The same holds for the statement read, which follows admission and so
        runs in the body: ``_candidates`` answers None, the body sets
        ``_Held.failed`` and goes round again, and nothing of it is kept.

        That snapshot predates the scoring, so after the body, before any
        publication or allow audit, ``recheck`` asks current authority in a
        short fresh read; a refusal there propagates as read D's would have.
        If the authority differs from the one the body used, the body runs
        once more in a fresh read, lexically and marked degraded, under the
        authority current then, as main's read D would have. Other sources
        enter one read, as before."""
        source = self._semantic_evidence
        if semantic.prepared is not None and isinstance(source, StagedEvidenceSource):
            held = _Held()
            scored: object = None
            with ExitStack() as stack:
                try:
                    connection = stack.enter_context(self._store.read())
                    _, ceiling = recheck(fetch_from(connection))
                    scored = source.scored_evidence(
                        connection,
                        semantic.prepared,
                        classifications=frozenset(
                            level
                            for level in Classification
                            if CLEARANCE_ORDER[level] <= ceiling
                        ),
                        trust=trust_filters or _ALL_TRUST,
                        at=now,
                    )
                except MutationRejection:
                    raise
                except Exception:
                    scored = None
                if scored is not None:
                    yield connection, replace(semantic, scored=scored), held
            if scored is not None and not held.failed:
                with self._store.read() as connection:
                    current = recheck(fetch_from(connection))
                if current == held.authority:
                    return
            semantic = _Semantic(None, frozenset(), True)
        with self._store.read() as connection:
            yield connection, semantic, _Held()

    def _candidates(
        self,
        fetch: Fetch,
        scope: Scope,
        query: str,
        ceiling: int,
        now: datetime,
        trust_filters: frozenset[TrustClass],
        semantic: _Semantic,
        *,
        on_invalid: Callable[[], None],
        relevant_only: bool,
        intent: str | None = None,
        fold: bool = True,
        predecessors: bool = False,
        source_principals: frozenset[UUID] = frozenset(),
        connection: StoreConnection,
    ) -> _Candidates | None:
        """Admitted, filtered candidates and their fused ranking, in
        the disclosure read: the catalogue scan and the index's answer are
        joined against this one snapshot, and every list is computed over
        the allowed set only. ``connection`` is the disclosure read's own,
        on which PostgreSQL reads the allowed set's descriptors and, with
        statement vectors on, the best facts' statement vectors. None when
        that last read failed: the transaction may be failed too, so the
        caller must ask nothing more on it (``_disclosures``)."""
        # source_time reads this module's visibility rules, so it imports this one.
        from cairn.authority.source_time import written_by

        # Query every ancestral partition, never a recency-limited prefix.
        # Only identities are materialised here; the shared loader chunks SQL.
        segments = tuple(
            canonical_segments_json(scope.segments[:n])
            for n in range(len(scope.segments) + 1)
        )
        placeholders = ",".join("?" for _ in segments)
        ids = tuple(
            UUID(cast(str, row[0]))
            for row in fetch(
                f"SELECT fact_id FROM facts WHERE realm_id = ? AND scope_segments IN ({placeholders})",
                (scope.realm, *segments),
            )
        )
        semantic_ids = set(semantic.ids)
        semantic_degraded = semantic.degraded
        advice = semantic.advice
        catalogue_ids = ids
        grade_ids = (
            ()
            if advice is None
            else tuple(g.fact_id for p in advice.partitions for g in p.grades)
        )
        ids = tuple(dict.fromkeys((*ids, *semantic_ids, *grade_ids)))
        loaded, _, damaged = _load_facts(fetch, ids)
        # Counted by the rule that admits a readable fact, so the count says
        # nothing of a fact the caller may not read.
        unreadable = {
            f.fact_id: f
            for f in damaged
            if _admitted(f, scope, ceiling, trust_filters or _ALL_TRUST, now)
        }
        admitted = {
            f.fact_id: f
            for f in loaded
            if _admitted(
                f,
                scope,
                ceiling,
                _ALL_TRUST,
                now,
            )
        }
        allowed = {
            identity
            for identity, f in admitted.items()
            if not trust_filters or f.trust in trust_filters
        }
        if source_principals:
            # Before the vector cut, every list, every statistic and every
            # count: another author's fact takes no place in any of them.
            written = written_by(
                fetch,
                (*(admitted[identity] for identity in allowed), *unreadable.values()),
                source_principals,
                scope,
                ceiling,
                now,
            )
            allowed &= written
            unreadable = {i: f for i, f in unreadable.items() if i in written}
        source = self._semantic_evidence
        staged = False
        if semantic.scored is not None and isinstance(source, StagedEvidenceSource):
            staged = True
            # The cut to GRADE_LIMIT runs over the facts this
            # snapshot admitted, so an excluded fact takes no place. Every
            # identity it can name is one of them, so nothing more loads.
            recorded = {i: admitted[i].recorded_at for i in allowed}
            scored = semantic.scored
            if isinstance(source, StatementEvidenceSource):
                try:
                    scored = source.statement_evidence(
                        connection, scored, frozenset(allowed), recorded
                    )
                except Exception:
                    # The caller sees semantic_degraded; the operator needs
                    # the event, or a lost privilege degrades every recall
                    # with no trace.
                    on_invalid()
                    return None
            try:
                partitions = _ancestry_partitions(scope)
                advice = semantic_ranking.validate(
                    source.admitted_evidence(scored, frozenset(allowed), recorded),
                    query,
                    partitions,
                    recipe=self._embedding_recipe,
                    postgres_recall=True,
                )
            except Exception:
                # Malformed evidence can fail before a closed validator error.
                on_invalid()
                advice = None
                semantic_degraded = True
            else:
                semantic_ids = set(advice.candidate_ids)
        grades: dict[UUID, float] = {}
        # Only the staged PostgreSQL source supplies pooled grades.
        pooled: dict[UUID, float] | None = {} if staged else None
        if advice is not None:
            # A mismatched fingerprint costs its fact its grade and semantic
            # membership. The remaining validated candidates still count.
            discard: set[UUID] = set()
            try:
                readable = {identity: admitted[identity] for identity in allowed}
                grades = semantic_ranking.reconcile(
                    advice, readable, discard, recipe=self._embedding_recipe
                )
                if pooled is not None:
                    pooled = semantic_ranking.reconcile_pooled(
                        advice, readable, discard, recipe=self._embedding_recipe
                    )
            except Exception:
                # Reconciliation failed for the envelope as a whole.
                on_invalid()
                advice = None
                semantic_ids.clear()
                semantic_degraded = True
                allowed.intersection_update(catalogue_ids)
            else:
                # PostgreSQL supplies pooled hits in order, then any
                # grade-only IDs. Valid grades always confer membership.
                semantic_ids = set(grades)
                counts: Counter[Scope] = Counter()
                # A repeated ID takes one of its partition's places, not more.
                for identity in dict.fromkeys(advice.candidate_ids):
                    if identity not in allowed or identity in discard:
                        continue
                    partition = admitted[identity].scope
                    if counts[partition] < _SEMANTIC_LIMIT:
                        semantic_ids.add(identity)
                        counts[partition] += 1
                # Only members' pooled grades order (fused/v2).
                if pooled is not None:
                    pooled = {
                        i: g
                        for i, g in pooled.items()
                        if i in semantic_ids and i not in discard
                    }
        vectors: recall_pipeline.VectorEvidence | None = None
        if advice is not None:
            vectors = recall_pipeline.VectorEvidence(
                grades,
                frozenset(semantic_ids),
                bounded_membership=staged,
                pooled=pooled,
                raised=advice.raised,
            )
        elif (
            self._semantic_evidence is None
            and self._index is not None
            and not semantic_degraded
        ):
            # The legacy index answers members only, with no grades.
            vectors = recall_pipeline.VectorEvidence(
                {}, frozenset(semantic_ids), graded=False
            )
        # Descriptors take part on the fused/v2 path alone,
        # and are read only then: here, after admission, the caller's filters
        # and any narrowing above, for the allowed set alone, in this same
        # read, so that what ranking receives is exactly what the caller may
        # read. On every other path no descriptor is read.
        keys = (
            _search_keys(connection, frozenset(allowed), scope.realm)
            if recall_pipeline.fused_v2(vectors)
            else {}
        )
        facts = [admitted[identity] for identity in allowed]
        # Descriptors are search keys: their identifiers join the
        # identifier keys, their subjects and questions the words document.
        # Subjects are not passed for the subject cap.
        undescribed = _SearchKeys("", ())
        candidates = [
            recall_pipeline.Candidate(
                f.fact_id,
                f.body,
                f.recorded_at,
                None,
                identifiers=keys.get(f.fact_id, undescribed).identifiers,
                descriptor_text=keys.get(f.fact_id, undescribed).text,
            )
            for f in facts
        ]
        known: dict[tuple[UUID, ...], dict[UUID, UUID]] = {}

        def writers(asked: Sequence[UUID]) -> dict[UUID, UUID]:
            # Lazy: only the facts folding examines, at most SELECTION_DEPTH,
            # in this same read; never when folding is off. A second ranking
            # asks for the same ids and reads nothing more.
            key = tuple(asked)
            if key not in known:
                known[key] = _writers(
                    fetch, (admitted[i] for i in asked), scope, ceiling, now
                )
            return known[key]

        def ranking(
            earlier: dict[UUID, list[recall_pipeline.Predecessor]] | None,
        ) -> recall_pipeline.Ranked:
            return recall_pipeline.rank(
                query,
                candidates,
                writers=writers,
                fold=fold,
                intent=intent,
                vectors=vectors,
                # The suffix is said only where a semantic source is
                # configured, as before; the result's own flag still
                # reports any failure.
                degraded=vectors is None
                and semantic_degraded
                and self._semantic_evidence is not None,
                relevant_only=relevant_only,
                predecessors=earlier,
                # Body profiles are cached per realm, so one realm's ranking
                # can never warm an entry another realm's ranking reads.
                cache_namespace=scope.realm,
            )

        ranked = ranking(None)
        shown: dict[UUID, RetrievedFact] = {}
        if predecessors and ranked.intent == "history" and ranked.hits:
            # The immediate predecessors of the first three hits, by
            # history's rule (``_superseded`` and ``_can_read``: scope,
            # clearance, recorded and invalidated by now, validity times not
            # applied), and the caller's trust and author filters; then the newest
            # MAX_FACT_SUPERSEDES of each by recorded time and id. At most
            # MAX_HISTORY_RECORDS are loaded per hit, the lowest visible
            # ids: past that many, a predecessor with a higher id is never
            # considered, however recent.
            # Ranking is a pure function of the allowed set, so the second
            # pass keeps the same hits and places the predecessors after
            # their successors.
            leading = [
                hit.fact_id
                for hit in ranked.hits[: recall_pipeline.HISTORY_PREDECESSOR_HITS]
            ]
            earlier = _superseded(
                fetch, leading, scope, ceiling, now, cap=MAX_HISTORY_RECORDS
            )
            wanted = tuple(
                dict.fromkeys(
                    identity
                    for listed in earlier.values()
                    for identity in listed
                    if identity not in admitted
                )
            )
            if wanted:
                loaded, _, _ = _load_facts(fetch, wanted)
                shown = {
                    f.fact_id: f
                    for f in loaded
                    if _can_read(f, scope, ceiling, now)
                    and (not trust_filters or f.trust in trust_filters)
                }
                if source_principals:
                    written = written_by(
                        fetch, shown.values(), source_principals, scope, ceiling, now
                    )
                    shown = {i: f for i, f in shown.items() if i in written}
            placed: dict[UUID, list[recall_pipeline.Predecessor]] = {}
            for successor, listed in earlier.items():
                eligible = sorted(
                    (
                        recall_pipeline.Predecessor(
                            identity, shown[identity].recorded_at
                        )
                        for identity in listed
                        if identity in shown
                    ),
                    key=lambda p: p.fact_id.int,
                )
                # Stable: newest first, then by id.
                eligible.sort(key=lambda p: p.recorded_at, reverse=True)
                placed[successor] = eligible[:MAX_FACT_SUPERSEDES]
            if any(placed.values()):
                ranked = ranking(placed)
        return _Candidates(
            admitted,
            allowed,
            catalogue_ids,
            semantic_ids,
            ranked,
            semantic_degraded,
            shown,
            len(unreadable),
        )

    def recall(
        self,
        actor: Actor,
        command: Recall,
        *,
        correlation_id: UUID,
        _candidate_limit: int | None = None,
        _include_relationships: bool = True,
        _audit_predecessors: bool = True,
        _before_budget: list[MemoryFact] | None = None,
        _fold: bool = True,
        _predecessors: bool = True,
        _on_semantic_invalid: Callable[[], None] | None = None,
        _queue: bool = True,
    ) -> RecallResult | Rejected:
        # Private housekeeping bounds: public defaults retain the original path.
        if _candidate_limit is not None and (
            type(_candidate_limit) is not int or not 1 <= _candidate_limit <= 16
        ):
            raise ValueError("invalid internal candidate limit")
        if type(_include_relationships) is not bool:
            raise ValueError("invalid internal relationship option")
        # Suggest turns folding off: the duplicates it looks for must reach it.
        if type(_fold) is not bool:
            raise ValueError("invalid internal fold option")
        # History intent's predecessors, flagged superseded_by on the
        # wire; suggest turns them off, as it looks for current facts only.
        if type(_predecessors) is not bool:
            raise ValueError("invalid internal predecessor option")
        # A brief recall returns hits alone: no relationship records, and no
        # predecessor ids, which the audit then does not name as disclosed.
        brief = command.detail == "brief"
        now = self._clock()
        action = "memory-recall"
        try:
            # Read A, admission: grant, clearance and every value check refuse
            # before any provider spend or query egress. Nothing but values
            # leaves it (PostgreSQL slice 6, design note 3, decisions 1 to 5).
            with self._store.read() as connection:
                fetch = fetch_from(connection)
                self._access(fetch, actor, command.scope, now, correlation_id, action)
                self._budget(
                    fetch,
                    actor,
                    command.budget,
                    correlation_id,
                    action,
                    scope=command.scope,
                )
                if (
                    type(command.query) is not str
                    or not command.query
                    or len(command.query.encode()) > MAX_QUERY_BYTES
                    or type(command.trust_filters) is not frozenset
                    or any(type(t) is not TrustClass for t in command.trust_filters)
                    or not _source_principals_valid(command.source_principals)
                    or type(command.relevant_only) is not bool
                    or not (
                        command.max_hit_bytes is None
                        or (
                            type(command.max_hit_bytes) is int
                            and MIN_HIT_BYTES <= command.max_hit_bytes <= MAX_HIT_BYTES
                        )
                    )
                    or not (
                        command.intent is None
                        or (
                            type(command.intent) is str
                            and command.intent in RECALL_INTENTS
                        )
                    )
                    or not (
                        command.detail is None
                        or (
                            type(command.detail) is str
                            and command.detail in RECALL_DETAILS
                        )
                    )
                ):
                    raise self._refuse(
                        fetch,
                        actor,
                        correlation_id,
                        action,
                        FailureCode.INVALID_REQUEST,
                        "invalid_query",
                        scope=command.scope,
                    )
                self._screen_text(
                    fetch,
                    actor,
                    "query",
                    command.query,
                    correlation_id,
                    action,
                    scope=command.scope,
                )
            # The index step, with no read open.
            on_invalid = _on_semantic_invalid or self._semantic_failure(correlation_id)
            semantic = self._semantic(
                command.query, command.scope, on_invalid, queue=_queue
            )
            for connection, disclosed, held in self._disclosures(
                semantic,
                lambda fetch: self._access(
                    fetch, actor, command.scope, now, correlation_id, action
                ),
                command.trust_filters,
                now,
            ):
                # Read D, disclosure: grants and clearance re-evaluated at the
                # same now. This one coherent catalogue view governs
                # everything disclosed and audited. Leaving the read block
                # ends this transaction before auditing.
                semantic = disclosed
                fetch = fetch_from(connection)
                grants, ceiling = self._access(
                    fetch, actor, command.scope, now, correlation_id, action
                )
                held.authority = (grants, ceiling)
                found = self._candidates(
                    fetch,
                    command.scope,
                    command.query,
                    ceiling,
                    now,
                    command.trust_filters,
                    semantic,
                    on_invalid=on_invalid,
                    relevant_only=command.relevant_only,
                    intent=command.intent,
                    fold=_fold,
                    predecessors=_predecessors,
                    source_principals=command.source_principals,
                    connection=connection,
                )
                if found is None:
                    held.failed = True
                    continue
                # A predecessor is disclosed like any hit: built, budgeted
                # and audited from the same snapshot.
                admitted = {**found.predecessors, **found.admitted}
                semantic_ids = found.semantic_ids
                semantic_degraded = found.semantic_degraded
                fused = found.ranked
                # Hits are the eligible facts in fused order; folded facts
                # are eligible but not hits, and are counted as not returned.
                ranked_hits = fused.hits
                candidate_exhausted = False
                if _candidate_limit is not None:
                    candidate_exhausted = len(ranked_hits) > _candidate_limit
                    ranked_hits = ranked_hits[:_candidate_limit]
                facts_to_build = [admitted[hit.fact_id] for hit in ranked_hits]
                prepared = self._prepare_provenance(
                    fetch, facts_to_build, command.scope, ceiling, now
                )
                superseded = (
                    {}
                    if brief
                    else _superseded(
                        fetch,
                        (f.fact_id for f in facts_to_build),
                        command.scope,
                        ceiling,
                        now,
                    )
                )
                ranked = [
                    replace(
                        self._fact(
                            fetch,
                            admitted[hit.fact_id],
                            command.scope,
                            ceiling,
                            now,
                            command.query,
                            hit.fact_id in semantic_ids,
                            relevance_score=hit.relevance_score,
                            prepared=prepared,
                            supersedes=superseded.get(hit.fact_id, ()),
                        ),
                        superseded_by=hit.superseded_by,
                        brief=brief,
                    )
                    for hit in ranked_hits
                ]
                hits: list[MemoryFact] = []
                consumed = 0
                exhausted = candidate_exhausted
                # What the caller is told was left out: eligible facts only,
                # all of them within its allowed set. A predecessor
                # shown in history intent is disclosed but not eligible: it
                # is never counted, and one that does not fit, or whose
                # successor was not returned, is simply not shown.
                eligible_count = eligible_returned = 0
                budget_skipped = excerpt_skipped = 0
                search_left = MAX_EXCERPT_SEARCH_BYTES
                skipped_higher_ranked = False
                # The best displayed score among eligible skips only, by the
                # budget or at the excerpt search bound: folded facts never
                # enter this loop, and a predecessor that does not fit is not
                # a skip.
                best_skipped_score: float | None = None
                returned_ids: set[UUID] = set()
                scope_sizes: dict[Scope, int] = {}
                # A history the caller did not ask for must not cost a hit that
                # the current reading returns: predecessors then come last, for
                # the budget and for the excerpt search bound. Only history has
                # any, so every other order is the ranking's.
                admission = (
                    sorted(ranked, key=lambda hit: hit.superseded_by is not None)
                    if command.intent is None
                    else ranked
                )
                # Both flags start false, the longer JSON boolean representation.
                # Admission reserves their maximum cost; final bytes are recomputed.
                for hit in admission:
                    predecessor = hit.superseded_by is not None
                    if predecessor and hit.superseded_by not in returned_ids:
                        continue
                    if not predecessor:
                        eligible_count += 1
                    if _before_budget is not None:
                        _before_budget.append(hit)
                    room = command.budget - consumed
                    if command.max_hit_bytes is None:
                        hit_scope = hit.fact.scope
                        scope_size = 0 if brief else scope_sizes.get(hit_scope)
                        if scope_size is None:
                            scope_size = len(_json(memory_value(hit_scope)))
                            scope_sizes[hit_scope] = scope_size
                        # The scope JSON and the full body occupy disjoint
                        # parts of the wire record. Encoding and escaping a
                        # body cannot use fewer bytes than its character count.
                        cut = hit if scope_size + len(hit.fact.body) <= room else None
                    else:
                        # The budget counts the excerpt if the body is cut.
                        cut, searched = _cut(
                            hit,
                            command.query,
                            command.max_hit_bytes,
                            room,
                            search_left,
                        )
                        if searched > search_left:
                            # The budget did not skip it, so it is not
                            # exhausted. Only an inferred history can leave a
                            # predecessor out here: in a requested one they
                            # are among the first records, which the bound
                            # always covers.
                            if predecessor:
                                continue
                            excerpt_skipped += 1
                            best_skipped_score = max(
                                best_skipped_score or 0.0, hit.relevance_score
                            )
                            continue
                        search_left -= searched
                    size = _size(cut) if cut is not None else 0
                    if brief and cut is not None and size <= room:
                        # A brief hit shows its flag only when true, so it is
                        # looked up before the size is final.
                        (cut,) = _flag_context(
                            fetch, [cut], command.scope, ceiling, now, [], []
                        )
                        size = _size(cut)
                    if cut is None or size > room:
                        exhausted = True
                        if not predecessor:
                            budget_skipped += 1
                            score = hit.relevance_score
                            if best_skipped_score is None or score > best_skipped_score:
                                best_skipped_score = score
                        continue
                    if not predecessor:
                        skipped_higher_ranked |= budget_skipped + excerpt_skipped > 0
                        eligible_returned += 1
                    # The budget has admitted the window as searched. Its edges
                    # move only now, and never make it larger, so they change
                    # neither which hits are returned nor the omitted counts.
                    hits.append(_settle(cut, command.query))
                    returned_ids.add(cut.fact.fact_id)
                    consumed += size
                # Returned in ranking order, whatever the order of admission.
                place = {hit.fact.fact_id: at for at, hit in enumerate(ranked)}
                hits.sort(key=lambda hit: place[hit.fact.fact_id])
                selected = {
                    hit.fact.fact_id: admitted[hit.fact.fact_id] for hit in hits
                }
                if _include_relationships and not brief:
                    links, resolutions, context_limited, damaged = self._links(
                        fetch,
                        selected,
                        command.scope,
                        ceiling,
                        now,
                        limit=MAX_HISTORY_RECORDS,
                    )
                else:
                    links, resolutions, context_limited, damaged = [], [], False, []
                exhausted |= context_limited
                disclosed_links: list[MemoryDisagreement] = []
                disclosed_resolutions: list[MemoryResolution] = []
                for link in links:
                    if consumed + _size(link) <= command.budget:
                        disclosed_links.append(link)
                        consumed += _size(link)
                    else:
                        exhausted = True
                disclosed_link_ids = {link.relationship_id for link in disclosed_links}
                for resolution in resolutions:
                    if resolution.disagreement_id not in disclosed_link_ids:
                        continue
                    if consumed + _size(resolution) <= command.budget:
                        disclosed_resolutions.append(resolution)
                        consumed += _size(resolution)
                    else:
                        exhausted = True
                # Bounded existential flags remain truthful even when the private
                # caller opts out of relationship-body expansion.
                if not brief:
                    hits = _flag_context(
                        fetch,
                        hits,
                        command.scope,
                        ceiling,
                        now,
                        disclosed_links,
                        disclosed_resolutions,
                    )
                # A folded fact is named only when the hit it folded into
                # is returned, and is then recorded as referenced in the
                # audit; every folded fact still counts in not_returned.
                returned_ids = {hit.fact.fact_id for hit in hits}
                named_folded = tuple(
                    folded for folded, into in fused.folded if into in returned_ids
                )[:MAX_OMITTED_FOLDED]
                consumed = (
                    sum(_size(hit) for hit in hits)
                    + sum(_size(link) for link in disclosed_links)
                    + sum(_size(resolution) for resolution in disclosed_resolutions)
                )
                result = RecallResult(
                    tuple(hits),
                    consumed,
                    exhausted,
                    fused.policy,
                    tuple(disclosed_links),
                    tuple(disclosed_resolutions),
                    semantic_degraded,
                    RecallOmitted(
                        # Folded duplicates were eligible and not returned;
                        # facts moved by the subject cap are still hits.
                        eligible_count - eligible_returned + len(fused.folded),
                        budget_skipped,
                        skipped_higher_ranked,
                        named_folded,
                        len(fused.subject_capped),
                        best_skipped_score,
                        excerpt_skipped,
                        found.unreadable,
                    ),
                    fused.intent,
                )
                authorising = _covering_retrieve_grants(grants, command.scope, now)[0]
            if result.omitted.unreadable:
                self._report_unreadable(correlation_id)
            self._report_damaged_links(damaged, correlation_id)
            # A fact returned as an excerpt was disclosed in part and is
            # recorded as disclosed, like a whole one: the audit names facts.
            self._audit_read(
                actor,
                command.scope,
                authorising.grant_id,
                correlation_id,
                action,
                result.hits,
                include_predecessors=_audit_predecessors,
                referenced=result.omitted.folded,
            )
            return result
        except MutationRejection as error:
            return self._reject(error)

    def _audit_read(
        self,
        actor: Actor,
        scope: Scope,
        grant_id: UUID,
        correlation_id: UUID,
        action: str,
        facts: Iterable[MemoryFact],
        *,
        include_predecessors: bool = True,
        referenced: Iterable[UUID] = (),
    ) -> None:
        """``referenced`` names further facts the response disclosed by id
        alone (recall's ``omitted.folded``), recorded with the predecessor
        ids of ``supersedes``."""
        disclosed = tuple(facts)
        named = set(referenced)
        self._transactions.append_audit(
            realm_draft(
                realm_id=scope.realm,
                actor=actor,
                grant_id=grant_id,
                action_kind=ActionKind.DATA,
                action_code=action,
                requested_scope=scope,
                outcome=Outcome.ALLOW,
                reason_code="memory_read_completed",
                correlation_id=correlation_id,
                affected_fact_ids=tuple(
                    sorted({fact.fact.fact_id for fact in disclosed}, key=str)
                ),
                referenced_fact_ids=tuple(
                    sorted(
                        named
                        | (
                            {old for fact in disclosed for old in fact.supersedes}
                            if include_predecessors
                            else set()
                        ),
                        key=str,
                    )
                ),
            )
        )

    def history(
        self,
        actor: Actor,
        command: History,
        *,
        correlation_id: UUID,
        _record_limit: int = MAX_HISTORY_RECORDS,
        _audit_predecessors: bool = True,
        _before_budget: list[MemoryFact] | None = None,
        _descriptors: bool = True,
    ) -> MemoryHistory | Rejected:
        if (
            type(_record_limit) is not int
            or not 1 <= _record_limit <= MAX_HISTORY_RECORDS
        ):
            raise ValueError("invalid internal history limit")
        now = self._clock()
        action = "memory-history"
        try:
            with self._store.read() as connection:
                fetch = fetch_from(connection)
                grants, ceiling = self._access(
                    fetch, actor, command.scope, now, correlation_id, action
                )
                self._budget(
                    fetch,
                    actor,
                    command.budget,
                    correlation_id,
                    action,
                    scope=command.scope,
                )

                def may_read(fact: RetrievedFact) -> bool:
                    return _can_read(fact, command.scope, ceiling, now)

                loaded, _ = _load_candidates(fetch, (command.fact_id,), may_read)
                if not loaded or not may_read(loaded[0]):
                    raise self._refuse(
                        fetch, actor, correlation_id, action, scope=command.scope
                    )
                pending = [command.fact_id]
                seen: set[UUID] = set()
                visible: dict[UUID, RetrievedFact] = {}
                corrections: list[MemoryCorrection] = []
                exhausted = False
                while pending and len(seen) < _record_limit:
                    identity = pending.pop(0)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    loaded, _ = _load_candidates(fetch, (identity,), may_read)
                    if not loaded or not may_read(loaded[0]):
                        continue
                    visible[identity] = loaded[0]
                    rows = _history_pairs(fetch, identity, command.scope, ceiling, now)
                    for row in rows[:_record_limit]:
                        for value in row:
                            if value is not None:
                                neighbour = UUID(cast(str, value))
                                if neighbour not in seen and neighbour not in pending:
                                    pending.append(neighbour)
                    if len(rows) > _record_limit:
                        exhausted = True
                exhausted |= bool(pending)
                for identity in visible:
                    rows = fetch(
                        # The reason as octets: one that is not valid UTF-8
                        # fails the read only where the correction is shown.
                        "SELECT superseded_by, principal_id, cairn.octets(reason), invalidated_at FROM fact_invalidations WHERE fact_id = ?",
                        (str(identity),),
                    )
                    if not rows:
                        continue
                    replacement, owner, octets, at = cast(
                        tuple[str | None, str, bytes, str], rows[0]
                    )
                    if parse_timestamp(at) <= now and (
                        replacement is None or UUID(replacement) in visible
                    ):
                        reason = _stored_reason(octets)
                        if reason is None:
                            raise StoreError("store_value_unreadable")
                        corrections.append(
                            MemoryCorrection(
                                identity,
                                None if replacement is None else UUID(replacement),
                                UUID(owner),
                                reason,
                                parse_timestamp(at),
                            )
                        )
                remaining = _record_limit - len(visible)
                if len(corrections) > remaining:
                    exhausted = True
                    corrections = corrections[:remaining]
                links, resolutions, links_exhausted, damaged = self._links(
                    fetch,
                    visible,
                    command.scope,
                    ceiling,
                    now,
                    limit=remaining - len(corrections),
                )
                exhausted |= links_exhausted
                superseded = _superseded(fetch, visible, command.scope, ceiling, now)
                facts = [
                    self._fact(
                        fetch,
                        fact,
                        command.scope,
                        ceiling,
                        now,
                        supersedes=superseded.get(identity, ()),
                    )
                    for identity, fact in visible.items()
                ]
                # Root first, then stable traversal. Edges are disclosed only if all
                # named endpoints survived the byte budget.
                chosen: list[MemoryFact] = []
                consumed = 0
                for fact in facts:
                    if _before_budget is not None:
                        _before_budget.append(fact)
                    cost = _size(fact)
                    if consumed + cost > command.budget:
                        exhausted = True
                        continue
                    chosen.append(fact)
                    consumed += cost
                chosen_ids = {f.fact.fact_id for f in chosen}
                kept_corrections: list[MemoryCorrection] = []
                kept_links: list[MemoryDisagreement] = []
                kept_resolutions: list[MemoryResolution] = []
                for correction in corrections:
                    if correction.fact_id in chosen_ids and (
                        correction.superseded_by is None
                        or correction.superseded_by in chosen_ids
                    ):
                        if consumed + _size(correction) <= command.budget:
                            kept_corrections.append(correction)
                            consumed += _size(correction)
                        else:
                            exhausted = True
                for link in links:
                    if (
                        link.left_fact_id in chosen_ids
                        and link.right_fact_id in chosen_ids
                    ):
                        if consumed + _size(link) <= command.budget:
                            kept_links.append(link)
                            consumed += _size(link)
                        else:
                            exhausted = True
                kept_ids = {link.relationship_id for link in kept_links}
                for resolution in resolutions:
                    if resolution.disagreement_id in kept_ids:
                        if consumed + _size(resolution) <= command.budget:
                            kept_resolutions.append(resolution)
                            consumed += _size(resolution)
                        else:
                            exhausted = True
                chosen = _flag_context(
                    fetch,
                    chosen,
                    command.scope,
                    ceiling,
                    now,
                    kept_links,
                    kept_resolutions,
                )
                consumed = (
                    sum(_size(hit) for hit in chosen)
                    + sum(_size(correction) for correction in kept_corrections)
                    + sum(_size(link) for link in kept_links)
                    + sum(_size(resolution) for resolution in kept_resolutions)
                )
                # Last, so a history without descriptors keeps every record
                # and byte it had; each counts against the budget.
                kept_descriptors: list[MemoryDescriptors] = []
                # Public history only: suggest's internal reads discard
                # descriptors, so they must not spend its budget.
                if _descriptors:
                    for fact in chosen:
                        described = _fact_descriptors(connection, fact.fact.fact_id)
                        if described is None:
                            continue
                        if consumed + _size(described) <= command.budget:
                            kept_descriptors.append(described)
                            consumed += _size(described)
                        else:
                            exhausted = True
                result = MemoryHistory(
                    tuple(chosen),
                    tuple(kept_corrections),
                    tuple(kept_links),
                    tuple(kept_resolutions),
                    consumed,
                    exhausted,
                    tuple(kept_descriptors),
                )
                authorising = _covering_retrieve_grants(grants, command.scope, now)[0]
            self._report_damaged_links(damaged, correlation_id)
            self._audit_read(
                actor,
                command.scope,
                authorising.grant_id,
                correlation_id,
                action,
                result.facts,
                include_predecessors=_audit_predecessors,
            )
            return result
        except MutationRejection as error:
            return self._reject(error)

    def suggest(
        self, actor: Actor, command: Suggest, *, correlation_id: UUID
    ) -> SuggestionResult | Rejected:
        from cairn.authority.housekeeping import suggest

        return suggest(self, actor, command, correlation_id=correlation_id)

    def _mutation_access(
        self,
        fetch: Fetch,
        actor: Actor,
        command: Disagree | Resolve,
        now: datetime,
        correlation_id: UUID,
        action: str,
    ) -> tuple[GrantRecord, tuple[UUID, UUID], Classification]:
        grants, ceiling = self._access(
            fetch, actor, command.scope, now, correlation_id, action
        )
        if isinstance(command, Disagree):
            endpoints = (command.left_fact_id, command.right_fact_id)
            classification = command.classification
            operation = GrantOperation.INGEST
        else:
            rows = fetch(
                "SELECT left_fact_id, right_fact_id, classification, realm_id, scope_segments FROM memory_disagreements WHERE relationship_id = ?",
                (str(command.disagreement_id),),
            )
            if not rows:
                raise self._refuse(
                    fetch, actor, correlation_id, action, scope=command.scope
                )
            left, right, level, realm, segments = cast(
                tuple[str, str, str, str, str], rows[0]
            )
            endpoints = (UUID(left), UUID(right))
            classification = Classification(level)
            if (
                _stored_scope(realm, segments) != command.scope
                or CLEARANCE_ORDER[classification] > ceiling
            ):
                raise self._refuse(
                    fetch, actor, correlation_id, action, scope=command.scope
                )
            evidence_level = _evidence(
                fetch, command.evidence_id, command.scope, ceiling, now
            )
            if evidence_level is None:
                raise self._refuse(
                    fetch, actor, correlation_id, action, scope=command.scope
                )
            classification = max(
                (classification, evidence_level), key=CLEARANCE_ORDER.__getitem__
            )
            if (
                command.selected_fact_id is not None
                and command.selected_fact_id not in endpoints
            ):
                raise self._refuse(
                    fetch,
                    actor,
                    correlation_id,
                    action,
                    FailureCode.INVALID_REQUEST,
                    "invalid_selection",
                    scope=command.scope,
                )
            operation = GrantOperation.PROMOTE
        authorising = find_authorising_grant(
            grants,
            realm_id=command.scope.realm,
            segments=command.scope.segments,
            operation=operation,
            at=now,
        )
        loaded, _ = _load_candidates(
            fetch, endpoints, lambda f: _can_read(f, command.scope, ceiling, now)
        )
        if (
            authorising is None
            or len(loaded) != 2
            or endpoints[0] == endpoints[1]
            or any(
                f.scope != command.scope
                or not _can_read(f, command.scope, ceiling, now)
                for f in loaded
            )
        ):
            raise self._refuse(
                fetch, actor, correlation_id, action, scope=command.scope
            )
        if (
            classification not in authorising.write_classifications
            or CLEARANCE_ORDER[classification] > ceiling
            or any(
                CLEARANCE_ORDER[f.classification] > CLEARANCE_ORDER[classification]
                for f in loaded
            )
        ):
            raise self._refuse(
                fetch, actor, correlation_id, action, scope=command.scope
            )
        return authorising, endpoints, classification

    def disagree(
        self,
        actor: Actor,
        command: Disagree,
        *,
        idempotency_key: UUID,
        correlation_id: UUID,
    ) -> MutationOutcome[RelationshipRecorded]:
        return self._mutate(actor, command, idempotency_key, correlation_id)

    def resolve(
        self,
        actor: Actor,
        command: Resolve,
        *,
        idempotency_key: UUID,
        correlation_id: UUID,
    ) -> MutationOutcome[RelationshipRecorded]:
        return self._mutate(actor, command, idempotency_key, correlation_id)

    def _mutate(
        self,
        actor: Actor,
        command: Disagree | Resolve,
        idempotency_key: UUID,
        correlation_id: UUID,
    ) -> MutationOutcome[RelationshipRecorded]:
        now = self._clock()
        action = (
            "memory-disagree" if isinstance(command, Disagree) else "memory-resolve"
        )
        try:
            with self._store.read() as connection:
                fetch = fetch_from(connection)
                authorising, endpoints, classification = self._mutation_access(
                    fetch, actor, command, now, correlation_id, action
                )
                try:
                    validate_reason(command.reason)
                except CustodyValueError:
                    raise self._refuse(
                        fetch,
                        actor,
                        correlation_id,
                        action,
                        FailureCode.INVALID_REQUEST,
                        "invalid_reason",
                        scope=command.scope,
                    ) from None
            identity = self._uuid_factory()
            draft = realm_draft(
                realm_id=command.scope.realm,
                actor=actor,
                grant_id=authorising.grant_id,
                action_kind=ActionKind.DATA,
                action_code=action,
                requested_scope=command.scope,
                outcome=Outcome.ALLOW,
                reason_code="memory_relationship_recorded",
                correlation_id=correlation_id,
                affected_fact_ids=tuple(sorted(endpoints, key=str)),
            )

            def reauthorise(transaction: _GuardedTransaction) -> None:
                nonlocal now
                # Queueing behind the writer lock can outlive a grant. This one
                # fresh instant governs both reauthorisation and stored mutation time.
                now = self._clock()
                current = self._mutation_access(
                    transaction.query, actor, command, now, correlation_id, action
                )
                if current != (authorising, endpoints, classification):
                    raise self._refuse(
                        transaction.query,
                        actor,
                        correlation_id,
                        action,
                        scope=command.scope,
                    )

            def mutation(transaction: _MutationTransaction) -> RelationshipRecorded:
                self._screen_text(
                    transaction.query,
                    actor,
                    "reason",
                    command.reason,
                    correlation_id,
                    action,
                    scope=command.scope,
                )
                if isinstance(command, Disagree):
                    transaction.execute(
                        "INSERT INTO memory_disagreements VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            str(identity),
                            command.scope.realm,
                            canonical_segments_json(command.scope.segments),
                            str(command.left_fact_id),
                            str(command.right_fact_id),
                            classification.value,
                            str(actor.principal_id),
                            Utf8Text(command.reason),
                            canonical_timestamp(now),
                            str(transaction.mutation_id),
                        ),
                    )
                else:
                    transaction.execute(
                        "INSERT INTO memory_resolutions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            str(identity),
                            str(command.disagreement_id),
                            str(command.evidence_id),
                            None
                            if command.selected_fact_id is None
                            else str(command.selected_fact_id),
                            classification.value,
                            str(actor.principal_id),
                            Utf8Text(command.reason),
                            canonical_timestamp(now),
                            str(transaction.mutation_id),
                        ),
                    )
                return RelationshipRecorded(identity)

            return self._transactions.mutate_idempotent(
                draft,
                principal_id=actor.principal_id,
                operation=action,
                idempotency_key=idempotency_key,
                command_digest=hashlib.sha256(
                    _json(
                        {
                            "schema": "cairn.memory/v1",
                            "operation": action,
                            "command": asdict(command),
                        }
                    )
                ).digest(),
                result_schema="cairn.memory.relationship/v1",
                mutation=mutation,
                encode=_encode,
                decode=_decode,
                reauthorise=reauthorise,
            )
        except MutationRejection as error:
            return self._reject(error)


def _encode(value: RelationshipRecorded, receipt: MutationReceipt) -> bytes:
    return _json(
        {
            "relationship_id": str(value.relationship_id),
            "mutation_receipt": {
                "mutation_id": str(receipt.mutation_id),
                "command_digest": receipt.command_digest.hex(),
            },
        }
    )


def _decode(data: bytes) -> tuple[RelationshipRecorded, MutationReceipt]:
    doc = json.loads(data)
    return RelationshipRecorded(UUID(doc["relationship_id"])), MutationReceipt(
        UUID(doc["mutation_receipt"]["mutation_id"]),
        bytes.fromhex(doc["mutation_receipt"]["command_digest"]),
    )
