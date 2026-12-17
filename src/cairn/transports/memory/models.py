"""Strict memory requests and fully described, attributed result packets."""

from typing import Any, Literal

from pydantic import ConfigDict, Field, field_validator

from cairn.authority.custody import SourceType
from cairn.authority.evidence_window import MAX_START_BYTE
from cairn.authority.memory_page_types import QUESTION_REMEDY
from cairn.authority.memory_types import (
    BODY_MAX_BYTES,
    MAX_HIT_BYTES,
    MAX_OMITTED_FOLDED,
    MIN_HIT_BYTES,
)
from cairn.authority.retrieval import MAX_BUDGET_BYTES
from cairn.catalogue.audit import Classification, TrustClass
from cairn.catalogue.transactions import FailureCode, RetryClass
from cairn.transports.v1.requests import FactBody, InvalidateRequest, ScopeBody
from cairn.transports.v1.responses import IngestResult, RetrievedFactBody
from cairn.transports.v1.wire import WireModel, vocabulary, vocabulary_items


def _no_default(schema: dict[str, Any]) -> None:
    """An optional field that may be absent but never null: its published
    schema has neither the null alternative nor a default, since absent is
    not a value. ``_not_null`` refuses an explicit null."""
    schema.pop("default", None)
    alternatives = schema.pop("anyOf", None)
    if alternatives is not None:
        (kept,) = [item for item in alternatives if item.get("type") != "null"]
        schema.update(kept)


class DiagnoseRequest(WireModel):
    scope: ScopeBody
    classification: Literal["public", "internal", "restricted"]


class CorrectRequest(InvalidateRequest):
    scope: ScopeBody | None = None
    superseded_by: str | None = Field(
        default=None,
        description=(
            "Verified replacement fact ID, already committed and read back. "
            "Required by the replacement workflow; absent/null means deliberate "
            "withdrawal without a link. Preserve unchanged parts of compound "
            "facts before withdrawing them."
        ),
    )


class PermissionsBody(WireModel):
    retrieve: bool
    ingest: bool
    promote: bool
    invalidate: bool


class DiagnoseBody(WireModel):
    # Response only, dumped whole: contract_identity and permission_basis,
    # filled from their defaults, are always sent, so they are published as
    # required.
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    instance_id: str
    product_version: str = Field(
        min_length=1, max_length=64, pattern=r"^[0-9][a-zA-Z0-9.+-]*$"
    )
    contract_identity: Literal["cairn.memory/v2"] = "cairn.memory/v2"
    contract_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    mcp_contract_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    principal_id: str
    principal_kind: Literal["human", "workload"]
    scope: ScopeBody
    classification: Literal["public", "internal", "restricted"]
    permissions: PermissionsBody
    evaluated_at: str
    permission_basis: Literal["current_grants_only"] = Field(
        default="current_grants_only",
        description="Exact-scope grant snapshot at evaluated_at, not readiness or a promise of operation success. Ingest/promote include target write classification; retrieve includes memory read clearance; invalidate is classification independent. Source, evidence, content screening and fresh authorisation checks still apply.",
    )


class RememberFactBody(FactBody):
    supersedes: list[str] | None = Field(
        default=None,
        description=(
            "Optional IDs (at most 100 per call) of live facts at this exact "
            "scope that this new fact replaces. They are invalidated in the same "
            "transaction with superseded_by set to the new fact, under correct's "
            "authority rules; if any cannot be, nothing is saved."
        ),
    )
    supersede_reason: str | None = Field(
        default=None,
        description=(
            "Correction reason recorded for supersedes; only with supersedes. "
            "Default: a fixed reason naming remember."
        ),
    )
    subject: str | None = Field(
        default=None,
        description=(
            "Optional search key, PostgreSQL only: what the fact is about, "
            "named in full (1 to 160 UTF-8 bytes). Never part of the body."
        ),
    )
    questions: list[str] | None = Field(
        default=None,
        description=(
            "Optional search keys, PostgreSQL only: up to 5 natural questions "
            "this fact answers, each 8 to 200 UTF-8 bytes, distinct ignoring case."
        ),
    )
    identifiers: list[str] | None = Field(
        default=None,
        description=(
            "Optional search keys, PostgreSQL only: up to 16 exact keys the "
            "fact names (PR or issue numbers, commit hashes, versions, paths, "
            "hosts, people), each 1 to 128 UTF-8 bytes, no control characters. "
            "subject, questions and identifiers together take at most 2048 "
            "bytes of canonical JSON per fact."
        ),
    )


