"""The semantic index on PostgreSQL (slice 6, PR 6.3): ``PostgresIndex``.

A fact's vectors live in two tables of the catalogue's own database,
``cairn_index.fact_state`` (one row per fact: space, identity, fingerprint, slot
count, pooled vector) and ``cairn_index.fact_chunk`` (one row per distinct
unit), keyed by fact id; the catalogue decides scope membership in the
scoring statement (plan revision 5, ruling 10; design note 1, decisions 1
and 10). With ``semantic.question_vectors`` on, a fact's descriptor
questions are embedded too, one row each in ``cairn_index.fact_question``,
under an identity of their own, so that turning them on or off, or a new
question recipe, never re-embeds a body; nothing reads them yet. With
``semantic.statement_vectors`` on, so are the statements the recipe
``statements/v1`` derived from a long fact, in the same table under that
source, by the same code; graded recall then raises the best pooled grades
part-way to their facts' best statements (``statement_evidence``), and with the
setting off reads none of them. The
embedding drift check's references and its record of confirmed drift live
beside them, in ``cairn_index.embedding_reference`` and
``cairn_index.embedding_drift``, read at a start and cleared with the
vectors by ``rebuild-index``. Nothing is opened here: every statement goes
through the server's ``PostgresStore`` and is a registered shape at a
declared site.

Operator's rulings of 30 November 2026, as this module meets them:

* Semantic search is eventually consistent and never switched off by a
  fact (1 to 3): a fact without rows, or whose rows are another identity's,
  is simply not scored. ``coverage_valid=True`` means that the scoring read
  succeeded over the eligible indexed subset, nothing more, and
  ``set_coverage_verified`` is accepted and never read.
* Query embedding waits up to ``QUERY_SECONDS`` (3 s), the wait for a place
  included. Recall falls back to words on any semantic failure. Retrieve
  continues with words and the Attic on ``QueryEmbeddingError``, including a
  refused worker start. Each query embedding runs on its own non-daemon
  thread, at most four at once. Up to sixteen more wait for a place, in
  order of arrival; a later one falls back at once, and so does every one
  without a place after a call that failed slowly
  (``PROVIDER_HANG_SECONDS``), until a call ends otherwise. Suggest's never
  wait for a place. An abandoned call ends on its own timeouts.
  ``close()`` and the interpreter at exit wait for every such thread to exit
  (design note 2b, decision 4).
* At shutdown (7) ``request_close()`` sets a flag read before each fact and
  before each provider call; ``project`` then answers ``index_shutdown``,
  so delivery keeps the fact's outbox row and the next attempt embeds it
  from the start. Nothing is cancelled from another thread.
* A fact's rows are replaced in one transaction under the shared writer
  gate, row by row (8, 9); repair finds missing and defective rows through
  ``coverage_audit`` (note 2b, decision 3). There is no coverage gate.

This adapter logs nothing, and the errors it raises or translates carry a
closed code and no fact text, vector or partition key: each is raised
outside the handler that caught its cause, so it has neither cause nor a
context of its own making (ruling 6). Two limits stay outside it: a
caller's exception active where it calls can still become ``__context__``,
and PostgreSQL's own server log can quote vector values in a constraint's
DETAIL or a malformed literal (design note 1, decision 11),
which the validation here keeps from arising out of data. There is no
embedding cache.

``DeterministicEmbedding`` is the test embedder (note 2b, decision 7):
deterministic, no socket, refused outside ``mode: test``, paired with
``TEST_EMBEDDING_SPACE`` so that a production start requires a rebuild.
"""

import contextlib
import hashlib
import json
import math
import re
import struct
import threading
import time
from array import array
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from itertools import chain, islice
from typing import Any, Literal, Protocol, cast, get_args
from uuid import UUID

from cairn.catalogue.audit import Classification, TrustClass
from cairn.catalogue.descriptors import parse_statements, parse_stored
from cairn.catalogue.store import (
    StoreCommitUnknown,
    StoreConnection,
    StoreContention,
    StoreError,
    StoreFenced,
    StoreUnavailable,
)
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.catalogue.transactions import (
    CatalogueTransactionError,
    CatalogueTransactions,
    CompoundTransaction,
)
from cairn.projection.adapter import (
    CoverageAudit,
    EmbeddingDriftState,
    FactProjected,
    ProjectedFactState,
    ProjectionFailed,
    ProviderFault,
    QueryEmbeddingError,
)
from cairn.projection.embedding import (
    EMBEDDING_CANARIES,
    QUERY_SECONDS,
    BatchEmbedder,
    CanaryVectors,
    CompatibleBatchEmbedder,
    CompatibleEmbedding,
    EmbedderIdentity,
    EmbeddingCode,
    EmbeddingError,
    OpenAIBatchEmbedder,
    OpenAIEmbedding,
    run_embedding,
)
from cairn.projection.fact_chunks import chunk_spans, embed_local
from cairn.projection.fact_vectors import (
    BATCH_BYTES,
    BATCH_TEXTS,
    FactRepresentation,
    FactVectorError,
    InvalidEmbeddingVector,
    quantize_unit,
)
from cairn.projection.models import (
    DEFAULT_RETRIEVE_SIMILARITY_FLOOR,
    EMBEDDING_DIMENSION,
    EMBEDDING_MODEL,
    EMBEDDING_SPACE,
    TEST_EMBEDDING_SPACE,
    EmbeddingRecipe,
)
from cairn.projection.semantic_evidence import (
    GRADE_LIMIT,
    PARTITION_LIMIT,
    PG_RECALL_SEARCH_POLICY,
    QUESTION_SOURCE_AUTHOR,
    QUESTION_SOURCE_STATEMENTS,
    STATEMENT_DEPTH,
    FactGrade,
    PartitionGrades,
    SemanticEvidence,
    SemanticEvidenceError,
    body_fingerprint,
    local_body_fingerprint,
    local_representation_sha256,
    query_sha256,
    question_fingerprint,
    question_identity,
    question_representation_sha256,
    raised_grade,
)
from cairn.runtime.logging import record_query_embedding_wait

# Design note 2b, decision 4: four query embeddings at most, in flight or
# abandoned and still running.
QUERY_WORKERS = 4
# Queries that may wait for one of those places. Each keeps the worker thread
# its request runs on, one of the 40 (AnyIO's default) that all requests
# share, so recalls hold at most half of them while they wait for vectors.
QUERY_WAITERS = 16
# A call that fails after more than this, 0.75 s, shows a provider that hangs,
# and nobody waits behind it. It must stay below the query client's connect
# limit (``embedding._timeout``: a third of ``QUERY_SECONDS``, 1 s), at which
# a call to a provider that cannot be connected to ends: change neither
# without the other. An error about the text itself never counts, however slow.
# Another slow error from a provider that works does; that costs queries their
# semantic search until a call ends otherwise, while a mark above the connect
# limit would make every query wait for as long as an outage lasts.
PROVIDER_HANG_SECONDS = QUERY_SECONDS / 4
REBUILD_REQUIRED = "embedding_space_rebuild_required"
# The drift check (configured compatible provider only). EMBEDDING_DRIFT is a
# permanent refusal: recall answers by words with semantic_degraded true and
# projection is held; once recorded in the store it holds across restarts
# until rebuild-index. EMBEDDING_UNSTABLE is retried: the two rounds of a
# start without stored references disagreed, so none were taken.
EMBEDDING_DRIFT = "embedding_drift"
EMBEDDING_UNSTABLE = "embedding_unstable"
# Provisional, until measured on a site provider: the lowest cosine between a
# canary's reference and its fresh vector, on either side, that is not drift.
DRIFT_MIN_SIMILARITY = 0.9999
# The pace of a round's requests: each starts at least a quarter second after
# the previous one ended, so at most four start in any second and a round of
# eight takes about two seconds. A round ends, unanswered,
# at the first request due after DRIFT_ROUND_SECONDS. A request already sent
# can finish later, at its client's deadline (3 s on the query side, 10 s on
# the document side), so a round takes about 40 s at most. The pace runs from
# the end of the last request of any round.
CANARY_REQUEST_SECONDS = 0.25
DRIFT_ROUND_SECONDS = 30.0
# The references as stored (cairn_index.embedding_reference): one row per
# side and canary, each with its text's digest, so that references taken for
# other canary texts are never compared against.
_SIDES = ("query", "document")
_CANARY_SHA256 = tuple(
    hashlib.sha256(text.encode("utf-8")).hexdigest() for text in EMBEDDING_CANARIES
)
RETRYABLE_STARTUP_REFUSALS = frozenset(
    {"embedding_unavailable", "index_store_failed", EMBEDDING_UNSTABLE}
)
_QUERY_EMBEDDING_FAILED = "query_embedding_failed"
_PROVIDER_EMBEDDING_CODES = frozenset(get_args(EmbeddingCode))
_QUERY_EMBEDDING_CODES = _PROVIDER_EMBEDDING_CODES | {
    REBUILD_REQUIRED,
    EMBEDDING_DRIFT,
    EMBEDDING_UNSTABLE,
    "query_embedding_busy",
    "query_embedding_unavailable",
    "vector_invalid",
}
_QUERY_MAX_BYTES = 8192
# Fact ids bound in one statement-vector read. Mirrors the authority loaders'
# ``retrieval._SELECT_CHUNK``, which is not imported: loading the index must
# not load recall. A test holds the two equal.
_STATEMENT_CHUNK = 400
_FLOAT32_MAX = 3.4028234663852886e38
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_SEAM_FAILURES = (
    StoreError,
    StoreContention,
    StoreCommitUnknown,
    StoreFenced,
    CatalogueTransactionError,
)


@dataclass(frozen=True, slots=True)
class _Prepared:
    """A graded request's checked values and query vector (``None`` for a
    blank query), carried from step one to step two."""

    query_hash: str
    partition_keys: tuple[str, ...]
    realm: str
    segments: list[str]
    tags: dict[str, str]
    vector: str | None


@dataclass(frozen=True, slots=True)
class _Scored:
    """Step two's rows, in the disclosure read's snapshot, not yet cut to
    the admitted facts."""

    prepared: _Prepared
    rows: tuple[Sequence[object], ...]
    pooled_rows: tuple[Sequence[object], ...]
    # Whether ``statement_evidence`` raised the pooled rows' grades.
    raised: bool = False


DriftOutcome = Literal[
    "match", "unconfirmed", "suspected", "drift", "held", "unavailable", "skipped"
]


@dataclass(frozen=True, slots=True)
class DriftCheck:
    """One drift check's result, for the caller to log and count; this
    module logs nothing. ``similarity`` is the lowest cosine found (for
    ``drift`` on the confirming round, for ``unconfirmed`` and ``suspected``
    on the mismatched one) and ``canary`` its position: the query side's
    canaries first, then the document side's. ``code`` is the provider's
    closed code when the outcome is ``unavailable`` or ``suspected``
    (``embedding_invalid`` for vectors the check cannot hold), or
    ``index_store_failed`` for a mismatch the store has not taken.

    * ``match``: every canary at or above ``DRIFT_MIN_SIMILARITY``.
    * ``unconfirmed``: a round below it, the next round at or above it.
      Not drift.
    * ``suspected``: a round below it whose confirming round the provider
      did not answer, or was not asked because the store has not taken the
      mismatch. The mismatch is kept, and the next round to be answered
      confirms or clears it; check again soon.
    * ``drift``: two answered rounds in a row below it. The index now
      refuses ``embedding_drift``.
    * ``held``: drift was found earlier; nothing was asked of the provider.
    * ``unavailable``: the provider failed, answered short or answered
      vectors the check cannot hold. Never drift.
    * ``skipped``: no check applies (another route, no references yet, or
      shutting down)."""

    outcome: DriftOutcome
    similarity: float | None = None
    canary: int | None = None
    code: str | None = None


# A space's drift row as stored: its state ('pending' or 'confirmed'), when,
# the lowest cosine and its canary.
type _DriftRow = tuple[str, str, float, int]


class Reconciled(Enum):
    """What one reconciliation of the stored drift rows found
    (``PostgresIndex._reconcile``).

    * ``READY``: the store holds what this index wants, and no hold: the
      caller may ask the provider.
    * ``HELD``: drift holds (found in the store or confirmed here). Stop at
      once, ask nothing; the refusal is ``embedding_drift``.
    * ``RETRY``: a read or write failed. Ask nothing in this pass; what is
      owed (a write, a delete) is kept and tried first next time."""

    READY = auto()
    HELD = auto()
    RETRY = auto()


