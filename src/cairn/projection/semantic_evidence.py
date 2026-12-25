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