class RememberRequest(WireModel):
    scope: ScopeBody
    classification: str = Field(json_schema_extra=vocabulary(Classification))
    facts: list[RememberFactBody] = Field(
        description=(
            "Independently changeable candidate statements. Separate capacity "
            "from schedule, location, proposals and unfinished work. Prefer "
            "one fact per call; batch result IDs do not correspond to input order."
        )
    )
    observed_at: str | None = None
    metadata: dict[str, object] | None = None
    evidence_payload: str | None = Field(
        default=None,
        description=(
            "Supply the relevant bounded conversation/source excerpt for a "
            "conversational save. It is stored as screened supporting evidence "
            "in Attic when enabled, not as validated truth. Do not fabricate an "
            "excerpt. If absent, fact custody can still succeed but this call "
            "supplies no Attic text; there is no automatic transcript capture."
        ),
    )


AS_GIVEN_DESCRIPTION = (
    "Default false: a query worded as a question (ending with ?, or opening "
    "with a word such as what, when, how, is, does or can) is refused with "
    "invalid_request and detail reason question_shaped_query. Reword it as "
    "the statement you expect to find, or set true to take the query exactly "
    "as given."
)


class RecallRequest(WireModel):
    scope: ScopeBody
    query: str
    relevant_only: bool = Field(
        default=True,
        description=(
            "Default true: a memory is eligible if it shares an identifier or a "
            "word with the query, or qualifies as a semantic member (on "
            "PostgreSQL, one of the body-vector list's 256 places). A common "
            'word such as "the" counts only when a grading semantic source '
            "answered; otherwise a shared content token is needed. The filter "
            "is broad: the ranking and the byte budget decide what comes back. "
            "Set false only when the task needs memories that do not match the "
            "query; they are then eligible too."
        ),
    )
    budget: int = Field(
        default=16384,
        ge=1,
        le=MAX_BUDGET_BYTES,
        description=(
            f"UTF-8 byte budget (1–{MAX_BUDGET_BYTES}) for the sum of canonical JSON disclosed "
            "records, including attribution, reasons and relationships. Envelope "
            "punctuation is excluded. Facts are admitted before bounded relationship "
            "context; per-fact flags identify visible disagreement and omitted context."
        ),
    )
    trust_filters: list[str] = Field(
        default_factory=list, json_schema_extra=vocabulary_items(TrustClass)
    )
    # Optional, but never null: absent means no cap and no hint.
    max_hit_bytes: int | None = Field(
        default=None,
        ge=MIN_HIT_BYTES,
        le=MAX_HIT_BYTES,
        description=(
            f"Optional cap ({MIN_HIT_BYTES}–{MAX_HIT_BYTES}) in UTF-8 bytes of "
            "one hit's body; null is refused. A hit whose body is longer comes "
            "back in the excerpt form: excerpt, the body's best-matching window "
            "(see RecallExcerptHitBody), and body_bytes, with no body. An "
            "excerpt changes a hit's size by the JSON-encoded body bytes it "
            "leaves out against the fields it adds (excerpt with its offsets, "
            "body_bytes), so a cap can increase or decrease how many hits fit. "
            "history charges "
            "the whole record, so to read the fact give it a budget comfortably "
            "above body_bytes and retry larger if the fact is missing. Absent: "
            "every hit carries its whole body."
        ),
        json_schema_extra=_no_default,
    )
    intent: Literal["current", "history", "lookup"] | None = Field(
        default=None,
        description=(
            "Optional hint of how to read the query; null is refused. "
            "current: facts as they stand. history: as current, and each of "
            "the first three hits of the ranking, taken before the byte "
            "budget, may be followed by up to 16 facts it directly superseded "
            "that pass trust_filters, each "
            "flagged superseded_by; one is shown only when its successor is "
            "returned and it fits the budget. lookup: for a query about an "
            "identifier (such as a dotted version, #n, PR n or issue n, an "
            "ISO date, or a compound such as a path), ranked as the contract "
            "describes. Absent: the server reads the "
            "query by fixed rules described in the contract; intent overrides "
            "them."
        ),
        json_schema_extra=_no_default,
    )
    as_given: bool = Field(default=False, description=AS_GIVEN_DESCRIPTION)

    @field_validator("query")
    @classmethod
    def encodable(cls, value: str) -> str:
        # A lone surrogate decodes from a JSON escape but has no UTF-8 bytes.
        value.encode("utf-8")
        return value

    @field_validator("max_hit_bytes", "intent", mode="before")
    @classmethod
    def _not_null(cls, value: object) -> object:
        # Runs only on a supplied value: an absent field keeps its default.
        if value is None:
            raise ValueError("null is not accepted; omit the field instead")
        return value


