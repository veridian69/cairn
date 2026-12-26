"""Strict memory requests and fully described, attributed result packets."""

from typing import Any, Literal, Self

from pydantic import ConfigDict, Field, field_validator, model_validator

from cairn.authority.custody import SourceType
from cairn.authority.evidence_window import MAX_START_BYTE
from cairn.authority.memory_page_types import QUESTION_REMEDY
from cairn.authority.memory_types import (
    BODY_MAX_BYTES,
    MAX_EXCERPT_SEARCH_BYTES,
    MAX_HIT_BYTES,
    MAX_OMITTED_FOLDED,
    MAX_SOURCE_PRINCIPALS,
    MIN_HIT_BYTES,
)
from cairn.authority.retrieval import MAX_BUDGET_BYTES
from cairn.catalogue.audit import Classification, TrustClass
from cairn.catalogue.transactions import FailureCode, RetryClass
from cairn.transports.v1.requests import FactBody, InvalidateRequest, ScopeBody
from cairn.transports.v1.responses import IngestResult, RetrievedFactBody
from cairn.transports.v1.wire import (
    AuditReceiptBody,
    MutationReceiptBody,
    WireModel,
    WireOutcome,
    vocabulary,
    vocabulary_items,
)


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
    include_embedding_drift: bool = Field(
        default=False,
        description="True adds embedding_drift to the answer: whether semantic search is held for embedding drift.",
    )


class CorrectRequest(InvalidateRequest):
    scope: ScopeBody | None = None
    superseded_by: str | None = Field(
        default=None,
        description="Live replacement ID verified in history. Omit or use null to withdraw.",
    )


class PermissionsBody(WireModel):
    retrieve: bool
    ingest: bool
    promote: bool
    invalidate: bool


class EmbeddingDriftBody(WireModel):
    """The instance's embedding drift check, whatever the scope asked about."""

    status: Literal["held", "not_held", "undetermined", "no_check"] = Field(
        description="held: semantic search is refused for drift, so recall answers by words with semantic_degraded true and new facts wait to be indexed, until rebuild-index or, for a pending drift found by the running start, until its retry finds none. not_held: it is not refused. undetermined: it is refused for another reason, such as a provider or store that did not answer at start, so drift is not known. no_check: this instance has no drift check. The other four fields are null unless held."
    )
    drift_state: Literal["pending", "confirmed"] | None = Field(
        description="confirmed: two answered rounds in a row below the threshold. pending: one, whose confirmation did not finish; held as drift all the same."
    )
    detected_at: str | None = Field(
        description="When the drift was confirmed or, if pending, first seen."
    )
    similarity: float | None = Field(
        ge=-1,
        le=1,
        description="The lowest cosine between a canary's stored reference and its fresh vector.",
    )
    canary: int | None = Field(
        ge=0,
        description="That canary's position: the query side's first, then the document side's. Never its text.",
    )

    @model_validator(mode="after")
    def _described_only_when_held(self) -> "EmbeddingDriftBody":
        row = (self.drift_state, self.detected_at, self.similarity, self.canary)
        if any((value is not None) != (self.status == "held") for value in row):
            raise ValueError("embedding_drift_inconsistent")
        return self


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
    # Clients up to v3.1.x, Garden's login and the installer refuse any other
    # key, so it is sent only to a caller that asked.
    embedding_drift: EmbeddingDriftBody | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=_no_default,
        description="Present exactly when the request set include_embedding_drift.",
    )


class RememberFactBody(FactBody):
    body: str = Field(
        description="One fact in one or two sentences, understandable alone."
    )
    valid_to: str | None = Field(
        default=None,
        description=(
            "Time with offset, such as 2027-01-31T00:00:00Z. From then on recall "
            "omits the fact; history keeps it. Omit unless stated."
        ),
    )
    supersedes: list[str] | None = Field(
        default=None,
        description="Up to 100 live fact IDs per call at this scope. Corrected atomically.",
    )
    supersede_reason: str | None = Field(
        default=None,
        description="Reason for supersedes only. Defaults to a fixed remember reason.",
    )
    subject: str | None = Field(
        default=None,
        description="Optional PostgreSQL search topic, 1 to 160 UTF-8 bytes.",
    )
    questions: list[str] | None = Field(
        default=None,
        description=(
            "PostgreSQL search keys: up to 5 questions this fact answers, each "
            "8 to 200 UTF-8 bytes, distinct ignoring case."
        ),
    )
    identifiers: list[str] | None = Field(
        default=None,
        description=(
            "Up to 16 exact PostgreSQL search keys, 1 to 128 UTF-8 bytes each, "
            "without control characters. Combined descriptors: 2048 canonical "
            "JSON bytes per fact."
        ),
    )