class PostgresIndexError(Exception):
    """A closed code and nothing else: no value, no cause, no context."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class _PostgresQueryEmbeddingError(PostgresIndexError, QueryEmbeddingError):
    """A query embedding failure with the adapter's existing error code."""


class _Shutdown(Exception):
    """Raised by the guarded embedder in place of a provider call."""


class Embedding(Protocol):
    """What ``PostgresIndex`` owns: ``OpenAIEmbedding`` or the test one."""

    @property
    def query(self) -> BatchEmbedder: ...

    @property
    def projection(self) -> BatchEmbedder: ...

    def close(self) -> None: ...


def vector_text(
    vector: object, *, unit: bool = False, dimension: int = EMBEDDING_DIMENSION
) -> str:
    """The one text parameter a vector travels as (design note 1, decision
    11). Require exactly ``dimension`` components, each finite and
    representable as float32. Write each as ``repr(float(x))`` after rounding
    to float32. Refuse a zero norm, or for a unit vector a norm outside
    float32 rounding of one. Errors carry no component values."""
    if not (
        isinstance(vector, array) and vector.typecode == "f" or type(vector) is list
    ):
        raise PostgresIndexError("vector_invalid")
    if len(vector) != dimension:
        raise PostgresIndexError("vector_invalid")
    stored: list[float] = []
    for value in vector:
        # The range first: an integer past a double's range would make
        # isfinite raise OverflowError instead of failing.
        if type(value) not in (int, float) or not abs(value) <= _FLOAT32_MAX:
            raise PostgresIndexError("vector_invalid")
        if not math.isfinite(value):
            raise PostgresIndexError("vector_invalid")
        stored.append(struct.unpack("<f", struct.pack("<f", value))[0])
    norm = math.hypot(*stored)
    if norm == 0 or (unit and abs(norm - 1.0) > 1e-5):
        raise PostgresIndexError("vector_invalid")
    return "[" + ",".join(repr(value) for value in stored) + "]"


def _lowest_similarity(
    references: CanaryVectors, vectors: CanaryVectors
) -> tuple[float, int]:
    """The lowest cosine between a reference and its fresh vector, and its
    position (query side first, then document side). Mismatched shapes or a
    zero or non-finite vector count as -1, the furthest from a match."""
    pairs = list(zip(references.query, vectors.query, strict=True)) + list(
        zip(references.document, vectors.document, strict=True)
    )
    lowest, position = 2.0, 0
    for index, (reference, vector) in enumerate(pairs):
        similarity = -1.0
        if len(reference) == len(vector):
            norms = math.hypot(*reference) * math.hypot(*vector)
            dot = math.fsum(a * b for a, b in zip(reference, vector, strict=True))
            if norms > 0 and math.isfinite(norms) and math.isfinite(dot):
                similarity = max(-1.0, min(1.0, dot / norms))
        if similarity < lowest:
            lowest, position = similarity, index
    return lowest, position


def _reference_rows(
    references: CanaryVectors,
) -> Iterator[tuple[str, int, str, bytes]]:
    """Each side's and canary's stored row: side, position, the canary
    text's digest, and the vector's float64 components, network order."""
    for side, vectors in zip(
        _SIDES, (references.query, references.document), strict=True
    ):
        for position, vector in enumerate(vectors):
            packed = struct.pack(f"!{len(vector)}d", *vector)
            yield side, position, _CANARY_SHA256[position], packed


def _unit_vector(vector: Sequence[object], dimension: int) -> bool:
    """A canary vector the check can hold: ``dimension`` finite floats, each
    at most 1 in magnitude, of unit norm within 1e-6, as the provider's
    normalised vectors are. The same test for a fresh round (before it is
    judged or stored) and for stored references (before they are used), so
    that a start never stores references the next start refuses. Bounding
    each component first keeps the norm from overflowing."""
    if len(vector) != dimension:
        return False
    values = [x for x in vector if type(x) is float]
    if len(values) != dimension or not all(
        math.isfinite(x) and abs(x) <= 1.0 for x in values
    ):
        return False
    return abs(math.sqrt(math.fsum(x * x for x in values)) - 1.0) <= 1e-6


def _unit_round(vectors: CanaryVectors, dimension: int) -> bool:
    """Every vector of a round is one ``_unit_vector`` accepts."""
    return all(
        _unit_vector(vector, dimension)
        for vector in (*vectors.query, *vectors.document)
    )


def _stored_references(
    rows: Sequence[Sequence[object]], dimension: int, *, indexed: bool
) -> CanaryVectors | None:
    """The references the rows of one space hold, judged against the current
    canary texts: exactly one row per side and canary, each with its text's
    digest and a vector of ``dimension`` finite components, each at most 1
    in magnitude, of unit norm (as the provider's vectors are normalised).

    Anything else is ``None`` while the space has no indexed vector (the
    start then takes references, replacing this space's rows; nothing is at
    risk), and ``embedding_space_rebuild_required`` once it has: references
    missing, partial, damaged or taken for other canary texts cannot guard
    the vectors already written, and only ``rebuild-index``, which deletes
    both, makes a fresh start safe."""
    count = len(EMBEDDING_CANARIES)
    current = {
        (side, position): digest
        for side in _SIDES
        for position, digest in enumerate(_CANARY_SHA256)
    }
    decoded: dict[tuple[str, int], list[float]] = {}
    for side, position, digest, value in rows:
        if not (
            isinstance(side, str)
            and type(position) is int
            and current.get((side, position)) == digest
            and (side, position) not in decoded
            and isinstance(value, (bytes, memoryview))
            and len(value) == 8 * dimension
        ):
            break
        vector = list(struct.unpack(f"!{dimension}d", bytes(value)))
        if not _unit_vector(vector, dimension):
            break
        decoded[side, position] = vector
    else:
        if len(decoded) == len(current):
            return CanaryVectors(
                tuple(decoded["query", i] for i in range(count)),
                tuple(decoded["document", i] for i in range(count)),
            )
    if indexed:
        raise PostgresIndexError(REBUILD_REQUIRED)
    return None


def _drift_rows(rows: Sequence[Sequence[object]]) -> dict[str, _DriftRow]:
    """A space's drift rows by state. A row that does not read back
    (another state, a value out of range, two of one state) is
    ``embedding_space_rebuild_required``."""
    found: dict[str, _DriftRow] = {}
    for state, detected, similarity, canary in rows:
        if not (
            state in ("pending", "confirmed")
            and state not in found
            and type(detected) is str
            and type(similarity) is float
            and -1.0 <= similarity <= 1.0
            and type(canary) is int
            and 0 <= canary < 2 * len(EMBEDDING_CANARIES)
        ):
            raise PostgresIndexError(REBUILD_REQUIRED)
        found[state] = (state, detected, similarity, canary)
    return found


@dataclass(frozen=True, slots=True)
class _Held:
    """What the reuse check found for one fact: whether its body rows are
    whole, and the question sources still owed, author first, each with its
    texts. A source is absent when nothing of it is owed (its setting off,
    or its rows whole), and its texts are empty when the fact has none but
    rows of that source to delete."""

    body: bool
    owed: tuple[tuple[str, tuple[str, ...]], ...] = ()


def _author_questions(value: object) -> tuple[str, ...]:
    """A stored descriptor's questions. None for no descriptor, and none
    for one that does not parse: such a row is the verifier's finding, not
    a defect of the index. Only a projection or an audit that meets the row
    goes on so: ``cairn verify`` and the next server start refuse the store
    (``custody_value_invalid``)."""
    if isinstance(value, memoryview):
        value = bytes(value)
    parsed = parse_stored(value)
    return () if parsed is None else parsed[1]


def _statements(value: object) -> tuple[str, ...]:
    """A stored ``statements/v1`` row's statements, none for no row or for
    one that does not parse. As for ``_author_questions``, that lets a
    projection or an audit go on; it does not let a server start, which
    refuses the store."""
    if isinstance(value, memoryview):
        value = bytes(value)
    return parse_statements(value) or ()


def _slot_count(body: str) -> int:
    """The distinct unit texts of the body (``fact_chunks.chunk_spans``)."""
    return max(span.slot for span in chunk_spans(body)) + 1


def _split(partition_keys: Sequence[str]) -> tuple[str, list[str]]:
    """One realm and each key's canonical ``scope_segments`` JSON."""
    realms: set[str] = set()
    segments: list[str] = []
    for key in partition_keys:
        if type(key) is not str:
            raise PostgresIndexError("invalid_partitions")
        realm, joint, scope = key.partition("\n")
        if not joint:
            raise PostgresIndexError("invalid_partitions")
        realms.add(realm)
        segments.append(scope)
    if len(realms) != 1:
        raise PostgresIndexError("invalid_partitions")
    return realms.pop(), segments


def _tag(segments: str) -> str:
    """The scoring statement's partition tag, ``md5(scope_segments)``."""
    return hashlib.md5(segments.encode("utf-8")).hexdigest()


def _eligible(
    rows: Iterable[Sequence[object]],
    tags: dict[str, str],
    *,
    floor: float | None = None,
) -> dict[str, list[tuple[float, str, str]]]:
    """Per requested partition, ``(score, fact_id, fingerprint)`` of every
    usable scored row, best first and ``fact_id`` on ties. Anything else
    is dropped before counting: an unrequested tag, an identity that is not
    a canonical UUID, a fingerprint that is not 64 lowercase hexadecimal
    characters (the validator's rule), a score that is not a finite float
    in [0, 1]. Only pooled retrieve supplies a strict lower floor. A fact
    with no usable chunk has a NULL grade and does not count as graded.
    One bad row costs its own hit only (ruling 2)."""
    found: dict[str, list[tuple[float, str, str]]] = {key: [] for key in tags.values()}
    for fact_id, tag, fingerprint, score in rows:
        key = tags.get(tag) if type(tag) is str else None
        if (
            key is None
            or type(fact_id) is not str
            or not _UUID.fullmatch(fact_id)
            or type(fingerprint) is not str
            or not _HEX.fullmatch(fingerprint)
            or type(score) is not float
            or not math.isfinite(score)
            or not 0.0 <= score <= 1.0
            or (floor is not None and score <= floor)
        ):
            continue
        found[key].append((score, fact_id, fingerprint))
    for hits in found.values():
        hits.sort(key=lambda hit: (-hit[0], hit[1]))
    return found


def _readable(
    classifications: frozenset[Classification],
    trust: frozenset[TrustClass],
    at: datetime,
) -> tuple[str, ...]:
    """The values of the clearance, trust and time conditions that end all
    three search statements. Each list is padded to its three places with
    repeats of its first; an empty one, which no authority passes, fails the
    statement. The conditions are written out in each statement because the
    statement registry takes one string literal at each site. The time is
    compared as text, so a year below 1000, which Python before 3.14 does
    not pad on Linux, is padded to the stored width."""
    levels = sorted(level.value for level in classifications)
    classes = sorted(kind.value for kind in trust)
    return (
        *levels,
        *levels[:1] * (len(Classification) - len(levels)),
        *classes,
        *classes[:1] * (len(TrustClass) - len(classes)),
        *[canonical_timestamp(at).rjust(27, "0")] * 4,
    )


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def _ranking_order(
    hit: tuple[float, str, str], recorded: Mapping[UUID, datetime] | None
) -> tuple[int, int, int]:
    """A pooled hit's place in recall ranking's order: the grade quantised to
    millionths as ``recall_pipeline`` quantises it, then newest, then id.
    Without recorded times (tools) the id decides among equal grades."""
    score, fact_id, _ = hit
    identity = UUID(fact_id)
    age = 0 if recorded is None else (recorded[identity] - _EPOCH) // _MICROSECOND
    return (-math.floor(score * 1_000_000 + 0.5), -age, identity.int)


def _bound(
    hits: Iterable[tuple[float, str, str]], bodies: Mapping[Any, Any], recipe: str
) -> Iterator[tuple[float, str, str]]:
    """The pooled hits whose fingerprint is that of the fact's body as read
    (``bodies``, octets by fact id). Lazy, so that a caller which stops at
    its limit hashes no body past it."""
    for hit in hits:
        try:
            expected = body_fingerprint(bodies[hit[1]].decode("utf-8"), recipe)
        except (SemanticEvidenceError, UnicodeDecodeError):
            continue
        if hit[2] == expected:
            yield hit