class HistoryRequest(WireModel):
    scope: ScopeBody
    fact_id: str
    budget: int = Field(
        default=16384,
        ge=1,
        le=MAX_BUDGET_BYTES,
        description=(
            f"UTF-8 byte budget (1–{MAX_BUDGET_BYTES}) for the sum of canonical JSON disclosed "
            "records, including attribution, reasons and relationships. Envelope "
            "punctuation is excluded. Facts are admitted before bounded relationship "
            "context; per-fact flags identify visible disagreement and omitted context."
        ),
    )


class DisagreeRequest(WireModel):
    scope: ScopeBody
    left_fact_id: str
    right_fact_id: str
    classification: str = Field(json_schema_extra=vocabulary(Classification))
    reason: str


class ResolveRequest(WireModel):
    scope: ScopeBody
    disagreement_id: str
    evidence_id: str
    selected_fact_id: str | None
    reason: str


class SupersessionBody(WireModel):
    fact_id: str
    supersedes: list[str]


def _array_only(schema: dict[str, Any]) -> None:
    """Publish an optional field held as ``X | None`` as ``X`` alone: the
    null branch is how the model says "omit", not a value it sends."""
    branches = schema.pop("anyOf")
    (array,) = [branch for branch in branches if branch.get("type") != "null"]
    schema.update(array)
    schema.pop("default", None)


def _uuid_only(schema: dict[str, Any]) -> None:
    """``_array_only`` for an optional fact ID, published with UUID format."""
    _array_only(schema)
    schema["format"] = "uuid"


def _distinct_uuids(schema: dict[str, Any]) -> None:
    schema["uniqueItems"] = True
    schema["items"]["format"] = "uuid"


class AdviceBody(WireModel):
    fact_id: str
    codes: list[Literal["descriptors_absent"]]


class RememberResult(IngestResult):
    supersessions: list[SupersessionBody] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Present only when facts carried supersedes: each new fact_id with "
            "the fact IDs it superseded."
        ),
    )
    # None is "absent", never sent: the published schema is an optional,
    # non-nullable array, so omission and [] stay distinct wire forms.
    advice: list[AdviceBody] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=_array_only,
        description=(
            "On a PostgreSQL store, every newly committed remember: each new "
            "fact_id saved without questions, with the closed code "
            "descriptors_absent; [] when every new fact has questions. "
            "Absent on SQLite and in a replay of a result stored before the "
            "field: a replay returns the result as stored."
        ),
    )


class MemoryFactBody(RetrievedFactBody):
    # Always sent, null when not set (memory_value), so required and
    # nullable here; the frozen /v1 RetrievedFactBody keeps its defaults.
    assertion_id: str | None
    derived_from: str | None
    promoted_by: str | None
    evidence_id: str | None
    valid_from: str | None
    valid_to: str | None
    invalidated_at: str | None
    source_principal_id: str | None
    source_type: str | None = Field(
        json_schema_extra={"enum": [*[member.value for member in SourceType], None]}
    )
    relevance_score: float
    has_disagreement: bool
    disagreement_context_incomplete: bool
    supersedes: list[str] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Present only when this fact replaced others: up to 16 IDs of facts "
            "you may see that were corrected with this fact as superseded_by. "
            "This fact's history may show more visible predecessors and their "
            "bodies. History can itself be incomplete."
        ),
    )