class RememberRequest(WireModel):
    scope: ScopeBody
    classification: str = Field(json_schema_extra=vocabulary(Classification))
    facts: list[RememberFactBody] = Field(
        description="One self-contained candidate claim per item."
    )
    observed_at: str | None = None
    metadata: dict[str, object] | None = None
    evidence_payload: str | None = Field(
        default=None,
        description=(
            "Real source excerpt, screened and saved in Attic. When exact "
            "evidence (Attic) is disabled, omit to avoid an evidence_disabled refusal."
        ),
    )
    advise: bool = Field(
        default=False,
        description="Set true to receive advice on facts saved without questions.",
    )
    full_receipts: bool = Field(
        default=False,
        description="Set true for the full mutation and audit receipts.",
    )


AS_GIVEN_DESCRIPTION = (
    "Set true to send a question verbatim. Otherwise rephrase on question_shaped_query."
)


def _distinct_uuids(schema: dict[str, Any]) -> None:
    schema["uniqueItems"] = True
    schema["items"]["format"] = "uuid"


def _source_principals_field() -> Any:
    return Field(
        default_factory=list,
        max_length=MAX_SOURCE_PRINCIPALS,
        json_schema_extra=_distinct_uuids,
        description=(
            "Only facts by these authors: IDs as shown in source_principal_id, "
            "never names. Empty allows every author."
        ),
    )


class RecallRequest(WireModel):
    scope: ScopeBody
    query: str = Field(
        description=(
            "A statement worded like the expected fact; a question only with "
            "as_given=true."
        )
    )
    relevant_only: bool = Field(
        default=True,
        description="Include query matches only. Set false to admit non-matches.",
    )
    budget: int = Field(
        default=16384,
        ge=1,
        le=MAX_BUDGET_BYTES,
        description=f"UTF-8 bytes of disclosed hits and relationships (1–{MAX_BUDGET_BYTES}).",
    )
    trust_filters: list[str] = Field(
        default_factory=list, json_schema_extra=vocabulary_items(TrustClass)
    )
    source_principal_ids: list[str] = _source_principals_field()
    # Optional, but never null: absent means no cap and no hint.
    max_hit_bytes: int | None = Field(
        default=None,
        ge=MIN_HIT_BYTES,
        le=MAX_HIT_BYTES,
        description=(
            "UTF-8 body cap. Longer hits return excerpt and body_bytes. "
            "Use history for the full body. Omit for whole bodies."
        ),
        json_schema_extra=_no_default,
    )
    intent: Literal["current", "history", "lookup"] | None = Field(
        default=None,
        description=(
            "current for live facts, lookup for identifiers. In history, only the "
            "first three ranked hits can add up to 16 direct predecessors each "
            "if they pass filters, their successor is returned and they fit. "
            "For a specific lineage call history by fact ID. Omit to infer intent; "
            "an inferred history adds predecessors only after every live hit that "
            "fits has its budget."
        ),
        json_schema_extra=_no_default,
    )
    detail: Literal["brief"] | None = Field(
        default=None,
        description=(
            "brief returns only ID, body, trust and warning markers per hit. "
            "Omit for whole records."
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

    @field_validator("max_hit_bytes", "intent", "detail", mode="before")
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
        description=f"UTF-8 bytes of whole facts and history records (1–{MAX_BUDGET_BYTES}).",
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


class AdviceBody(WireModel):
    fact_id: str
    codes: list[Literal["descriptors_absent"]]


def _fact_indexes_field() -> Any:
    return Field(
        description=(
            "One per fact_ids entry: the index in the request's facts it was "
            "saved from. null when it could be any of several identical facts."
        )
    )


def _advice_field() -> Any:
    # None is "absent", never sent: the published schema is an optional,
    # non-nullable array, so omission and [] stay distinct wire forms.
    return Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=_array_only,
        description=(
            "Only when the newly committed remember set advise: each new "
            "fact_id saved without questions, with the closed code "
            "descriptors_absent; [] when every new fact has questions. "
            "A replay returns the result as stored."
        ),
    )


class RememberSummary(WireModel):
    """What a remember returns unless it asks for full receipts."""

    fact_ids: list[str]
    fact_indexes: list[int | None] = _fact_indexes_field()
    evidence_id: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=_uuid_only,
        description="Present only when the request sent evidence_payload.",
    )
    advice: list[AdviceBody] | None = _advice_field()


class RememberResult(IngestResult):
    fact_indexes: list[int | None] = _fact_indexes_field()
    supersessions: list[SupersessionBody] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "Present only when facts carried supersedes: each new fact_id with "
            "the fact IDs it superseded."
        ),
    )
    advice: list[AdviceBody] | None = _advice_field()