class _Guarded:
    """The projection embedder behind the shutdown flag: once it is set no
    provider call starts (ruling 7). It cancels nothing."""

    def __init__(self, inner: BatchEmbedder, closing: threading.Event) -> None:
        self._inner, self._closing = inner, closing

    @property
    def config(self) -> EmbedderIdentity:
        return self._inner.config

    async def create_batch(self, input_data_list: list[str], /) -> list[list[float]]:
        if self._closing.is_set():
            raise _Shutdown()
        return await self._inner.create_batch(input_data_list)


class PostgresIndex:
    """``IndexAdapter``, ``CoverageAuditor`` and ``SemanticEvidenceSource``
    on the catalogue's ``PostgresStore``. ``space`` is the embedding space
    the embedder belongs to; only composition pairs them."""

    def __init__(
        self,
        transactions: CatalogueTransactions,
        embedding: Embedding,
        *,
        space: str,
        recipe: EmbeddingRecipe | None = None,
        query_wait: float = QUERY_SECONDS,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        question_vectors: bool = False,
        statement_vectors: bool = False,
    ) -> None:
        # Either wrong pairing would give one embedder's rows the other's
        # identity, to be reused and audited as sound (security review r1).
        # Judged by the embedders themselves, whatever holds them.
        parts = (embedding, embedding.query, embedding.projection)
        configured = (
            recipe if recipe is not None and recipe.route == "compatible" else None
        )
        if configured is not None:
            if (
                space != configured.space
                or not isinstance(embedding, (CompatibleEmbedding, _Offline))
                or embedding.recipe != configured
            ):
                raise PostgresIndexError("embedding_space_refused")
        elif (
            space not in (EMBEDDING_SPACE, TEST_EMBEDDING_SPACE)
            or isinstance(embedding, CompatibleEmbedding)
            or (recipe is not None and space != recipe.space)
            or (
                any(isinstance(p, _DETERMINISTIC) for p in parts)
                and space != TEST_EMBEDDING_SPACE
            )
            or (
                any(isinstance(p, _PRODUCTION) for p in parts)
                and space != EMBEDDING_SPACE
            )
        ):
            raise PostgresIndexError("embedding_space_refused")
        self._transactions = transactions
        self._embedding = embedding
        self._recipe = configured
        self._retrieve_floor = (
            recipe.retrieve_similarity_floor
            if recipe is not None
            else DEFAULT_RETRIEVE_SIMILARITY_FLOOR
        )
        self.space = space
        self.dimension = (
            configured.dimension if configured is not None else EMBEDDING_DIMENSION
        )
        self.refusal: str | None = None
        self._clock = clock
        # The drift check's references for this space: read from the store
        # at each start, or taken by a start that found none and stored.
        # Never read on a request's path.
        self._references: CanaryVectors | None = None
        # The agreement of the two rounds of a start that took references.
        self.reference_agreement: float | None = None
        # The space's drift row that holds: confirmed by this process, or
        # found in the store (confirmed, or pending and not this process's
        # own). Set, it is the refusal ``embedding_drift``; only
        # ``rebuild-index`` removes it.
        self._hold: _DriftRow | None = None
        # This process's open mismatch: when, the lowest cosine and its
        # canary. It is stored as the space's pending row, and confirmation
        # is asked for only once the store is known to hold it.
        self._suspect: tuple[str, float, int] | None = None
        # Every drift row this process originated (its mismatches as
        # pending, its confirmations), never one it adopted: a pending row
        # among them is its own, not a hold.
        self._written: set[_DriftRow] = set()
        # The last reconciliation's outcome (``None`` before a start has
        # read the store); ``RETRY`` means a read or write is still owed.
        self._reconciled: Reconciled | None = None
        # For composition, reported once each: drift newly confirmed, and
        # the count of drift-state reads and writes that failed.
        self._confirmations: list[tuple[float, int]] = []
        self._failures = 0
        # When the last canary request ended, for pacing across rounds.
        self._last_canary_request = -math.inf
        self._closing = threading.Event()
        projection, query = embedding.projection, embedding.query
        self._projection = FactRepresentation(
            _Guarded(projection, self._closing),
            recipe=configured,
            batch_limits=_batch_limits(projection),
        )
        self._query = FactRepresentation(
            query, recipe=configured, role="query", batch_limits=_batch_limits(query)
        )
        self._query_wait = query_wait
        # A place is taken before its thread starts and given back by that
        # thread alone as its call ends, or by the caller if the thread never
        # started. The condition guards the queue for a place and the outcome
        # of the last call to end; it is never held together with the lock.
        # A start prunes the handles of threads that have already exited and
        # retains every other; the lock orders starts against close(), so
        # close() joins every retained thread and no thread is missing from
        # them unless it had already exited.
        self._query_slots = threading.BoundedSemaphore(QUERY_WORKERS)
        self._query_turn = threading.Condition()
        self._query_queue: deque[object] = deque()
        self._provider_hangs = False
        self._query_lock = threading.Lock()
        self._query_threads: list[threading.Thread] = []
        self._queries_closed = False
        self._close_lock = threading.Lock()
        self._closed = False
        # Plan decision 3: the space and both recipes, so that a row of
        # another space or recipe is neither scored nor reused.
        self.representation_sha256 = local_representation_sha256(configured)
        self.identity = hashlib.sha256(
            json.dumps(
                {
                    "space": space,
                    "pooled": self._projection.metadata()["sha256"],
                    "local": self.representation_sha256,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        # Question vectors: their own recipe and identity, part of neither
        # the body's identity nor the setting's. Projection and the audit
        # consult the settings, and graded recall that of the statements; the
        # stored rows are judged by the identity and, where they are written
        # or audited, the fingerprint. Statements are embedded by the
        # same recipe, so they share both; the fingerprint names the source.
        self.question_vectors = question_vectors
        self.statement_vectors = statement_vectors
        self.question_representation_sha256 = question_representation_sha256(
            configured, self._projection.metadata()["sha256"]
        )
        self.question_identity = question_identity(
            space, self.question_representation_sha256
        )

    # --- Lifecycle ----------------------------------------------------------

    def check_space(self) -> None:
        """Require every stored row, body or question, whatever the question
        setting, to belong to the configured space."""
        failed = False
        try:
            with self._transactions.store.read() as connection:
                other = connection.execute(
                    "SELECT 1 FROM fact_state WHERE space <> ? LIMIT 1",
                    (self.space,),
                ).fetchone()
                asked = connection.execute(
                    "SELECT 1 FROM fact_question WHERE space <> ? LIMIT 1",
                    (self.space,),
                ).fetchone()
        except _SEAM_FAILURES:
            failed = True
        if failed:
            raise PostgresIndexError("index_store_failed")
        if other is not None or asked is not None:
            raise PostgresIndexError(REBUILD_REQUIRED)

    def start(self) -> str | None:
        """Check the stored space and provider before enabling search."""
        if self._closing.is_set():
            return "index_shutdown"
        refusal = self.refusal
        permanent = refusal is not None and refusal not in RETRYABLE_STARTUP_REFUSALS
        try:
            self.check_space()
            if not permanent and not self._closing.is_set():
                self._probe_embedding()
        except (PostgresIndexError, EmbeddingError) as error:
            if not permanent or error.code == REBUILD_REQUIRED:
                refusal = error.code
        else:
            if not permanent:
                refusal = None
        if self._closing.is_set():
            return "index_shutdown"
        self.refusal = refusal
        return refusal

    def _probe_embedding(self) -> None:
        """The start's provider check, on the configured compatible route
        only: the canaries, through both sides, judged against this space's
        stored references and drift rows, read in one snapshot.

        * The snapshot is reconciled first (``_reconcile``): a hold (a
          confirmed row, or a pending row this process did not write) is
          the refusal ``embedding_drift`` with no provider call, until
          ``rebuild-index``; a failed read or write is a retried
          ``index_store_failed``, also with no provider call.
        * Stored references: one round, judged as the serving check judges
          it (``_judge``). Drift, or a hold found meanwhile, is
          ``embedding_drift``; an unanswered confirmation, or a drift row
          the store did not take, is a retried start that keeps what it
          owes.
        * No usable references and no indexed vector of the space: two
          rounds, the second in another request order, must agree before
          the first is stored and becomes the references
          (``embedding_unstable`` otherwise, retried; a failed write is
          ``index_store_failed``, retried). With indexed vectors,
          ``_stored_references`` refuses ``embedding_space_rebuild_required``.

        A round the provider answers with vectors the check cannot hold is
        ``embedding_invalid``, which refuses the start until a restart."""
        if not isinstance(self._embedding, CompatibleEmbedding):
            return
        try:
            rows, drift, indexed = self._read_drift_store()
        except PostgresIndexError:
            self._failures += 1
            self._reconciled = Reconciled.RETRY
            raise
        self._raise_unless_ready(self._reconcile(drift))
        self._references = _stored_references(rows, self.dimension, indexed=indexed)
        first = self._canaries()
        if not isinstance(first, CanaryVectors):
            if first.outcome == "unavailable":
                raise EmbeddingError(cast(EmbeddingCode, first.code))
            return
        if self._references is not None:
            result = self._judge(first)
            if result.outcome in ("drift", "held"):
                raise PostgresIndexError(EMBEDDING_DRIFT)
            if result.outcome in ("unavailable", "suspected"):
                if result.code == "index_store_failed":
                    raise PostgresIndexError(result.code)
                raise EmbeddingError(cast(EmbeddingCode, result.code))
            if self._reconciled is Reconciled.RETRY:
                # Answered and matched, but a delete is still owed.
                raise PostgresIndexError("index_store_failed")
            return
        second = self._canaries()
        if not isinstance(second, CanaryVectors):
            if second.outcome == "unavailable":
                raise EmbeddingError(cast(EmbeddingCode, second.code))
            return
        agreement, _ = _lowest_similarity(first, second)
        if agreement < DRIFT_MIN_SIMILARITY:
            raise PostgresIndexError(EMBEDDING_UNSTABLE)
        self._store_references(first)
        self._references = first
        self.reference_agreement = agreement
        if self._suspect is not None:
            # A mismatch judged against references now replaced means
            # nothing: its pending row goes with them.
            self._suspect = None
            self._raise_unless_ready(self._reconcile())

    def _raise_unless_ready(self, outcome: Reconciled) -> None:
        if outcome is Reconciled.HELD:
            raise PostgresIndexError(EMBEDDING_DRIFT)
        if outcome is Reconciled.RETRY:
            raise PostgresIndexError("index_store_failed")

    def _reconcile(self, rows: Sequence[Sequence[object]] | None = None) -> Reconciled:
        """The one reconciliation of the space's drift rows with this index,
        before any provider work: at a start (``rows``, its snapshot), each
        start retry, each check, before each round in ``_judge``, and at
        close while a write is owed; never on a request's path. It reads
        the rows (unless given), adopts a hold found there, and writes what
        this index owes: its hold, its open mismatch as pending, or the
        delete of its own pending row once that is settled.

        ``HELD`` when drift holds, ``RETRY`` when a read or write failed
        (each failure counted once for composition to log; what is owed
        stays owed), else ``READY``. A row that does not read back raises
        ``embedding_space_rebuild_required``."""
        try:
            stored = _drift_rows(self._read_drift_rows() if rows is None else rows)
        except PostgresIndexError as error:
            if error.code == REBUILD_REQUIRED:
                raise
            return self._retry()
        if self._hold is None:
            confirmed, pending = stored.get("confirmed"), stored.get("pending")
            if confirmed is not None:
                self._hold = confirmed
            elif pending is not None and pending not in self._written:
                self._hold = pending
            if self._hold is not None:
                self.refusal = EMBEDDING_DRIFT
        wanted = self._wanted()
        pending = stored.get("pending")
        if wanted is None:
            owed = pending is not None
        elif wanted[0] == "pending":
            owed = pending != wanted
        else:
            owed = "confirmed" not in stored or pending is not None
        if owed:
            try:
                self._write_drift(wanted)
            except PostgresIndexError:
                self._retry()
                return Reconciled.HELD if self._hold is not None else Reconciled.RETRY
        self._reconciled = (
            Reconciled.HELD if self._hold is not None else Reconciled.READY
        )
        return self._reconciled

    def _retry(self) -> Reconciled:
        self._failures += 1
        self._reconciled = Reconciled.RETRY
        return Reconciled.RETRY

    def _wanted(self) -> _DriftRow | None:
        """The drift row this index wants stored for its space: its hold,
        else its open mismatch as pending, else none."""
        if self._hold is not None:
            return self._hold
        if self._suspect is not None:
            return ("pending", *self._suspect)
        return None

    def _read_drift_store(
        self,
    ) -> tuple[list[Sequence[object]], list[Sequence[object]], bool]:
        """This space's stored references, its drift rows and whether it has
        an indexed vector, read in one snapshot at a start; never on a
        request's path. Another space's rows are not read. ``fact_state``
        alone answers the last: a fact's question rows are written only
        once its body rows are whole, so a space with question rows has
        state rows too."""
        failed = False
        try:
            with self._transactions.store.read() as connection:
                rows = connection.execute(
                    "SELECT side, canary, canary_sha256, vector "
                    "FROM embedding_reference WHERE space = ?",
                    (self.space,),
                ).fetchall()
                drift = connection.execute(
                    "SELECT state, detected_at, similarity, canary "
                    "FROM embedding_drift WHERE space = ?",
                    (self.space,),
                ).fetchall()
                indexed = connection.execute(
                    "SELECT 1 FROM fact_state WHERE space = ? LIMIT 1",
                    (self.space,),
                ).fetchall()
        except _SEAM_FAILURES:
            failed = True
        if failed:
            raise PostgresIndexError("index_store_failed")
        return list(rows), list(drift), bool(indexed)

    def _read_drift_rows(self) -> list[Sequence[object]]:
        """This space's drift rows alone, for ``_reconcile``."""
        failed = False
        try:
            with self._transactions.store.read() as connection:
                drift = connection.execute(
                    "SELECT state, detected_at, similarity, canary "
                    "FROM embedding_drift WHERE space = ?",
                    (self.space,),
                ).fetchall()
        except _SEAM_FAILURES:
            failed = True
        if failed:
            raise PostgresIndexError("index_store_failed")
        return list(drift)

    def _store_references(self, references: CanaryVectors) -> None:
        """The references in, one transaction, replacing this space's rows
        (damaged, or taken for other canary texts, while it had no indexed
        vector). Another space's rows stay: only ``rebuild-index`` deletes
        them. A failure is counted, and the start retried."""
        taken = canonical_timestamp(self._clock())

        def work(tx: CompoundTransaction) -> None:
            tx.execute("DELETE FROM embedding_reference WHERE space = ?", (self.space,))
            for side, position, digest, vector in _reference_rows(references):
                tx.execute(
                    "INSERT INTO embedding_reference (space, side, canary, "
                    "canary_sha256, vector, taken_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (self.space, side, position, digest, vector, taken),
                )

        try:
            self._compound(work)
        except PostgresIndexError:
            self._failures += 1
            raise

    def _write_drift(self, row: _DriftRow | None) -> None:
        """One transaction: the space's pending row out, then ``row`` in. A
        confirmed row already there stays as it is: the first
        confirmation's time and evidence. The state is in the key, as
        ``cairn_app`` cannot update a row."""

        def work(tx: CompoundTransaction) -> None:
            tx.execute(
                "DELETE FROM embedding_drift WHERE space = ? AND state = ?",
                (self.space, "pending"),
            )
            if row is None:
                return
            if row[0] == "confirmed" and tx.query(
                "SELECT 1 FROM embedding_drift WHERE space = ? AND state = ?",
                (self.space, "confirmed"),
            ):
                return
            tx.execute(
                "INSERT INTO embedding_drift (space, state, detected_at, "
                "similarity, canary) VALUES (?, ?, ?, ?, ?)",
                (self.space, *row),
            )

        self._compound(work)

    def take_drift_reports(self) -> tuple[list[tuple[float, int]], int]:
        """Drift newly confirmed since the last call (lowest cosine and
        canary, each once) and the count of drift-state reads and writes
        that failed, for composition to count and log once each, whatever
        a start, retry, check or close returned. Called only between
        calls into the index, never during one."""
        confirmations, self._confirmations = self._confirmations, []
        failures, self._failures = self._failures, 0
        return confirmations, failures

    @property
    def drift_held(self) -> tuple[str, float, int] | None:
        """A hold found in the store rather than confirmed by this process:
        its state ('pending' or 'confirmed'), lowest cosine and canary,
        for the start's log line."""
        if self._hold is None or self._hold in self._written:
            return None
        return self._hold[0], self._hold[2], self._hold[3]

    @property
    def drift_hold(self) -> bool:
        """Whether semantic search is refused for drift: a hold, or a start
        held while its own mismatch is unresolved. A mismatch awaiting its
        confirmation while serving refuses nothing."""
        return self.drift_state().status == "held"

    def drift_state(self) -> EmbeddingDriftState:
        """``drift_hold`` and the row behind it, for ``diagnose``: from
        memory alone, on any thread, with no read, provider call or lock.
        Each attribute is read once, in the reverse of the order in which
        ``_judge`` writes them, so that a mismatch turning into confirmed
        drift meanwhile shows ``held`` throughout. A mismatch open at a
        refused start is held as pending whatever the reason (the next start
        holds its row too), except when the stored rows do not read back."""
        if self._recipe is None:
            return EmbeddingDriftState("no_check")
        refusal = self.refusal
        suspect = self._suspect
        hold = self._hold
        if hold is not None:
            state: Literal["pending", "confirmed"] = (
                "confirmed" if hold[0] == "confirmed" else "pending"
            )
            return EmbeddingDriftState("held", state, *hold[1:])
        if refusal not in (None, REBUILD_REQUIRED) and suspect is not None:
            return EmbeddingDriftState("held", "pending", *suspect)
        if refusal is not None or self._reconciled is None:
            return EmbeddingDriftState("undetermined")
        return EmbeddingDriftState("not_held")

    @property
    def drift_retry_due(self) -> bool:
        """Whether a drift-state read or write is owed: check again soon."""
        return self._reconciled is Reconciled.RETRY

    @property
    def checks_drift(self) -> bool:
        """Whether this index has a drift check: the compatible route."""
        return isinstance(self._embedding, CompatibleEmbedding)

    def check_drift(self) -> DriftCheck:
        """The serving check, run on a worker thread beside the delivery
        loop. A hold is ``held`` at once (retrying a write still owed). Else
        it reconciles first: a hold found is ``held``; a failed read or
        write is ``unavailable`` (or ``suspected``, with an open mismatch)
        with ``index_store_failed`` and no provider work. Only then a round
        of canaries against the references, judged by ``_judge``. Drift rows
        that do not read back refuse ``embedding_space_rebuild_required``.
        Nothing here or elsewhere clears a hold."""
        try:
            return self._check()
        except PostgresIndexError as error:
            if error.code != REBUILD_REQUIRED:
                raise
            self.refusal = REBUILD_REQUIRED
            return DriftCheck("skipped")

    def _check(self) -> DriftCheck:
        if self._hold is not None:
            if self._reconciled is Reconciled.RETRY:
                self._reconcile()
            return DriftCheck("held")
        if (
            self.refusal is not None
            or not isinstance(self._embedding, CompatibleEmbedding)
            or self._references is None
            or self._closing.is_set()
        ):
            return DriftCheck("skipped")
        outcome = self._reconcile()
        if outcome is not Reconciled.READY:
            return self._stopped(outcome)
        vectors = self._canaries()
        if not isinstance(vectors, CanaryVectors):
            return self._unanswered(vectors)
        return self._judge(vectors)

    def _stopped(self, outcome: Reconciled) -> DriftCheck:
        """What a reconciliation that is not ``READY`` ends a pass with."""
        if outcome is Reconciled.HELD:
            return DriftCheck("held")
        if self._suspect is not None:
            return DriftCheck(
                "suspected", *self._suspect[1:], code="index_store_failed"
            )
        return DriftCheck("unavailable", code="index_store_failed")

    def _judge(self, vectors: CanaryVectors) -> DriftCheck:
        """One answered round against the references, after a ``READY``
        reconciliation. A round below the threshold needs a second answered
        round below it to be drift: one that came before it in this process
        (a kept mismatch) or one asked for at once, but only once the
        mismatch is stored as the space's pending row (``_reconcile``
        ``READY``). A stop, a shutdown or a crash while it is open leaves
        the pending row, which the next start holds as drift until
        ``rebuild-index``; only an answered round in this process that
        matches deletes it. A hold found by any reconciliation here ends
        judgement as ``held``, and nothing clears it.

        The refusal ``embedding_drift`` is set here, and by ``_reconcile``
        finding a hold, and nowhere else: the one place that decides what
        drift does (recall by words only, projection held). Confirmed drift
        is stored as the space's confirmed row, during shutdown too, and
        queued once for ``take_drift_reports``."""
        references = cast(CanaryVectors, self._references)
        similarity, canary = _lowest_similarity(references, vectors)
        if similarity >= DRIFT_MIN_SIMILARITY:
            kept, self._suspect = self._suspect, None
            if kept is None:
                return DriftCheck("match", similarity, canary)
            if self._reconcile() is Reconciled.HELD:
                return DriftCheck("held")
            return DriftCheck("unconfirmed", *kept[1:])
        if self._suspect is None:
            self._suspect = (canonical_timestamp(self._clock()), similarity, canary)
            self._written.add(("pending", *self._suspect))
            outcome = self._reconcile()
            if outcome is not Reconciled.READY:
                return self._stopped(outcome)
            again = self._canaries()
            if not isinstance(again, CanaryVectors):
                return self._unanswered(again)
            confirmed, worst = _lowest_similarity(references, again)
            if confirmed >= DRIFT_MIN_SIMILARITY:
                self._suspect = None
                if self._reconcile() is Reconciled.HELD:
                    return DriftCheck("held")
                return DriftCheck("unconfirmed", similarity, canary)
            similarity, canary = confirmed, worst
        self._hold = (
            "confirmed",
            canonical_timestamp(self._clock()),
            similarity,
            canary,
        )
        self._suspect = None  # After the hold: ``drift_state`` reads the hold last.
        self._written.add(self._hold)
        self.refusal = EMBEDDING_DRIFT
        self._confirmations.append((similarity, canary))
        self._reconcile()
        return DriftCheck("drift", similarity, canary)

    def _unanswered(self, failure: DriftCheck) -> DriftCheck:
        """A round the provider did not answer: ``suspected`` while a
        mismatch is kept, so that it is reported and confirmed soon."""
        if failure.outcome == "unavailable" and self._suspect is not None:
            return DriftCheck("suspected", *self._suspect[1:], code=failure.code)
        return failure

    def _canaries(self) -> CanaryVectors | DriftCheck:
        """One round, paced at ``CANARY_REQUEST_SECONDS`` and ended at the
        first request due after ``DRIFT_ROUND_SECONDS``. A failure, or a
        round cut short by its deadline, is ``unavailable``; one cut short
        by shutdown is ``skipped``."""
        embedding = cast(CompatibleEmbedding, self._embedding)
        deadline = time.monotonic() + DRIFT_ROUND_SECONDS

        def pause() -> bool:
            # Paced from the end of the last request of any round, answered
            # or failed, a confirmation's and a start retry's included: a
            # slow request or a round boundary is no burst.
            wait = self._last_canary_request + CANARY_REQUEST_SECONDS
            if self._closing.wait(max(0.0, wait - time.monotonic())):
                return True
            return self._closing.is_set() or time.monotonic() > deadline

        def finished() -> None:
            self._last_canary_request = time.monotonic()

        code: str | None = None
        try:
            vectors = embedding.canary_vectors(pause=pause, finished=finished)
        except EmbeddingError as error:
            code = error.code
        if code is not None:
            return DriftCheck("unavailable", code=code)
        if vectors is not None:
            if not _unit_round(vectors, self.dimension):
                # Answered, but not vectors the check can hold or judge (a
                # response of subnormal components normalises to more than
                # unit length): the provider's invalid response, never drift.
                return DriftCheck("unavailable", code="embedding_invalid")
            return vectors
        if self._closing.is_set():
            return DriftCheck("skipped")
        return DriftCheck("unavailable", code="embedding_unavailable")

    def request_close(self) -> None:
        """Composition's, not the port's: no provider call for a fact starts
        after this, and ``project`` answers ``index_shutdown``. Idempotent,
        non-blocking; a call in flight finishes or times out by itself."""
        self._closing.set()

    def close(self) -> None:
        """Refuses new queries and those waiting for a place, then runs one
        more reconciliation while a drift-state read or write is owed (a
        failure is counted for ``take_drift_reports``), joins the retained
        query threads (a start prunes only those that have already exited),
        and only then closes the embedder, whose clients an active call may
        be using (design note 2b, decision 4). It returns once all query
        threads have exited, so nothing of theirs runs afterwards. That
        waits for each call to end by the query client's deadline (3 s for
        each provider request), not by the request's wait.
        Idempotent: a second call waits for the first to finish, then
        returns."""
        self.request_close()
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            with self._query_lock:
                self._queries_closed = True
                threads = list(self._query_threads)
            with self._query_turn:
                self._query_turn.notify_all()
            if self._reconciled is Reconciled.RETRY:
                # The last chance to write what the store refused. It needs no
                # query, and the store may keep it waiting.
                with contextlib.suppress(PostgresIndexError):
                    self._reconcile()
            for thread in threads:
                thread.join()
            self._embedding.close()

    # --- Writes (rulings 7 to 9; design note 2b, decision 2) ----------------

    def project(self, state: ProjectedFactState) -> FactProjected | ProjectionFailed:
        if self.refusal is not None:
            return ProjectionFailed(self.refusal)
        if self._closing.is_set():
            return ProjectionFailed("index_shutdown")
        fact_id = str(state.fact_id)
        try:
            fingerprint = local_body_fingerprint(state.body, self._recipe)
            slots = _slot_count(state.body)
        except (FactVectorError, SemanticEvidenceError):
            return ProjectionFailed("vector_invalid")
        held = self._whole(fact_id, fingerprint, slots)
        if not held.body:
            code: str | None = None
            fault: ProviderFault | None = None
            try:
                values = run_embedding(embed_local(state.body, self._projection))
            except _Shutdown:
                code = "index_shutdown"
            except EmbeddingError as error:
                code, fault = error.code, error.fault
            except FactVectorError:
                code = "vector_invalid"
            if code is not None:
                return ProjectionFailed(code, fault)
            if len(values.vectors) != slots:
                return ProjectionFailed("vector_invalid")
            if self._closing.is_set():
                return ProjectionFailed("index_shutdown")
            if self.refusal is not None:
                # Refused while this fact was embedded (drift confirmed): its
                # vectors may be the changed model's, so nothing is written
                # and delivery keeps the outbox row.
                return ProjectionFailed(self.refusal)
            try:
                pooled = vector_text(values.pooled, dimension=self.dimension)
                refused = self._replace(fact_id, fingerprint, pooled, values.vectors)
            except PostgresIndexError as error:
                if error.code != "vector_invalid":
                    raise
                return ProjectionFailed(error.code)
            if refused is not None:
                return ProjectionFailed(refused)
        for source, questions in held.owed:
            result = self._project_questions(fact_id, source, questions)
            if isinstance(result, ProjectionFailed):
                return result
        return FactProjected()

    def _project_questions(
        self, fact_id: str, source: str, questions: tuple[str, ...]
    ) -> FactProjected | ProjectionFailed:
        """The fact's questions of one source (the author's, or its derived
        statements), once its body rows are whole (so that a fact with
        question rows always has a state row). With none owed, its stale
        rows of that source go. Otherwise one provider request (as
        the batch limits allow) on the guarded projection client, then, if
        nothing refused or closed meanwhile, one transaction that replaces
        the fact's rows of that source. Every question write, the delete
        included, is admitted inside the writer gate (``_refused``). A
        failure leaves the body rows, and those of a source already
        written, committed and returns a closed code, so delivery keeps
        the outbox row and the retry, which reuses them, embeds what is
        still owed alone."""
        if not questions:
            refused = self._replace_questions(fact_id, source, "", ())
            return FactProjected() if refused is None else ProjectionFailed(refused)
        if self.refusal is not None:
            return ProjectionFailed(self.refusal)
        if self._closing.is_set():
            return ProjectionFailed("index_shutdown")
        code: str | None = None
        fault: ProviderFault | None = None
        try:
            vectors = run_embedding(self._embed_questions(questions))
        except _Shutdown:
            code = "index_shutdown"
        except EmbeddingError as error:
            code, fault = error.code, error.fault
        except FactVectorError:
            code = "vector_invalid"
        if code is not None:
            return ProjectionFailed(code, fault)
        if len(vectors) != len(questions):
            return ProjectionFailed("vector_invalid")
        if self._closing.is_set():
            return ProjectionFailed("index_shutdown")
        if self.refusal is not None:
            # Refused while the questions were embedded: as for a body,
            # nothing is written.
            return ProjectionFailed(self.refusal)
        try:
            embeddings = [
                vector_text(
                    quantize_unit(vector, self.dimension),
                    unit=True,
                    dimension=self.dimension,
                )
                for vector in vectors
            ]
        except (PostgresIndexError, FactVectorError):
            return ProjectionFailed("vector_invalid")
        fingerprint = question_fingerprint(
            self.question_representation_sha256, source, questions
        )
        refused = self._replace_questions(fact_id, source, fingerprint, embeddings)
        return FactProjected() if refused is None else ProjectionFailed(refused)

    async def _embed_questions(self, questions: tuple[str, ...]) -> list[list[float]]:
        """Each question as stored, LF as a space, one input each and never
        chunked: a question is at most 200 bytes and a statement 400, and
        the configured input limit at least 512 beside the prefix."""
        texts = [question.replace("\n", " ") for question in questions]
        return [vector async for vector in self._projection.embed_chunks(texts)]

    def _whole(self, fact_id: str, fingerprint: str, slots: int) -> "_Held":
        """The reuse check, all reads in one snapshot: a state row of this
        space, identity, fingerprint and slot count, and exactly ordinals 0 to
        ``slots - 1`` (the key and the CHECK make count and maximum enough).
        With question vectors on, also the fact's descriptor; with statement
        vectors on, its derived statements; with either, its question rows
        grouped by source and stamp (``_owed``).
        One primary-key read per fact at write time, never per query."""
        failed = False
        described: list[Sequence[object]] = []
        derived: list[Sequence[object]] = []
        groups: list[Sequence[object]] = []
        try:
            with self._transactions.store.read() as connection:
                state = connection.execute(
                    "SELECT space, identity, fingerprint, slot_count, vector_dims(pooled) FROM fact_state "
                    "WHERE fact_id = ?",
                    (fact_id,),
                ).fetchall()
                chunks = connection.execute(
                    "SELECT count(*), max(ordinal), min(vector_dims(embedding)), "
                    "max(vector_dims(embedding)) FROM fact_chunk WHERE fact_id = ?",
                    (fact_id,),
                ).fetchall()
                if self.question_vectors:
                    described = connection.execute(
                        "SELECT descriptor FROM fact_descriptors WHERE fact_id = ?",
                        (fact_id,),
                    ).fetchall()
                if self.question_vectors or self.statement_vectors:
                    groups = connection.execute(
                        "SELECT source, space, identity, fingerprint, count(*), "
                        "max(ordinal), min(vector_dims(embedding)), "
                        "max(vector_dims(embedding)) FROM fact_question "
                        "WHERE fact_id = ? GROUP BY source, space, identity, fingerprint",
                        (fact_id,),
                    ).fetchall()
                if self.statement_vectors:
                    derived = connection.execute(
                        "SELECT descriptor FROM fact_derived_descriptors "
                        "WHERE fact_id = ? AND recipe = ?",
                        (fact_id, QUESTION_SOURCE_STATEMENTS),
                    ).fetchall()
        except _SEAM_FAILURES:
            failed = True
        if failed:
            raise PostgresIndexError("index_store_failed")
        body = [tuple(row) for row in state] == [
            (self.space, self.identity, fingerprint, slots, self.dimension)
        ] and [tuple(row) for row in chunks] == [
            (slots, slots - 1, self.dimension, self.dimension)
        ]
        return _Held(
            body,
            self._owed(
                described[0][0] if described else None,
                derived[0][0] if derived else None,
                groups,
            ),
        )

    def _owed(
        self, described: object, derived: object, groups: Iterable[Sequence[object]]
    ) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """The sources whose setting is on and whose rows are not whole
        (``_questions_whole``), each with its texts, author first: what a
        projection writes and the audit reports. ``described`` and
        ``derived`` are the stored descriptor and ``statements/v1`` row, or
        ``None``. A source whose setting is off is never judged."""
        needed: list[tuple[str, tuple[str, ...]]] = []
        if self.question_vectors:
            needed.append((QUESTION_SOURCE_AUTHOR, _author_questions(described)))
        if self.statement_vectors:
            needed.append((QUESTION_SOURCE_STATEMENTS, _statements(derived)))
        rows = tuple(groups)
        return tuple(
            (source, questions)
            for source, questions in needed
            if not self._questions_whole(source, questions, rows)
        )

    def _questions_whole(
        self,
        source: str,
        questions: tuple[str, ...],
        groups: Iterable[Sequence[object]],
    ) -> bool:
        """Whether a fact's rows of one source are exactly what it needs:
        none for no questions; else one group of this space, question
        identity and fingerprint, with ``len(questions)`` rows at ordinals 0
        to ``len(questions) - 1`` (the key and the CHECK make count and
        maximum enough), each of the configured width. ``groups`` are the
        fact's rows grouped by source, space, identity and fingerprint, the
        source first; another source's rows are not judged here."""
        stored = [tuple(row[1:]) for row in groups if row[0] == source]
        if not questions:
            return not stored
        count = len(questions)
        expected = question_fingerprint(
            self.question_representation_sha256, source, questions
        )
        return stored == [
            (
                self.space,
                self.question_identity,
                expected,
                count,
                count - 1,
                self.dimension,
                self.dimension,
            )
        ]

    def _replace_questions(
        self, fact_id: str, source: str, fingerprint: str, embeddings: Sequence[str]
    ) -> str | None:
        """One transaction under the shared writer gate: the fact's rows of
        ``source`` out, then one row per question in. With no embeddings it only
        deletes. Nothing is written, and the refusal's code returned, when
        ``_refused`` finds drift or shutdown once the gate is held. As for
        ``_replace``, a lost commit acknowledgement leaves either the
        complete replacement or the prior rows, and the replay's reuse check
        settles which."""

        def work(tx: CompoundTransaction) -> str | None:
            refused = self._refused()
            if refused is not None:
                return refused
            tx.execute(
                "DELETE FROM fact_question WHERE fact_id = ? AND source = ?",
                (fact_id, source),
            )
            for ordinal, embedding in enumerate(embeddings):
                tx.execute(
                    "INSERT INTO fact_question (fact_id, source, ordinal, space, "
                    "identity, fingerprint, embedding) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?::text::vector)",
                    (
                        fact_id,
                        source,
                        ordinal,
                        self.space,
                        self.question_identity,
                        fingerprint,
                        embedding,
                    ),
                )
            return None

        return self._compound(work)

    def _refused(self) -> str | None:
        """Shutdown's or the refusal's code, or ``None`` to write. Called
        first inside a write's transaction, so under the writer gate: a
        shutdown or a drift confirmed while the write waited for the gate,
        or while the vectors were embedded or the reuse check read, stops
        it there, before its first statement."""
        if self._closing.is_set():
            return "index_shutdown"
        return self.refusal

    def _replace(
        self, fact_id: str, fingerprint: str, pooled: str, chunks: Sequence[object]
    ) -> str | None:
        """One transaction under the shared writer gate: chunks, then state,
        out; state, then each chunk, in. A failure before the commit rolls it
        all back: the fact's prior rows remain exactly as they were, and
        those may be defective or absent, which is why it was being
        projected. When the commit's acknowledgement is lost
        (``commit_outcome_unknown``) one of two states remains, never a
        mixture: the complete replacement, if the commit took effect, or
        those prior rows as they were, if it did not. Either way this raises,
        delivery keeps the fact's outbox row, and its replay settles which
        through the reuse check: a complete replacement is reused, anything
        else is embedded and replaced again. Nothing is written, and the
        refusal's code returned, when ``_refused`` finds drift or shutdown
        once the gate is held."""

        def work(tx: CompoundTransaction) -> str | None:
            refused = self._refused()
            if refused is not None:
                return refused
            tx.execute("DELETE FROM fact_chunk WHERE fact_id = ?", (fact_id,))
            tx.execute("DELETE FROM fact_state WHERE fact_id = ?", (fact_id,))
            tx.execute(
                "INSERT INTO fact_state (fact_id, identity, space, fingerprint, "
                "slot_count, pooled) VALUES (?, ?, ?, ?, ?, ?::text::vector)",
                (fact_id, self.identity, self.space, fingerprint, len(chunks), pooled),
            )
            for ordinal, chunk in enumerate(chunks):
                tx.execute(
                    "INSERT INTO fact_chunk (fact_id, ordinal, embedding) "
                    "VALUES (?, ?, ?::text::vector)",
                    (
                        fact_id,
                        ordinal,
                        vector_text(chunk, unit=True, dimension=self.dimension),
                    ),
                )
            return None

        return self._compound(work)

    def clear(self, partition_keys: tuple[str, ...] | None) -> None:
        """The vector tables, questions first, and with them the drift
        check's references and recorded drift, in one transaction, for
        ``rebuild-index`` only; nothing else is touched. The first start
        after it takes references from the provider then configured. Its
        one caller clears everything (``projection/rebuild.py``)."""
        if partition_keys is not None:
            raise PostgresIndexError("clear_partitions_unsupported")

        def work(tx: CompoundTransaction) -> None:
            tx.execute("DELETE FROM fact_question")
            tx.execute("DELETE FROM fact_chunk")
            tx.execute("DELETE FROM fact_state")
            tx.execute("DELETE FROM embedding_reference")
            tx.execute("DELETE FROM embedding_drift")

        self._compound(work)

    def _compound[T](self, work: Callable[[CompoundTransaction], T]) -> T:
        failed = False
        try:
            result = self._transactions.execute_compound(work)
        except _SEAM_FAILURES:
            failed = True
        if failed:
            raise PostgresIndexError("index_store_failed")
        return result

    # --- Repair (ruling 8; design note 2b, decision 3) ----------------------

    def coverage_audit(self, partition_key: str) -> CoverageAudit:
        """Every fact of the partition with a state row (``present``), and
        those whose rows have another space or identity, carry a wrong fingerprint or
        slot count or width, or lack chunks 0 to ``slot_count - 1`` at the
        configured width (``defective``). While question vectors are on, a
        fact with a state row is also defective when its author question
        rows are not whole (``_questions_whole``): its questions lack them,
        or it has author rows and no questions. While statement vectors are
        on, the same holds of its derived statements and their rows. A
        source whose setting is off is not judged, and with both off no
        question row is read. A fact with a state row
        whose body is not valid UTF-8 is defective: nothing can confirm its
        rows. The one outbox row repair writes for it waits, unprojected,
        until the body is repaired."""
        realm, (segments,) = _split((partition_key,))
        failed = False
        described: list[Sequence[object]] = []
        derived: list[Sequence[object]] = []
        groups: list[Sequence[object]] = []
        try:
            with self._transactions.store.read() as connection:
                facts = connection.execute(
                    "SELECT f.fact_id, cairn.octets(f.body), s.space, s.identity, s.fingerprint, "
                    "s.slot_count, vector_dims(s.pooled) FROM facts f LEFT JOIN fact_state s "
                    "ON s.fact_id = f.fact_id "
                    "WHERE f.realm_id = ? AND f.scope_segments = ?",
                    (realm, segments),
                ).fetchall()
                chunks = connection.execute(
                    "SELECT c.fact_id, count(*), max(c.ordinal), "
                    "min(vector_dims(c.embedding)), max(vector_dims(c.embedding)) FROM fact_chunk c "
                    "JOIN facts f ON f.fact_id = c.fact_id "
                    "WHERE f.realm_id = ? AND f.scope_segments = ? "
                    "GROUP BY c.fact_id",
                    (realm, segments),
                ).fetchall()
                if self.question_vectors:
                    described = connection.execute(
                        "SELECT d.fact_id, d.descriptor FROM fact_descriptors d "
                        "JOIN facts f ON f.fact_id = d.fact_id "
                        "WHERE f.realm_id = ? AND f.scope_segments = ?",
                        (realm, segments),
                    ).fetchall()
                if self.question_vectors or self.statement_vectors:
                    groups = connection.execute(
                        "SELECT q.fact_id, q.source, q.space, q.identity, "
                        "q.fingerprint, count(*), max(q.ordinal), "
                        "min(vector_dims(q.embedding)), max(vector_dims(q.embedding)) "
                        "FROM fact_question q JOIN facts f ON f.fact_id = q.fact_id "
                        "WHERE f.realm_id = ? AND f.scope_segments = ? "
                        "GROUP BY q.fact_id, q.source, q.space, q.identity, "
                        "q.fingerprint",
                        (realm, segments),
                    ).fetchall()
                if self.statement_vectors:
                    derived = connection.execute(
                        "SELECT d.fact_id, d.descriptor "
                        "FROM fact_derived_descriptors d "
                        "JOIN facts f ON f.fact_id = d.fact_id "
                        "WHERE d.recipe = ? AND f.realm_id = ? "
                        "AND f.scope_segments = ?",
                        (QUESTION_SOURCE_STATEMENTS, realm, segments),
                    ).fetchall()
        except _SEAM_FAILURES:
            failed = True
        if failed:
            raise PostgresIndexError("index_store_failed")
        held = {row[0]: tuple(row[1:]) for row in chunks}
        descriptors = {row[0]: row[1] for row in described}
        statements = {row[0]: row[1] for row in derived}
        grouped: dict[object, list[Sequence[object]]] = {}
        for row in groups:
            grouped.setdefault(row[0], []).append(tuple(row[1:]))
        present: set[str] = set()
        defective: set[str] = set()
        for fact_id, octets, space, identity, fingerprint, slot_count, width in facts:
            if identity is None:
                continue  # no state row: absent, not defective
            present.add(fact_id)
            try:
                body = octets.decode("utf-8")
                slots = _slot_count(body)
                whole = (
                    space == self.space
                    and identity == self.identity
                    and fingerprint == local_body_fingerprint(body, self._recipe)
                    and slot_count == slots
                    and width == self.dimension
                    and held.get(fact_id)
                    == (slots, slots - 1, self.dimension, self.dimension)
                )
            except (
                FactVectorError,
                SemanticEvidenceError,
                TypeError,
                UnicodeDecodeError,
            ):
                whole = False
            if whole:
                whole = not self._owed(
                    descriptors.get(fact_id),
                    statements.get(fact_id),
                    grouped.get(fact_id, ()),
                )
            if not whole:
                defective.add(fact_id)
        return CoverageAudit(frozenset(present), frozenset(defective), 0)

    def set_coverage_verified(self, verified: bool) -> None:
        """Accepted so that repair runs (``projection/repair.py``), and never
        read: on PostgreSQL search is not switched off (rulings 2 and 3)."""

    # --- Search (plan decisions 5 and 13; design note 2b, decisions 4, 5) ---

    @property
    def embedding_recipe(self) -> EmbeddingRecipe | None:
        """The configured representation used to stamp memory evidence."""
        return self._recipe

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
        """Retrieve's plain search over pooled vectors: per partition the
        facts scoring strictly above the recipe's floor, best first, ``fact_id`` on ties,
        cut at ``limit``, then deduplicated in partition order. Only facts
        of these classifications and trust classes, recorded, valid and not
        invalidated at ``at``, are candidates, so that no other takes a place
        under ``limit``. That admits nothing: the authority reconciles every
        candidate. Blank asks nothing and returns nothing. A store that is
        unreachable or fenced raises as itself, so that the caller can tell
        an outage."""
        size = _utf8_length(query) if type(query) is str else None
        if size is None:
            raise PostgresIndexError("invalid_query")
        if size > _QUERY_MAX_BYTES:
            raise PostgresIndexError("query_too_large")
        if type(limit) is not int or limit < 1:
            raise PostgresIndexError("invalid_limit")
        if not query.strip() or not partition_keys:
            return ()
        realm, segments, tags = self._requested(partition_keys)
        vector = self._query_vector(query)
        # A filter can be evaluated out of order. Each distance call guards
        # its own row and compares with the width enforced by _query_vector.
        score = (self.identity, self.dimension, vector)
        readable = _readable(classifications, trust, at)
        failed = False
        try:
            with self._transactions.store.read() as connection:
                rows = connection.execute(
                    "SELECT s.fact_id, md5(f.scope_segments), s.fingerprint, "
                    "(2 - CASE WHEN s.identity = ? AND vector_dims(s.pooled)::bigint = ? "
                    "THEN cosine_distance(s.pooled, ?::text::vector) END) / 2 "
                    "FROM fact_state s JOIN facts f ON f.fact_id = s.fact_id "
                    "WHERE f.realm_id = ? AND f.scope_segments IN (?, ?, ?, ?, ?, "
                    "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) AND s.identity = ? "
                    "AND (2 - CASE WHEN s.identity = ? AND vector_dims(s.pooled)::bigint = ? "
                    "THEN cosine_distance(s.pooled, ?::text::vector) END) / 2 "
                    "> ?::double precision "
                    "AND (2 - CASE WHEN s.identity = ? AND vector_dims(s.pooled)::bigint = ? "
                    "THEN cosine_distance(s.pooled, ?::text::vector) END) / 2 "
                    "<= '1'::double precision "
                    "AND f.classification IN (?, ?, ?) AND f.trust IN (?, ?, ?) "
                    "AND f.recorded_at <= ? AND (f.valid_from IS NULL OR f.valid_from <= ?) "
                    "AND (f.valid_to IS NULL OR f.valid_to > ?) "
                    "AND NOT EXISTS (SELECT 1 FROM fact_invalidations i "
                    "WHERE i.fact_id = f.fact_id AND i.invalidated_at <= ?)",
                    (
                        *score,
                        realm,
                        *segments,
                        self.identity,
                        *score,
                        self._retrieve_floor,
                        *score,
                        *readable,
                    ),
                ).fetchall()
        except (StoreUnavailable, StoreFenced):
            raise
        except _SEAM_FAILURES:
            failed = True
        if failed:
            raise PostgresIndexError("index_store_failed")
        if self.refusal is not None:
            # Refused since the query was embedded or while scoring: the
            # hits may be the changed model's, so retrieve falls back.
            raise _PostgresQueryEmbeddingError(self.refusal)
        eligible = _eligible(rows, tags, floor=self._retrieve_floor)
        found: dict[UUID, None] = {}
        for key in dict.fromkeys(partition_keys):
            for _, fact_id, _ in eligible[key][:limit]:
                found.setdefault(UUID(fact_id))
        return tuple(found)

    def search_with_evidence(
        self,
        query: str,
        limit: int,
        partition_keys: tuple[str, ...],
        admitted: frozenset[UUID] | None = None,
    ) -> SemanticEvidence:
        """The steps below in one call, scoring in a read of this
        index's own: for tools and tests, never for disclosure, whose
        snapshot is another read's. It scores the facts current by this
        index's clock, of any classification and trust. Without
        ``admitted`` it fails closed."""
        try:
            prepared = self.prepare_evidence(query, limit, partition_keys)
            if cast(_Prepared, prepared).vector is None:  # blank: reads nothing
                scored: object = _Scored(cast(_Prepared, prepared), (), ())
            else:
                with self._transactions.store.read() as connection:
                    scored = self.scored_evidence(
                        connection,
                        prepared,
                        classifications=frozenset(Classification),
                        trust=frozenset(TrustClass),
                        at=self._clock(),
                    )
                    scored = self.statement_evidence(
                        connection, scored, cast(frozenset[UUID], admitted)
                    )
            return self.admitted_evidence(scored, cast(frozenset[UUID], admitted))
        except Exception:
            pass
        raise SemanticEvidenceError()

    def prepare_evidence(
        self,
        query: str,
        limit: int,
        partition_keys: tuple[str, ...],
        *,
        queue: bool = True,
    ) -> object:
        """Graded recall, step one, with no catalogue read open: the
        request's checks and its query embedding, waited for as ``search``
        waits; without ``queue`` it does not wait for a place, and fails at
        once when none is free. ``limit`` is validated and not applied: the authority caps
        pooled membership per partition after admission. Any failure raises
        ``SemanticEvidenceError`` for lexical fallback."""
        try:
            if (
                type(limit) is not int
                or limit < 1
                or type(partition_keys) is not tuple
                or not 1 <= len(partition_keys) <= PARTITION_LIMIT
                or len(set(partition_keys)) != len(partition_keys)
            ):
                raise PostgresIndexError("invalid_partitions")
            query_hash = query_sha256(query)
            if not query.strip():
                return _Prepared(query_hash, partition_keys, "", [], {}, None)
            realm, segments, tags = self._requested(partition_keys)
            vector = self._query_vector(query, queue=queue)
            return _Prepared(query_hash, partition_keys, realm, segments, tags, vector)
        except Exception:
            pass
        raise SemanticEvidenceError()

    def scored_evidence(
        self,
        connection: object,
        prepared: object,
        *,
        classifications: frozenset[Classification],
        trust: frozenset[TrustClass],
        at: datetime,
    ) -> object:
        """Step two, inside the caller's read, on its connection: the
        disclosure read's snapshot, so that what is graded is what is
        admitted. Only facts of these classifications and trust classes,
        recorded, valid and not invalidated at ``at``, are scored, so that
        no distance is computed for any other. That bounds the work and
        admits nothing: ``admitted_evidence`` still takes the facts the
        authority admitted. A failure raises ``SemanticEvidenceError``;
        the caller's transaction is then failed and must be ended."""
        try:
            if type(prepared) is not _Prepared:
                raise PostgresIndexError("invalid_partitions")
            if prepared.vector is None:
                return _Scored(prepared, (), ())
            if self.refusal is not None:
                # Refused since step one embedded the query (drift): its
                # vector may be the changed model's, so nothing is scored.
                raise PostgresIndexError(self.refusal)
            rows, pooled_rows = self._graded(
                cast(StoreConnection, connection),
                prepared,
                classifications,
                trust,
                at,
            )
            if self.refusal is not None:
                # Refused while scoring: the grades may be the changed
                # model's, so none is accepted for disclosure.
                raise PostgresIndexError(self.refusal)
            return _Scored(prepared, tuple(rows), tuple(pooled_rows))
        except Exception:
            pass
        raise SemanticEvidenceError()

    def statement_evidence(
        self,
        connection: object,
        scored: object,
        admitted: frozenset[UUID],
        recorded: Mapping[UUID, datetime] | None = None,
    ) -> object:
        """Between steps two and three, with statement vectors on (else
        ``scored`` as it is, with nothing read): the request's best
        ``STATEMENT_DEPTH`` admitted facts by plain pooled grade, chosen in
        ranking's own order and with a current body fingerprint, as
        ``admitted_evidence`` cuts, get their grade
        raised part-way to their best statement's (``raised_grade``). Any
        other keeps its plain grade, so a statement cannot bring it into the
        cut at ``GRADE_LIMIT``.

        ``STATEMENT_DEPTH`` is the budget of the whole request, since the
        statement vectors read are the cost. The partitions with at least one
        such fact share it equally: each raises its best
        ``STATEMENT_DEPTH // n``, all of it when it is the only one. What a
        partition with fewer facts leaves, and the remainder of the division,
        go to no other: simple and bounded beats optimal.

        ``connection`` is ``scored_evidence``'s, in the same transaction and
        so in its snapshot. A failure raises ``SemanticEvidenceError``; the caller's
        transaction may then be failed and must be ended."""
        if not self.statement_vectors:
            return scored
        try:
            return self._raised(
                cast(StoreConnection, connection), scored, admitted, recorded
            )
        except Exception:
            pass
        raise SemanticEvidenceError()

    def _raised(
        self,
        connection: StoreConnection,
        scored: object,
        admitted: frozenset[UUID],
        recorded: Mapping[UUID, datetime] | None,
    ) -> _Scored:
        if type(scored) is not _Scored or type(admitted) is not frozenset:
            raise PostgresIndexError("invalid_partitions")
        if scored.prepared.vector is None:
            return replace(scored, raised=True)
        readable = {str(identity) for identity in admitted}
        pooled = _eligible(
            (row[:4] for row in scored.pooled_rows if row[0] in readable),
            scored.prepared.tags,
        )
        bodies: dict[Any, Any] = {row[0]: row[4] for row in scored.pooled_rows}
        ranked: list[Iterator[tuple[float, str, str]]] = []
        for hits in pooled.values():
            hits.sort(key=lambda hit: _ranking_order(hit, recorded))
            # A stale hit, which the cut at GRADE_LIMIT drops, takes no place,
            # and a partition with no other hit no share. Only the first is
            # looked for here: bodies are hashed no further than the share.
            current = _bound(hits, bodies, self.representation_sha256)
            ranked.extend(chain((first,), current) for first in islice(current, 1))
        plain: dict[str, float] = {}
        for current in ranked:
            share = STATEMENT_DEPTH // len(ranked)
            plain.update(
                (fact_id, score) for score, fact_id, _ in islice(current, share)
            )
        best = self._best_statements(connection, scored.prepared, tuple(plain))
        if self.refusal is not None:
            # Refused while reading, as in ``scored_evidence``.
            raise PostgresIndexError(self.refusal)
        return replace(
            scored,
            pooled_rows=tuple(
                (*row[:3], raised_grade(plain[row[0]], best[row[0]]), *row[4:])
                if row[0] in best
                else row
                for row in cast(tuple[Sequence[Any], ...], scored.pooled_rows)
            ),
            raised=True,
        )

    def admitted_evidence(
        self,
        scored: object,
        admitted: frozenset[UUID],
        recorded: Mapping[UUID, datetime] | None = None,
    ) -> SemanticEvidence:
        """Step three: one envelope per requested partition, with its
        ``eligible_count`` and best 256 chunk grades, both over the facts in
        ``admitted`` alone, so that a fact the caller may not read takes no
        place. Bound pooled hits, also of admitted facts only,
        come first in candidate order, and their pooled grades are carried
        as ``pooled``. Anything but a frozenset of UUIDs
        fails closed. The grades ``statement_evidence`` raised are ordered,
        cut and carried raised.

        Pooled hits are bound per partition in ranking's own order: grade
        quantised to millionths, then newest by ``recorded`` (each admitted
        fact's recorded time), then identity, so that the cut at
        ``GRADE_LIMIT`` keeps what ranking would keep. Without ``recorded``
        (tools) recency is not known and the cut falls to identity: among
        equal quantised grades when they were raised, else among equal
        unquantised ones, as before there were raised grades."""
        try:
            return self._admitted_evidence(scored, admitted, recorded)
        except Exception:
            pass
        raise SemanticEvidenceError()

    def _admitted_evidence(
        self,
        scored: object,
        admitted: frozenset[UUID],
        recorded: Mapping[UUID, datetime] | None,
    ) -> SemanticEvidence:
        if (
            type(scored) is not _Scored
            or type(admitted) is not frozenset
            or any(type(identity) is not UUID for identity in admitted)
        ):
            raise PostgresIndexError("invalid_partitions")
        if recorded is not None and any(
            type(recorded.get(identity)) is not datetime
            or recorded[identity].tzinfo is None
            or recorded[identity].utcoffset() is None
            for identity in admitted
        ):
            raise PostgresIndexError("invalid_partitions")
        prepared = scored.prepared
        recipe = self.representation_sha256
        if prepared.vector is None:
            return SemanticEvidence(
                prepared.query_hash,
                recipe,
                PG_RECALL_SEARCH_POLICY,
                (),
                (),
                raised=scored.raised,
            )
        partition_keys, tags = prepared.partition_keys, prepared.tags
        readable = {str(identity) for identity in admitted}
        eligible = _eligible((row for row in scored.rows if row[0] in readable), tags)
        pooled = _eligible(
            (row[:4] for row in scored.pooled_rows if row[0] in readable), tags
        )
        bodies: dict[Any, Any] = {row[0]: row[4] for row in scored.pooled_rows}
        envelopes = []
        for key in partition_keys:
            grades = tuple(
                FactGrade(UUID(fact_id), key, fingerprint, score)
                for score, fact_id, fingerprint in eligible[key][:GRADE_LIMIT]
            )
            envelopes.append(PartitionGrades(key, True, len(eligible[key]), grades))
        candidates: dict[UUID, None] = {}
        pooled_grades: list[FactGrade] = []
        for key in partition_keys:
            if recorded is not None or scored.raised:
                pooled[key].sort(key=lambda hit: _ranking_order(hit, recorded))
            current = _bound(pooled[key], bodies, recipe)
            for score, fact_id, fingerprint in islice(current, GRADE_LIMIT):
                candidates.setdefault(UUID(fact_id))
                pooled_grades.append(FactGrade(UUID(fact_id), key, fingerprint, score))
        candidates.update(
            dict.fromkeys(grade.fact_id for p in envelopes for grade in p.grades)
        )
        return SemanticEvidence(
            prepared.query_hash,
            recipe,
            PG_RECALL_SEARCH_POLICY,
            tuple(candidates),
            tuple(envelopes),
            tuple(pooled_grades),
            raised=scored.raised,
        )

    def _graded(
        self,
        connection: StoreConnection,
        prepared: _Prepared,
        classifications: frozenset[Classification],
        trust: frozenset[TrustClass],
        at: datetime,
    ) -> tuple[list[Any], list[Any]]:
        """Read chunk grades and pooled hits on ``connection``, in its one
        snapshot. The first statement reads each indexed fact's best chunk
        score, which is NULL when there is no usable chunk. PostgreSQL orders
        NaN above finite distances, so min picks a usable distance when one
        exists. The outer CASE checks the state before running the correlated
        subquery. Its inner CASE checks the width before each distance call.
        The second statement reads pooled grades and their catalogue bodies
        for independent membership checks, as octets, so that a damaged body
        costs no other fact its grade. Both select on classification, trust
        and time in WHERE, which PostgreSQL applies before it computes a
        distance in the select list, so a fact the caller may not read costs
        no distance. Admission still filters both sets of rows, and _eligible
        drops unusable pooled grades. A SQL row limit here could hide a
        readable hit behind any number of excluded facts and would also lose
        the exact per-partition eligible counts."""
        realm, segments = prepared.realm, prepared.segments
        score = (self.identity, self.dimension, prepared.vector)
        bound = (
            *score,
            realm,
            *segments,
            self.identity,
            *_readable(classifications, trust, at),
        )
        rows = connection.execute(
            "SELECT s.fact_id, md5(f.scope_segments), s.fingerprint, "
            "CASE WHEN s.identity = ? THEN "
            "(2 - (SELECT NULLIF(min(CASE WHEN vector_dims(c.embedding)::bigint = ? "
            "THEN cosine_distance(c.embedding, ?::text::vector) END), 'NaN'::double precision) "
            "FROM fact_chunk c WHERE c.fact_id = s.fact_id)) / 2 END "
            "FROM fact_state s JOIN facts f ON f.fact_id = s.fact_id "
            "WHERE f.realm_id = ? AND f.scope_segments IN (?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?, ?, ?, ?, ?) AND s.identity = ? "
            "AND f.classification IN (?, ?, ?) AND f.trust IN (?, ?, ?) "
            "AND f.recorded_at <= ? AND (f.valid_from IS NULL OR f.valid_from <= ?) "
            "AND (f.valid_to IS NULL OR f.valid_to > ?) "
            "AND NOT EXISTS (SELECT 1 FROM fact_invalidations i "
            "WHERE i.fact_id = f.fact_id AND i.invalidated_at <= ?)",
            bound,
        ).fetchall()
        pooled_rows = connection.execute(
            "SELECT s.fact_id, md5(f.scope_segments), s.fingerprint, "
            "(2 - CASE WHEN s.identity = ? AND vector_dims(s.pooled)::bigint = ? "
            "THEN cosine_distance(s.pooled, ?::text::vector) END) / 2, cairn.octets(f.body) "
            "FROM fact_state s JOIN facts f ON f.fact_id = s.fact_id "
            "WHERE f.realm_id = ? AND f.scope_segments IN (?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) AND s.identity = ? "
            "AND f.classification IN (?, ?, ?) AND f.trust IN (?, ?, ?) "
            "AND f.recorded_at <= ? AND (f.valid_from IS NULL OR f.valid_from <= ?) "
            "AND (f.valid_to IS NULL OR f.valid_to > ?) "
            "AND NOT EXISTS (SELECT 1 FROM fact_invalidations i "
            "WHERE i.fact_id = f.fact_id AND i.invalidated_at <= ?)",
            bound,
        ).fetchall()
        return rows, pooled_rows

    def _best_statements(
        self, connection: StoreConnection, prepared: _Prepared, chosen: Sequence[str]
    ) -> dict[str, float]:
        """The best statement grade of each fact in ``chosen`` that has a
        usable one, read by fact id alone, in chunks of the shared loaders'
        size: the caller admitted them. The primary key leads to their rows
        of this one source, so no author question and no other fact's
        statement costs a distance. Rows of another space or question identity
        are left out and the width is checked before each distance.

        PostgreSQL returns one row per fact. A statement of another width has
        a NULL distance, which min ignores, and a zero vector's NaN sorts
        above every number, so min returns the least usable distance. With
        none the grade is NULL or NaN, skipped as ``_eligible`` skips one, as
        is one out of range. (A distance outside [0, 2] would hide its fact's
        others, but pgvector clamps the cosine to [-1, 1].)

        The rows' fingerprint is not compared here. It covers the recipe, the
        source and the texts. The recipe is part of the identity; the stored
        statements are one insert-only row per fact and recipe, and rows are
        replaced for a whole source in one transaction, so rows of this
        identity can only be that row's. The reuse check and the audit
        compare it, for damage."""
        best: dict[str, float] = {}
        for start in range(0, len(chosen), _STATEMENT_CHUNK):
            chunk = chosen[start : start + _STATEMENT_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            for fact_id, score in connection.execute(
                "SELECT q.fact_id, "
                "(2 - min(CASE WHEN vector_dims(q.embedding)::bigint = ? "
                "THEN cosine_distance(q.embedding, ?::text::vector) END)) / 2 "
                "FROM fact_question q WHERE q.source = ? AND q.space = ? "
                f"AND q.identity = ? AND q.fact_id IN ({placeholders}) "
                "GROUP BY q.fact_id",
                (
                    self.dimension,
                    prepared.vector,
                    QUESTION_SOURCE_STATEMENTS,
                    self.space,
                    self.question_identity,
                    *chunk,
                ),
            ).fetchall():
                if type(score) is float and 0.0 <= score <= 1.0:
                    best[cast(str, fact_id)] = score
        return best

    def _requested(
        self, partition_keys: tuple[str, ...]
    ) -> tuple[str, list[str], dict[str, str]]:
        """The realm, the scope list padded to the statement's seventeen
        places with repeats of its first, and each tag's partition key."""
        if len(partition_keys) > PARTITION_LIMIT or any(
            type(key) is not str or _utf8_length(key) is None for key in partition_keys
        ):
            raise PostgresIndexError("invalid_partitions")
        realm, segments = _split(partition_keys)
        tags = dict(zip(map(_tag, segments), partition_keys, strict=True))
        padded = segments + [segments[0]] * (PARTITION_LIMIT - len(segments))
        return realm, padded, tags

    def _take_query_place(self, deadline: float, queue: bool) -> bool:
        """One of the ``QUERY_WORKERS`` places, waited for until ``deadline``
        and given in order of arrival. False when the time is used up, and
        at once, for a query that would have to wait, when ``queue`` is
        false, when ``QUERY_WAITERS`` already do or when the last call to end
        showed a provider that hangs (``_embed_query``): every wait would
        then last its full time for nothing. With no one waiting a free
        place is always given, so calls go on and the next to end otherwise
        ends that state. A place can come as the time runs out: the caller
        looks at the deadline before it starts a call."""
        turn = object()
        with self._query_turn:
            if self._queries_closed:
                raise PostgresIndexError("index_closed")
            if not self._query_queue and self._query_slots.acquire(blocking=False):
                return True
            if (
                not queue
                or self._provider_hangs
                or len(self._query_queue) >= QUERY_WAITERS
            ):
                return False
            self._query_queue.append(turn)
            try:
                while self._query_turn.wait(max(0.0, deadline - time.monotonic())):
                    if self._queries_closed:
                        raise PostgresIndexError("index_closed")
                    if self._provider_hangs:
                        return False
                    if self._query_queue[0] is turn and self._query_slots.acquire(
                        blocking=False
                    ):
                        return True
                return False
            finally:
                self._query_queue.remove(turn)
                self._query_turn.notify_all()  # another may be first now

    def _query_vector(self, query: str, *, queue: bool = True) -> str:
        """The query embedding as a vector parameter, within ``query_wait``
        seconds at most (ruling 5), the wait for a place included. Without a
        place, or with its time used up, it starts nothing. An abandoned call
        keeps its place until it ends, by the client's own deadline, which can
        be later than the wait."""
        if self.refusal is not None:
            raise _PostgresQueryEmbeddingError(self.refusal)
        # The request's embedding wait (slice 7, S5 restated): monotonic time
        # from here to the end of the wait for the query vector, on the clock
        # ``duration_ms`` uses. It covers the wait for a place, the start of
        # the thread and the wait for the vector, however they end (vector,
        # failure, timeout, no place or a thread that would not start), so a
        # near-zero sample can also be a refusal at once. Reading the outcome
        # and turning the vector into text come after. Nothing is recorded
        # for a refusal of the index itself, for index_closed, also when
        # close() ends a wait for a place, or for a blank
        # query, an invalid argument or an empty partition list, which return
        # or raise before this method. The request reports the sum of its
        # samples (suggest embeds several queries in turn).
        began = time.monotonic()
        deadline = began + self._query_wait
        call = _QueryCall()
        if self._recipe is not None:
            call.deadline = deadline
        thread = threading.Thread(
            target=self._embed_query,
            args=(query.replace("\n", " "), call),
            name="cairn-query-embedding",
            daemon=False,  # not the caller's: exit waits for the call to end
        )
        code: str | None = None
        if not self._take_query_place(deadline, queue):
            code = "query_embedding_busy"
        else:
            with self._query_lock:
                closed = self._queries_closed
                call.began = time.monotonic()
                if not closed and call.began >= deadline:
                    code = "query_embedding_busy"
                elif not closed:
                    try:
                        thread.start()
                    except RuntimeError:  # never started, so never releases
                        code = "query_embedding_unavailable"
                    else:
                        self._query_threads = [
                            *(held for held in self._query_threads if held.is_alive()),
                            thread,
                        ]
            if closed or code is not None:
                self._release_query_place()
            if closed:
                raise PostgresIndexError("index_closed")
        if code is None and not call.done.wait(max(0.0, deadline - time.monotonic())):
            code = "query_embedding_unavailable"
        record_query_embedding_wait((time.monotonic() - began) * 1000)
        if code is None:
            code = call.code
        if code is None and self.refusal is not None:
            # Refused while the call was in flight (drift confirmed since):
            # its vector may be the changed model's, so it is not used.
            code = self.refusal
        if code is None and call.vector is not None:
            try:
                return vector_text(call.vector, dimension=self.dimension)
            except PostgresIndexError as error:
                if error.code == "vector_invalid":
                    code = "vector_invalid"
        if code is not None and code in _QUERY_EMBEDDING_CODES:
            raise _PostgresQueryEmbeddingError(code)
        raise PostgresIndexError(_QUERY_EMBEDDING_FAILED)

    def _release_query_place(self) -> None:
        with self._query_turn:
            self._query_slots.release()
            self._query_turn.notify_all()

    def _embed_query(self, text: str, call: "_QueryCall") -> None:
        """The thread's body: only a closed code leaves it, whatever the
        provider or the representation raised, and however late."""

        # Recognise results inside the coroutine. Runner setup and cleanup
        # faults always go through the outer handler.
        async def embed() -> None:
            try:
                if call.deadline is None:
                    call.vector = await self._query.embed_text(text)
                else:
                    call.vector = await self._query.embed_text(
                        text, deadline=call.deadline
                    )
            except EmbeddingError as error:
                if (
                    type(error.code) is not str
                    or error.code not in _PROVIDER_EMBEDDING_CODES
                ):
                    raise
                call.code = error.code
                call.refused = error.fault == "content"
            except InvalidEmbeddingVector:
                call.code = "vector_invalid"

        try:
            try:
                run_embedding(embed())
            finally:
                # Only its time tells a provider that hangs from a quick
                # refusal, which costs those who wait next to nothing; one that
                # refused this text has answered. In one step with the release, so that none of them takes
                # the place to ask that provider.
                hangs = (
                    call.vector is None
                    and not call.refused
                    and time.monotonic() - call.began > PROVIDER_HANG_SECONDS
                )
                with self._query_turn:
                    self._provider_hangs = hangs
                    self._release_query_place()
        except BaseException:
            call.code = _QUERY_EMBEDDING_FAILED
        finally:
            call.done.set()


@dataclass
class _QueryCall:
    deadline: float | None = None
    began: float = 0.0
    done: threading.Event = field(default_factory=threading.Event)
    vector: list[float] | None = None
    code: str | None = None
    refused: bool = False  # by the provider, for what the text is


def _utf8_length(text: str) -> int | None:
    """UTF-8 length, or None for text that cannot be encoded (a lone
    surrogate), whose encoder error would hold the whole text."""
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        pass
    return None


# --- The test embedder (design note 2b, decision 7) ----------------------------


class DeterministicEmbedderRefused(Exception):
    """Asked for under ``mode: production``: a start failure."""


@dataclass(frozen=True, slots=True)
class _Identity:
    embedding_model: str
    embedding_dim: int


def deterministic_vector(text: str) -> list[float]:
    """Case-folded character trigrams, each hashed with SHA-256 to one of
    ``EMBEDDING_DIMENSION`` buckets and a sign, L2-normalised. A spelling
    variant that shares no word still shares trigrams. A text with no
    trigram, or whose buckets cancel, gets a one-hot vector at its own hash
    modulo the test width."""
    folded = text.casefold()
    vector = [0.0] * EMBEDDING_DIMENSION
    for start in range(len(folded) - 2):
        digest = hashlib.sha256(folded[start : start + 3].encode("utf-8")).digest()
        bucket = int.from_bytes(digest[:8], "big") % EMBEDDING_DIMENSION
        vector[bucket] += 1.0 if digest[8] & 1 else -1.0
    norm = math.hypot(*vector)
    if norm == 0:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        vector[int.from_bytes(digest, "big") % EMBEDDING_DIMENSION] = 1.0
        return vector
    return [value / norm for value in vector]


class DeterministicEmbedder:
    """A ``BatchEmbedder`` presenting the production model and dimension, so
    that the recipes and fingerprints are the production ones; only the
    space, and so the index identity, differs. Opens no socket."""

    config: EmbedderIdentity = _Identity(EMBEDDING_MODEL, EMBEDDING_DIMENSION)

    async def create_batch(self, input_data_list: list[str], /) -> list[list[float]]:
        return [deterministic_vector(text) for text in input_data_list]


class DeterministicEmbedding:
    """The test embedder in ``Embedding``'s shape; pair it with
    ``TEST_EMBEDDING_SPACE``."""

    def __init__(self) -> None:
        self.query: BatchEmbedder = DeterministicEmbedder()
        self.projection: BatchEmbedder = DeterministicEmbedder()

    def close(self) -> None:
        """Nothing to close."""


def build_deterministic_embedding(mode: str) -> DeterministicEmbedding:
    if mode != "test":
        raise DeterministicEmbedderRefused(
            "the deterministic embedder is available only in test mode"
        )
    return DeterministicEmbedding()


# --- Offline use: staging and verification (plan decisions 9 and 11) ----------


class _NoProvider:
    """A ``BatchEmbedder`` that is never meant to be called and fails
    ``embedding_unavailable`` if it is. It presents the production model and
    dimension, as both real embedders do, so the identity it gives is the
    serving one for the same space."""

    def __init__(self, recipe: EmbeddingRecipe | None) -> None:
        self.config: EmbedderIdentity = (
            _Identity(EMBEDDING_MODEL, EMBEDDING_DIMENSION)
            if recipe is None
            else _Identity(recipe.model, recipe.dimension)
        )

    async def create_batch(self, input_data_list: list[str], /) -> list[list[float]]:
        raise EmbeddingError("embedding_unavailable")


class _Offline:
    def __init__(self, recipe: EmbeddingRecipe | None) -> None:
        self.recipe = recipe
        self.query: BatchEmbedder = _NoProvider(recipe)
        self.projection: BatchEmbedder = _NoProvider(recipe)

    def close(self) -> None:
        """Nothing to close."""


def offline_index(
    transactions: CatalogueTransactions,
    mode: str,
    *,
    recipe: EmbeddingRecipe | None = None,
    question_vectors: bool = False,
    statement_vectors: bool = False,
) -> PostgresIndex:
    """A ``PostgresIndex`` for the offline commands and ``cairn verify``,
    which reads no key and calls no provider. ``mode`` selects the space its
    audit judges rows by, as the server would, and ``question_vectors`` and
    ``statement_vectors`` whether it judges the rows of each; ``clear(None)`` deletes every row of
    the vector tables and every drift reference and record, whatever their
    space. A projection that needs an
    embedding fails ``embedding_unavailable``, and a search that needs one
    raises."""
    space = TEST_EMBEDDING_SPACE if mode == "test" else EMBEDDING_SPACE
    return PostgresIndex(
        transactions,
        _Offline(recipe),
        space=space if recipe is None else recipe.space,
        recipe=recipe,
        question_vectors=question_vectors,
        statement_vectors=statement_vectors,
    )


def _batch_limits(embedder: BatchEmbedder) -> tuple[int, int]:
    if isinstance(embedder, CompatibleBatchEmbedder):
        return embedder.batch_texts, embedder.batch_bytes
    return BATCH_TEXTS, BATCH_BYTES


_DETERMINISTIC = (DeterministicEmbedding, DeterministicEmbedder)
_PRODUCTION = (OpenAIEmbedding, OpenAIBatchEmbedder)