class RecallFactBody(MemoryFactBody):
    """A memory fact as recall returns it whole. Only recall can flag a
    predecessor, so history, recall-page and suggest keep MemoryFactBody."""

    relevance_score: float = Field(ge=0, le=1)
    # None is "absent", never sent: the published schema is an optional,
    # non-nullable string.
    superseded_by: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=_uuid_only,
        description=(
            "Present only on a predecessor shown in history intent: the ID of "
            "the earlier hit in this response that superseded it. Such a fact "
            "is no longer "
            "current, shows that hit's relevance_score, and is not counted in "
            "omitted."
        ),
    )


class CorrectionBody(WireModel):
    fact_id: str
    superseded_by: str | None
    principal_id: str
    reason: str
    invalidated_at: str


class DisagreementBody(WireModel):
    relationship_id: str
    scope: ScopeBody
    left_fact_id: str
    right_fact_id: str
    classification: str = Field(json_schema_extra=vocabulary(Classification))
    principal_id: str
    reason: str
    recorded_at: str


class ResolutionBody(WireModel):
    relationship_id: str
    scope: ScopeBody
    disagreement_id: str
    evidence_id: str
    selected_fact_id: str | None
    classification: str = Field(json_schema_extra=vocabulary(Classification))
    principal_id: str
    reason: str
    recorded_at: str


class RelationshipResult(WireModel):
    relationship_id: str


class ExcerptBody(WireModel):
    text: str = Field(
        min_length=1,
        max_length=MAX_HIT_BYTES,
        description=(
            "The excerpt as UTF-8 text: whole words of the body, except in "
            "the fallback where no word fits the cap (see RecallExcerptHitBody)."
        ),
    )
    start: int = Field(
        ge=0,
        le=BODY_MAX_BYTES - 1,
        description="UTF-8 byte offset in the body where text begins.",
    )
    end: int = Field(
        ge=1,
        le=BODY_MAX_BYTES,
        description=(
            "UTF-8 byte offset in the body where text ends; end - start is the "
            "length of text in UTF-8 bytes, at most the request's max_hit_bytes."
        ),
    )


class RecallExcerptHitBody(WireModel):
    """A recall hit cut to the request's max_hit_bytes: every field of a
    memory fact but ``body``, which is replaced by ``excerpt`` and
    ``body_bytes``. Only a request that sent max_hit_bytes receives one."""

    fact_id: str
    excerpt: ExcerptBody = Field(
        description=(
            "At most max_hit_bytes of the body, never splitting a UTF-8 "
            "sequence. Of the runs of whole words that fit, the one holding "
            "the most distinct content tokens of the query (common words "
            "dropped, endings folded), the earliest on a tie; with no match, "
            "the earliest run that fits, which need not open the body, since a "
            "word longer than the cap is in no run. A fact can be eligible "
            "without a content token of the query. "
            "Only when no word fits: the first word cut at a "
            "character boundary, or for a whitespace-only body its opening "
            "whitespace. Read the whole fact with history."
        )
    )
    body_bytes: int = Field(
        gt=MIN_HIT_BYTES,
        le=BODY_MAX_BYTES,
        description=(
            "The whole body's length in UTF-8 bytes, more than the request's "
            "max_hit_bytes."
        ),
    )
    scope: ScopeBody
    classification: str = Field(json_schema_extra=vocabulary(Classification))
    trust: str = Field(json_schema_extra=vocabulary(TrustClass))
    assertion_id: str | None
    derived_from: str | None
    promoted_by: str | None
    evidence_id: str | None
    valid_from: str | None
    valid_to: str | None
    recorded_at: str
    invalidated_at: str | None
    source_principal_id: str | None
    source_type: str | None = Field(
        json_schema_extra={"enum": [*[member.value for member in SourceType], None]}
    )
    relevance_score: float = Field(ge=0, le=1)
    has_disagreement: bool
    disagreement_context_incomplete: bool
    supersedes: list[str] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Present only when this fact replaced others: up to 16 IDs of facts "
            "you may see that were corrected with this fact as superseded_by. "
            "This fact's history may show more visible predecessors and their "
            "bodies. History can itself be incomplete."
        ),
    )
    # None is "absent", never sent: the published schema is an optional,
    # non-nullable string.
    superseded_by: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=_uuid_only,
        description=(
            "Present only on a predecessor shown in history intent: the ID of "
            "the earlier hit in this response that superseded it. Such a fact "
            "is no longer "
            "current, shows that hit's relevance_score, and is not counted in "
            "omitted."
        ),
    )