class RememberEnvelope(WireModel):
    """One closed envelope for both forms: ``audit_sequence`` with the short
    result, or both receipts with the full one."""

    outcome: WireOutcome
    result: RememberSummary | RememberResult
    audit_sequence: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=_array_only,
        description=(
            "Without full_receipts: this call's event in the realm's audit "
            "chain. read-audit-events with after_sequence one lower and limit 1 "
            "returns it to a caller with audit-read."
        ),
    )
    mutation_receipt: MutationReceiptBody | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=_array_only,
        description="Only with full_receipts.",
    )
    audit_receipt: AuditReceiptBody | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=_array_only,
        description="Only with full_receipts.",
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
            "word longer than the cap is in no run. Each edge of that run then "
            "moves to a sentence, paragraph or list line boundary if one is "
            "near, keeping those tokens and the cap. A fact can be eligible "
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
    that the caller may read and that pass trust_filters, source_principal_ids
    and relevant_only.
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
            "True when a fact ranked above a returned hit was skipped, to fit "
            "the budget or as counted in excerpt_skipped, so hit positions are "
            "not ranks."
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
    best_skipped_score: float | None = Field(
        ge=0,
        le=1,
        description=(
            "The highest relevance_score among the facts counted in "
            "budget_skipped or excerpt_skipped, null when there are none. It says how strong the best "
            "hit you did not see is, compared with those you did: page on if "
            "it is close to your last hit's score. It is not a probability "
            "and does not say whether the answer is among the skipped facts. "
            "When a hit is returned and skipped_higher_ranked is false it is "
            "at most the lowest returned score."
        ),
    )
    excerpt_skipped: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: value == 0,
        description=(
            "Present only when above 0; absent means none. Of the eligible facts not returned, how many were left out because "
            "choosing their excerpts would have searched more than "
            f"{MAX_EXCERPT_SEARCH_BYTES:,} body bytes in one request, so "
            "whether they fit the budget is not known. They are not counted in "
            "budget_skipped and do not set budget_exhausted. Only a request with "
            "max_hit_bytes can have any. Neither a larger budget nor a recall without "
            "max_hit_bytes brings them back: read them with recall-page."
        ),
    )
    unreadable: int = Field(
        default=0,
        ge=0,
        exclude_if=lambda value: value == 0,
        description=(
            "Present only when above 0; absent means none. How many facts in "
            "scope that you may read and that pass trust_filters and "
            "source_principal_ids were left out because their stored text "
            "is damaged. Whether they match the query is not known, and no "
            "other count includes them. No request brings them back: tell "
            "the operator, whose cairn verify names them."
        ),
    )

    @field_validator("folded")
    @classmethod
    def _distinct(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("folded IDs are distinct")
        return value


def _absent(value: object) -> bool:
    return value is None


class RecallBriefHitBody(WireModel):
    """A hit of a request that sent detail brief: ``body``, or with
    max_hit_bytes ``excerpt`` and ``body_bytes``. Every other optional field
    is a marker, absent when it does not apply."""

    fact_id: str
    trust: str = Field(json_schema_extra=vocabulary(TrustClass))
    body: str | None = Field(
        default=None, exclude_if=_absent, json_schema_extra=_no_default
    )
    excerpt: ExcerptBody | None = Field(
        default=None, exclude_if=_absent, json_schema_extra=_no_default
    )
    body_bytes: int | None = Field(
        default=None, exclude_if=_absent, json_schema_extra=_no_default
    )
    classification: Literal["restricted"] | None = Field(
        default=None,
        exclude_if=_absent,
        json_schema_extra=_no_default,
        description="Only on a restricted fact.",
    )
    has_disagreement: Literal[True] | None = Field(
        default=None,
        exclude_if=_absent,
        json_schema_extra=_no_default,
        description="A disagreement names this fact: read it with history.",
    )
    superseded_by: str | None = Field(
        default=None,
        exclude_if=_absent,
        json_schema_extra=_no_default,
        description="No longer current: the hit above that replaced it.",
    )
    valid_from: str | None = Field(
        default=None, exclude_if=_absent, json_schema_extra=_no_default
    )
    valid_to: str | None = Field(
        default=None, exclude_if=_absent, json_schema_extra=_no_default
    )
    invalidated_at: str | None = Field(
        default=None, exclude_if=_absent, json_schema_extra=_no_default
    )

    @model_validator(mode="after")
    def _one_text(self) -> Self:
        if (self.body is None) != (self.excerpt is not None) or (
            self.excerpt is None
        ) != (self.body_bytes is None):
            raise ValueError("body, or excerpt with body_bytes")
        return self


class RecallBody(WireModel):
    # Closed forms: a whole fact, with max_hit_bytes its excerpt, or with
    # detail brief the short record of either.
    hits: list[RecallFactBody | RecallExcerptHitBody | RecallBriefHitBody]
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
            "under the same query, trust_filters, source_principal_ids and "
            "relevant_only (whose "
            "recall-page default is true)."
        )
    )
    intent: Literal["current", "history", "lookup"] = Field(
        description=(
            "How the server read the query: the intent the request gave, or "
            "the one inferred by the fixed rules. history means predecessors "
            "of the first hits may be among the hits, each flagged "
            "superseded_by; if that was not wanted, repeat the request with "
            "intent current. An inferred history never drops a hit that "
            "current returns. Absent from a server older than the field."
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
            "Newest/oldest only, default source (claimed observation time). "
            "Omit for relevance; even null is refused."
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
    source_principal_ids: list[str] = _source_principals_field()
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
    day in the future, or ``observed_at``, ``valid_from`` or ``valid_to`` is
    an instant UTC cannot represent. ``invalid_descriptor_text``: a
    ``subject``, question or identifier holds a character a body may not."""

    reason: Literal["invalid_body", "invalid_validity", "invalid_descriptor_text"]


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
