"""Pure optional memory-recall advice, never admission or authenticated knowledge.

DTOs describe the wire between an explicitly selected source and authority.
Authority must validate even instances of these frozen types before using advice.
No provider, index driver or authority implementation is imported here.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable
from uuid import UUID

from cairn.catalogue.audit import Classification, TrustClass
from cairn.projection.models import (
    EMBEDDING_DIMENSION,
    EMBEDDING_MODEL,
    EmbeddingRecipe,
)

SEARCH_POLICY = "cairn.fact-local-search/v5"
PG_RECALL_SEARCH_POLICY = "cairn.pg-recall-search/v1"
INVALID_EVIDENCE_CODE = "semantic_evidence_invalid"
GRADE_LIMIT = 256
PARTITION_LIMIT = 17
# With statement vectors on, a pooled grade rises this far towards the best
# grade of the fact's statements (``raised_grade``). Half-way: measured in
# December 2026 on real recall queries against a store copy, graded blind, the
# rule fixed first. On 132 fresh queries the right fact came first for 86
# against 83 and nDCG@10 rose by 0.025 (95 % interval 0.014 to 0.037). The
# full maximum, and statements read as words, did worse.
STATEMENT_RAISE_NUMERATOR, STATEMENT_RAISE_DENOMINATOR = 1, 2
# Only a request's best 512 facts by plain pooled grade are raised, shared
# equally among its partitions that have any. The cost is that of the statement
# vectors read, so the number must not grow with the partitions. In one
# partition, on 132 queries, the right fact came first for 89, as when every
# fact was raised (88 at 256), and a recall compares about 1,600 statement
# vectors instead of 8,600.
STATEMENT_DEPTH = 2 * GRADE_LIMIT


class SemanticEvidenceError(Exception):
    """Closed input-free failure, including translated source failures."""

    def __init__(self) -> None:
        super().__init__(INVALID_EVIDENCE_CODE)


@dataclass(frozen=True, slots=True)
class FactGrade:
    fact_id: UUID
    partition_key: str
    fingerprint: str
    score: float


@dataclass(frozen=True, slots=True)
class PartitionGrades:
    partition_key: str
    coverage_valid: bool
    eligible_count: int
    grades: tuple[FactGrade, ...]


@dataclass(frozen=True, slots=True)
class SemanticEvidence:
    query_sha256: str
    representation_sha256: str
    search_policy: str
    candidate_ids: tuple[UUID, ...]
    partitions: tuple[PartitionGrades, ...]
    # PostgreSQL recall only: the pooled whole-body grade of each bound
    # pooled hit among ``candidate_ids``, which orders the vector side.
    pooled: tuple[FactGrade, ...] = ()
    # Whether the best pooled grades were raised towards their facts' best
    # statements, so that the policy string can name the rule.
    raised: bool = False


def raised_grade(pooled: float, statement: float | None) -> float:
    """A fact's pooled grade raised part-way
    (``STATEMENT_RAISE_NUMERATOR`` over ``STATEMENT_RAISE_DENOMINATOR``) to
    its best statement grade, both on the scale ``(1 + cosine) / 2``; the
    pooled grade itself when no statement grade is higher or there is none.
    The one place the rule is computed: the index applies it, to the
    best facts of each partition by plain pooled grade, ``STATEMENT_DEPTH`` in
    a request (``PostgresIndex.statement_evidence`` shares them out), before
    its cut at ``GRADE_LIMIT``, and everything after quantises the result. A
    fact outside those is never raised, whatever its statements say, so no
    statement can bring it into the cut.

    A statement is written by a model and never shown, so one unrelated to
    its fact could lift that fact for queries it does not answer. Beside that
    depth, two things bound it. The grade rises by at most half the distance
    to 1, so a statement passes a plain grade ``g`` only at
    ``2 * g - pooled`` or more. And only the vector side of recall's ranking
    (``recall_pipeline``) moves: at most ``W_VECTORS`` parts of
    ``W_WORDS + W_VECTORS`` of the fused score, 400,000 of its 1,000,000
    units, whenever some fact scores on words. The fact best on words has at
    least 600,000, so no statement lifts a fact that scores nothing on words
    above it. When no fact scores on words the vectors alone decide, and
    only the depth and the first bound hold. Those bound what the raised
    fact gains, not what others lose: the vector side is scaled between
    the lowest and the best grade of the list, so raising one fact's
    grade can lower other facts' vector scores, and a fact raised into the
    cut pushes the last one out."""
    if statement is None or statement <= pooled:
        return pooled
    return (
        pooled
        + (statement - pooled) * STATEMENT_RAISE_NUMERATOR / STATEMENT_RAISE_DENOMINATOR
    )


class SemanticEvidenceSource(Protocol):
    def search_with_evidence(
        self, query: str, limit: int, partition_keys: tuple[str, ...]
    ) -> SemanticEvidence: ...


@runtime_checkable
class StagedEvidenceSource(Protocol):
    """A source whose grades are cut over admitted facts in the disclosure
    read's own snapshot: the query is embedded with no read
    open, scored on the disclosure read's connection, and cut to
    ``GRADE_LIMIT`` over the facts that read admitted. Each step raises
    ``SemanticEvidenceError`` on any failure. Without ``queue`` the query is
    embedded only if that can start at once."""

    def prepare_evidence(
        self,
        query: str,
        limit: int,
        partition_keys: tuple[str, ...],
        *,
        queue: bool = True,
    ) -> object: ...

    def scored_evidence(
        self,
        connection: object,
        prepared: object,
        *,
        classifications: frozenset[Classification],
        trust: frozenset[TrustClass],
        at: datetime,
    ) -> object: ...

    def admitted_evidence(
        self,
        scored: object,
        admitted: frozenset[UUID],
        recorded: Mapping[UUID, datetime] | None = None,
    ) -> SemanticEvidence: ...


@runtime_checkable
class StatementEvidenceSource(Protocol):
    """A staged source with a step between scoring and the cut, which reads
    more for the best admitted facts. ``connection`` is the one
    ``scored_evidence`` had, still in its transaction, so in its snapshot. It
    returns what ``admitted_evidence`` then takes. On any failure it raises
    ``SemanticEvidenceError``, and the transaction may be failed: the caller
    must ask nothing more on it."""

    def statement_evidence(
        self,
        connection: object,
        scored: object,
        admitted: frozenset[UUID],
        recorded: Mapping[UUID, datetime] | None = None,
    ) -> object: ...


def local_representation_recipe() -> dict[str, str | int]:
    """Fresh recipe value; changing it changes the representation identity."""
    return {
        "version": "cairn.fact-local-vector/v5",
        "model": EMBEDDING_MODEL,
        "dimension": EMBEDDING_DIMENSION,
        "dimension_truncation": "leading dimensions",
        "encoding": "UTF-8 strict; no normalisation; retain all whitespace",
        "unit_min_bytes": 32,
        "unit_max_bytes": 512,
        "line_boundaries": "CRLF as one delimiter; lone CR; lone LF; boundary after delimiter",
        "sentence_boundaries": ".!?,;: and U+3002 U+FF01 U+FF1F; boundary after punctuation only before whitespace or body end",
        "whitespace": "U+0009..000D U+001C..001F U+0020 U+0085 U+00A0 U+1680 U+2000..200A U+2028 U+2029 U+202F U+205F U+3000",
        "split": "earliest boundary >= start+32 and <= start+512; else greatest scalar boundary <= start+512; body end is boundary; final tail <32 allowed; no overlap",
        "dedup": "per fact exact full UTF-8 text; first occurrence slot order; retain all occurrence spans",
        "max_body_bytes": 65536,
        "max_unit_refs": 2048,
        "max_vectors": 2048,
        "max_embedded_bytes": 65536,
        "base_chunk_bytes": 2048,
        "max_base_chunks": 33,
        "max_total_embedded_bytes": 131072,
        "batch_texts": 32,
        "batch_bytes": 16384,
        "vector": "L2 unit; float32 quantisation",
        "pool": "local distinct units only; legacy bases only, unchanged cairn.fact-vector/v1",
    }


def _hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def _utf8(value: str, limit: int) -> bytes:
    if type(value) is not str or len(value) > limit:
        raise SemanticEvidenceError()
    try:
        raw = value.encode("utf-8", "strict")
    except UnicodeError:
        raise SemanticEvidenceError() from None
    if len(raw) > limit:
        raise SemanticEvidenceError()
    return raw


def local_representation_sha256(recipe: EmbeddingRecipe | None = None) -> str:
    local = local_representation_recipe()
    if recipe is not None and recipe.route == "compatible":
        # Legacy fields describe historical batching and width. The
        # configured recipe owns those parts of the representation.
        for field in (
            "model",
            "dimension",
            "dimension_truncation",
            "base_chunk_bytes",
            "max_base_chunks",
            "batch_texts",
            "batch_bytes",
            "pool",
        ):
            del local[field]
        local.update(
            version="cairn.fact-local-vector/v6",
            embedding_recipe_sha256=recipe.sha256,
        )
    return _hash(local)


QUESTION_SOURCE_AUTHOR = "author"
# A derived recipe's rows carry its name: the statements of a long fact,
# embedded by the same recipe as questions.
QUESTION_SOURCE_STATEMENTS = "statements/v1"


def question_representation_sha256(
    recipe: EmbeddingRecipe | None, pooled_sha256: str
) -> str:
    """The question vectors' recipe: a fact's descriptor questions, each
    embedded as a document on its own. ``pooled_sha256`` is the pooled
    representation's metadata hash, which names the embedding when no
    compatible recipe is configured. Changing it changes the question
    identity alone, never the body's."""
    embedding = (
        recipe.sha256
        if recipe is not None and recipe.route == "compatible"
        else pooled_sha256
    )
    return _hash(
        {
            "version": "cairn.fact-question-vector/v1",
            "embedding": embedding,
            "role": "document",
            "text": "each question as stored, LF replaced by a space, "
            "one input per question, no chunking",
        }
    )


def question_identity(space: str, representation_sha256: str) -> str:
    """The identity a fact's question rows carry: the space and the
    question recipe, apart from the body vectors' identity."""
    return _hash({"space": space, "question": representation_sha256})


def question_fingerprint(
    representation_sha256: str, source: str, questions: tuple[str, ...]
) -> str:
    """The questions one source gave a fact, under one question recipe."""
    listed = json.dumps(
        list(questions), separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return _hash(
        {
            "representation": representation_sha256,
            "source": source,
            "questions_sha256": hashlib.sha256(listed).hexdigest(),
        }
    )


def local_body_fingerprint(body: str, recipe: EmbeddingRecipe | None = None) -> str:
    return body_fingerprint(body, local_representation_sha256(recipe))


def body_fingerprint(body: str, representation_sha256: str) -> str:
    """Fingerprint a body with the caller's precomputed representation."""
    return _hash(
        {
            "representation": representation_sha256,
            "body_sha256": hashlib.sha256(_utf8(body, 65536)).hexdigest(),
        }
    )


def query_sha256(query: str) -> str:
    raw = _utf8(query, 8192)
    return hashlib.sha256(raw.replace(b"\n", b" ")).hexdigest()