class OmittedBody(WireModel):
    """What this recall left out, counted over eligible facts: those in scope
    that the caller may read and that pass trust_filters and relevant_only.
    With relevant_only false, facts that do not match the query are eligible
    too, whatever their age. A predecessor shown in history intent is not an
    eligible fact and is never counted here."""

    not_returned: int = Field(
        ge=0, description="Eligible facts that this response does not return."
    )
    budget_skipped: int = Field(
        ge=0,
        description=(
            "Of those, how many did not fit the byte budget. Any above zero "
            "means budget_exhausted is true."
        ),
    )
    skipped_higher_ranked: bool = Field(
        description=(
            "True when a fact ranked above a returned hit was skipped to fit "
            "the budget, so hit positions are not ranks."
        )
    )
    folded: list[str] = Field(
        max_length=MAX_OMITTED_FOLDED,
        json_schema_extra=_distinct_uuids,
        description=(
            f"IDs of up to {MAX_OMITTED_FOLDED} eligible facts folded as near "
            "duplicates into a higher-ranked hit that this response returns, "
            "in ranking order: among "
            "the first 64 ranked facts, the same asserting principal, whose "
            "assertion is itself visible to you, and at least nine tenths of "
            "the two facts' combined distinct content tokens shared, and the "
            "same negation and modal words in both bodies (not, no, nor, "
            "never, none, nothing, nobody, nowhere, neither, without, "
            "except, yes, can, could, will, would, shall, should, may, "
            "might, must; n't reads as not, cannot as can not); two facts "
            "without content tokens fold only when their bodies are "
            "identical. Each, and every folded fact not named, is "
            "counted in not_returned. Absent from a server older than the "
            "field."
        ),
    )
    subject_capped: int = Field(
        ge=0,
        description=(
            "Eligible facts placed after the tenth hit because three hits "
            "above them share their subject. They are still returned when "
            "the budget allows, so they are not counted in not_returned. "
            "Always 0 from this server. "
            "Absent from a server older than the field."
        ),
    )

    @field_validator("folded")
    @classmethod
    def _distinct(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("folded IDs are distinct")
        return value


class RecallBody(WireModel):
    # Two closed forms: a whole fact, or with max_hit_bytes its excerpt.
    hits: list[RecallFactBody | RecallExcerptHitBody]
    disagreements: list[DisagreementBody]
    resolutions: list[ResolutionBody]
    budget_consumed: int
    budget_exhausted: bool
    policy: str
    semantic_degraded: bool
    omitted: OmittedBody = Field(
        description=(
            "Always present. An eligible fact not returned is not absent from "
            "memory: raise the budget, or read further eligible facts in whole "
            "records with recall-page "
            "under the same query, trust_filters and relevant_only (whose "
            "recall-page default is true)."
        )
    )
    intent: Literal["current", "history", "lookup"] = Field(
        description=(
            "How the server read the query: the intent the request gave, or "
            "the one inferred by the fixed rules. history means predecessors "
            "of the first hits may be among the hits, each flagged "
            "superseded_by; if that was not wanted, repeat the request with "
            "intent current. Absent from a server older than the field."
        )
    )


class DescriptorsBody(WireModel):
    fact_id: str
    principal_id: str
    subject: str | None
    questions: list[str]
    identifiers: list[str]
    recorded_at: str


class HistoryBody(WireModel):
    facts: list[MemoryFactBody]
    corrections: list[CorrectionBody]
    disagreements: list[DisagreementBody]
    resolutions: list[ResolutionBody]
    budget_consumed: int
    budget_exhausted: bool
    descriptors: list[DescriptorsBody] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Present only when a disclosed fact has descriptors: search keys "
            "its writer (principal_id) saved with it. Not claims; they never "
            "alter the body and never appear in recall hits."
        ),
    )


class RecallPageRequest(WireModel):
    scope: ScopeBody
    query: str | None = Field(
        default=None,
        description="Required on an initial request; absent on a continuation.",
    )
    order: Literal["relevance", "newest", "oldest"] = "relevance"
    time_basis: Literal["source", "recorded"] | None = Field(
        default=None,
        description=(
            "For newest and oldest only; default source there. Omit it for "
            "relevance: supplying it, even null, is refused. Source time is a "
            "caller-supplied observation claim, not custody time."
        ),
    )
    relevant_only: bool = Field(
        default=True,
        description="Default true. Recency alone never selects a memory.",
    )
    budget: int = Field(default=16384, ge=1, le=MAX_BUDGET_BYTES)
    limit: int = Field(default=20, ge=1, le=100)
    trust_filters: list[str] = Field(
        default_factory=list, json_schema_extra=vocabulary_items(TrustClass)
    )
    as_given: bool = Field(
        default=False,
        description=AS_GIVEN_DESCRIPTION + " Initial request only.",
    )
    cursor: str | None = Field(
        default=None,
        min_length=43,
        max_length=43,
        pattern=r"^[A-Za-z0-9_-]{43}$",
        description=(
            "Opaque continuation handle. When present only scope, cursor, "
            "budget and limit are accepted."
        ),
    )

    @field_validator("query")
    @classmethod
    def encodable(cls, value: str | None) -> str | None:
        # A lone surrogate decodes from a JSON escape but has no UTF-8 bytes.
        if value is not None:
            value.encode("utf-8")
        return value


class PagedMemoryFactBody(MemoryFactBody):
    observed_at: str | None
    source_time_status: Literal["available", "unavailable"]
    ordering_time_basis: Literal["source", "recorded"] | None
    source_evidence_id: str | None


class OrderingBody(WireModel):
    order: Literal["relevance", "newest", "oldest"]
    time_basis: Literal["source", "recorded"] | None
    policy: Literal["memory-order/v1"]


class RecallPageBody(WireModel):
    hits: list[PagedMemoryFactBody]
    disagreements: list[DisagreementBody]
    resolutions: list[ResolutionBody]
    budget_consumed: int
    budget_exhausted: bool
    policy: str
    semantic_degraded: bool
    ordering: OrderingBody
    snapshot_created_at: str
    snapshot_expires_at: str | None
    next_cursor: str | None
    facts_remaining: bool
    context_incomplete: bool
    selection_complete: bool


class EvidenceWindowRequest(WireModel):
    scope: ScopeBody
    evidence_id: str = Field(
        description="Cairn-held evidence ID, such as a recall-page hit's source_evidence_id."
    )
    budget: int = Field(
        default=16384,
        ge=1,
        le=MAX_BUDGET_BYTES,
        description=(
            "Canonical window record bytes, metadata included (1..1048576). "
            "Default 16384."
        ),
    )
    query: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "1..8192 UTF-8 bytes; literal-terms/v1 anchor, at most 32 distinct "
            "casefolded terms. Exclusive with start."
        ),
    )
    start: int | None = Field(
        default=None,
        ge=0,
        le=MAX_START_BYTE,
        description=(
            "UTF-8 byte offset on a scalar boundary; default 0 without query. "
            "Exclusive with query. Continue with next_start_byte."
        ),
    )

    @field_validator("query")
    @classmethod
    def encodable(cls, value: str | None) -> str | None:
        # A lone surrogate decodes from a JSON escape but has no UTF-8 bytes.
        if value is not None:
            value.encode("utf-8")
        return value


class EvidenceWindowBody(WireModel):
    evidence_id: str
    mode: Literal["query", "offset"]
    text: str | None
    start_byte: int | None
    end_byte: int | None
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    byte_length: int
    match_found: bool | None
    match_start_byte: int | None
    match_end_byte: int | None
    prefix_omitted: bool | None
    suffix_omitted: bool | None
    next_start_byte: int | None
    budget_consumed: int


# Operation-local failure packets: PageFailureEnvelope for recall-page and
# evidence-window, QuestionFailureEnvelope for recall and recall-page. Legacy
# FailureBody/StableFailure.detail stay closed; these operations describe
# their own detail. Kept here, free of server imports, so clients can
# validate it.


class PageBudgetDetailBody(WireModel):
    reason: Literal["page_budget_too_small"]
    minimum_budget: int = Field(ge=1, le=MAX_BUDGET_BYTES)


class ContinuationDetailBody(WireModel):
    reason: Literal["continuation_unavailable"]


class QuestionShapedDetailBody(WireModel):
    """recall, or a first recall-page, refused because the query is worded
    as a question; ``remedy`` is fixed text and never echoes the query."""

    reason: Literal["question_shaped_query"]
    remedy: str = Field(json_schema_extra={"const": QUESTION_REMEDY})

    @field_validator("remedy")
    @classmethod
    def _fixed(cls, value: str) -> str:
        if value != QUESTION_REMEDY:
            raise ValueError("remedy is fixed text")
        return value


class PageFailureBody(WireModel):
    code: str = Field(json_schema_extra=vocabulary(FailureCode))
    message: str
    retry: str = Field(json_schema_extra=vocabulary(RetryClass))
    correlation_id: str
    detail: PageBudgetDetailBody | ContinuationDetailBody


class PageFailureEnvelope(WireModel):
    failure: PageFailureBody


class QuestionFailureBody(WireModel):
    # The only code and retry the question refusal is ever rendered with.
    code: Literal["invalid_request"]
    message: str
    retry: Literal["never"]
    correlation_id: str
    detail: QuestionShapedDetailBody


class QuestionFailureEnvelope(WireModel):
    """recall's and recall-page's question_shaped_query refusal, kept apart
    from PageFailureEnvelope so that each operation's published 400 lists
    only the details it can return."""

    failure: QuestionFailureBody


# Two data refusals named to the caller (Operator's ruling, 9 December 2026). Each
# is decided only after the caller's standing over the fact, or its write
# grant over the source, is proven, so the reason tells it nothing it could
# not read. One envelope per reason, so that each operation's published 400
# lists only what it can return.


class AlreadyInvalidatedDetailBody(WireModel):
    """correct, or remember with supersedes, named a fact that is already
    withdrawn: nothing was written. Read its history for the correction."""

    reason: Literal["fact_already_invalidated"]


class InvalidTargetDetailBody(WireModel):
    """propose named a target_scope that is neither the source scope nor an
    ancestor of it in the same realm."""

    reason: Literal["invalid_target"]


class UnreadableWriteDetailBody(WireModel):
    """remember refused the write and stored nothing. ``invalid_body``: a
    fact body is blank, or holds a terminal control character or a text
    direction override. ``invalid_validity``: ``observed_at`` is more than a
    day in the future."""

    reason: Literal["invalid_body", "invalid_validity"]


class AlreadyInvalidatedFailureBody(WireModel):
    code: Literal["invalid_request"]
    message: str
    retry: Literal["never"]
    correlation_id: str
    detail: AlreadyInvalidatedDetailBody


class InvalidTargetFailureBody(WireModel):
    code: Literal["invalid_request"]
    message: str
    retry: Literal["never"]
    correlation_id: str
    detail: InvalidTargetDetailBody


class UnreadableWriteFailureBody(WireModel):
    code: Literal["invalid_request"]
    message: str
    retry: Literal["never"]
    correlation_id: str
    detail: UnreadableWriteDetailBody


class AlreadyInvalidatedFailureEnvelope(WireModel):
    failure: AlreadyInvalidatedFailureBody


class InvalidTargetFailureEnvelope(WireModel):
    failure: InvalidTargetFailureBody


class UnreadableWriteFailureEnvelope(WireModel):
    failure: UnreadableWriteFailureBody
