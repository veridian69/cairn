"""One translation for REST and MCP; attribution only comes from authority."""

from dataclasses import replace
from typing import Literal, cast
from uuid import UUID

from cairn.authority.evidence_window import EvidenceWindow, EvidenceWindowResult
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_page_types import (
    Order,
    RecallContinue,
    RecallPage,
    RecallPageResult,
    TimeBasis,
)
from cairn.authority.memory_types import (
    Disagree,
    History,
    MemoryHistory,
    Recall,
    RecallResult,
    Resolve,
)
from cairn.authority.mutations import (
    DESCRIPTORS_ABSENT,
    AssertionIngested,
    Descriptors,
    IngestAssertion,
    InvalidateFacts,
    Supersede,
    SupersedingIngested,
)
from cairn.authority.recall_pipeline import named_lists, question_shaped
from cairn.catalogue.audit import Classification, Scope
from cairn.catalogue.transactions import Committed, Replayed
from cairn.transports.memory.models import (
    AdviceBody,
    CorrectRequest,
    DisagreeRequest,
    EvidenceWindowBody,
    EvidenceWindowRequest,
    HistoryBody,
    HistoryRequest,
    RecallBody,
    RecallPageBody,
    RecallPageRequest,
    RecallRequest,
    RememberEnvelope,
    RememberFactBody,
    RememberRequest,
    RememberResult,
    RememberSummary,
    ResolveRequest,
    SupersessionBody,
)
from cairn.transports.v1.parsing import WireRejection
from cairn.transports.v1.requests import (
    IngestRequest,
    RetrieveRequest,
)
from cairn.transports.v1.translation import (
    _coerce,
    _scope,
    _uuid,
    ingest_command,
    invalidate_command,
    retrieve_command,
    success_envelope,
    validated,
)
from cairn.transports.v1.wire import (
    RULE_INVALID_VALUE,
    RULE_MISSING_FIELD,
    RULE_UNKNOWN_FIELD,
    encode_uuid,
)

# The closed advice vocabulary, typed for the wire model.
_ADVICE_CODES: dict[str, Literal["descriptors_absent"]] = {
    DESCRIPTORS_ABSENT: "descriptors_absent"
}
_CONTINUATION_FIELDS = frozenset({"scope", "cursor", "budget", "limit"})
# The correction reason a remember records for supersedes given without one.
SUPERSEDE_REASON = "Superseded by a newer fact saved with remember."


class SupersedeReasonWithoutTargets(WireRejection):
    """A compound correction shape refusal that needs an audit event."""


class QuestionShapedQuery(Exception):
    """A recall query worded as a question without ``as_given``. Raised after
    authentication and every wire check, before the query is used; the
    transport appends the safe wire-refusal denial event and renders the
    fixed refusal. Carries nothing from the query."""


def _refuse_question(query: str, as_given: bool) -> None:
    if not as_given and question_shaped(query):
        raise QuestionShapedQuery


def recall_page_request(body: dict[str, object]) -> RecallPageRequest:
    """A continuation is exactly scope, cursor, budget and limit, because
    everything else is bound at creation. Any other field of the model is
    refused as unknown by its presence, before its value is validated."""
    if body.get("cursor") is not None:
        extra = RecallPageRequest.model_fields.keys() - _CONTINUATION_FIELDS
        if present := sorted(extra & body.keys()):
            raise WireRejection(400, RULE_UNKNOWN_FIELD, present[0])
    return validated(RecallPageRequest, body)


def correct_command(model: CorrectRequest) -> tuple[InvalidateFacts, Scope | None]:
    """Normal correction command plus the optional memory-only host restriction."""
    return invalidate_command(model), None if model.scope is None else _scope(
        model.scope, "scope"
    )


_DESCRIPTOR_FIELDS = frozenset({"subject", "questions", "identifiers"})


def remember_command(
    model: RememberRequest,
) -> tuple[
    IngestAssertion, tuple[Supersede | None, ...], tuple[Descriptors | None, ...]
]:
    """The ingest command, what each fact supersedes and each fact's
    descriptors: each empty when no fact carries any, so a plain remember
    is exactly the ingest it was."""
    command = ingest_command(
        IngestRequest(
            **model.model_dump(
                exclude={
                    "advise": True,
                    "full_receipts": True,
                    "facts": {
                        "__all__": {"supersedes", "supersede_reason"}
                        | _DESCRIPTOR_FIELDS
                    },
                }
            ),
            source_type="agent-claim",
            requested_trust="candidate",
        )
    )
    supersedes = tuple(
        _supersede(fact.supersedes, fact.supersede_reason, index)
        for index, fact in enumerate(model.facts)
    )
    descriptors = tuple(_descriptors(fact) for fact in model.facts)
    if all(entry is None for entry in descriptors):
        descriptors = ()
    if all(entry is None for entry in supersedes):
        return command, (), descriptors
    return command, supersedes, descriptors


def remember_request(
    body: dict[str, object],
) -> tuple[
    IngestAssertion,
    tuple[Supersede | None, ...],
    tuple[Descriptors | None, ...],
    bool,
    bool,
]:
    """The remember handler's translation. Descriptor values are taken out
    of the body before the strict model sees it, so that a descriptor of
    the wrong type is refused by the authority, before standing and after
    the supersedes shape, exactly as a descriptor out of bounds is
    (``invalid_descriptors``), rather than as a generic wire refusal. The
    published field types are unchanged; every other field, and a facts
    member that is not an object, is still the model's to refuse. The last
    two are the request's ``advise`` and ``full_receipts``, which change what
    is returned and nothing that is saved."""
    facts = body.get("facts")
    taken: list[dict[str, object]] = []
    if type(facts) is list:
        stripped: list[object] = []
        for item in facts:
            if type(item) is dict:
                taken.append({k: v for k, v in item.items() if k in _DESCRIPTOR_FIELDS})
                stripped.append(
                    {k: v for k, v in item.items() if k not in _DESCRIPTOR_FIELDS}
                )
            else:
                taken.append({})
                stripped.append(item)
        body = {**body, "facts": stripped}
    model = validated(RememberRequest, body)
    command, supersedes, _ = remember_command(model)
    descriptors = tuple(_raw_descriptors(entry) for entry in taken)
    if all(entry is None for entry in descriptors):
        descriptors = ()
    return command, supersedes, descriptors, model.advise, model.full_receipts


def _raw_descriptors(entry: dict[str, object]) -> Descriptors | None:
    """Absent, null and an empty list mean none. Anything else is passed
    on as given, lists as tuples, for the authority's shape check, which
    checks every type."""
    subject = entry.get("subject")
    questions = entry.get("questions")
    identifiers = entry.get("identifiers")
    if subject is None and questions in (None, []) and identifiers in (None, []):
        return None

    def values(value: object) -> object:
        if value is None or value == []:
            return ()
        return tuple(cast("list[object]", value)) if type(value) is list else value

    return Descriptors(
        cast("str | None", subject),
        cast("tuple[str, ...]", values(questions)),
        cast("tuple[str, ...]", values(identifiers)),
    )


def _descriptors(fact: RememberFactBody) -> Descriptors | None:
    """Absent, null and an empty list all mean none; every bound is the
    authority's, judged after ingest standing."""
    if fact.subject is None and not fact.questions and not fact.identifiers:
        return None
    return Descriptors(
        fact.subject, tuple(fact.questions or ()), tuple(fact.identifiers or ())
    )


def _supersede(
    fact_ids: list[str] | None, reason: str | None, index: int
) -> Supersede | None:
    """An empty or absent list supersedes nothing; a reason without one is
    refused rather than silently dropped."""
    if not fact_ids:
        if reason is not None:
            raise SupersedeReasonWithoutTargets(
                400, RULE_INVALID_VALUE, f"facts[{index}].supersede_reason"
            )
        return None
    return Supersede(
        tuple(
            _uuid(value, f"facts[{index}].supersedes[{position}]")
            for position, value in enumerate(fact_ids)
        ),
        SUPERSEDE_REASON if reason is None else reason,
    )


def remember_result(value: AssertionIngested) -> RememberResult:
    indexes = value.fact_indexes if isinstance(value, SupersedingIngested) else None
    # In submitted order, the unproved last, so that a reader who takes the
    # two lists by position is not misled.
    pairs = sorted(
        zip(value.fact_ids, indexes or (None,) * len(value.fact_ids), strict=True),
        key=lambda pair: (pair[1] is None, pair[1] or 0),
    )
    return RememberResult(
        assertion_id=encode_uuid(value.assertion_id),
        fact_ids=[encode_uuid(fact_id) for fact_id, _ in pairs],
        fact_indexes=[index for _, index in pairs],
        evidence_id=(
            None if value.evidence_id is None else encode_uuid(value.evidence_id)
        ),
        supersessions=[
            SupersessionBody(
                fact_id=encode_uuid(fact_id),
                supersedes=[encode_uuid(old) for old in superseded],
            )
            for fact_id, superseded in (
                value.supersessions if isinstance(value, SupersedingIngested) else ()
            )
        ],
        advice=None
        if not isinstance(value, SupersedingIngested) or value.advice is None
        else [
            AdviceBody(
                fact_id=encode_uuid(fact_id),
                codes=[_ADVICE_CODES[code] for code in codes],
            )
            for fact_id, codes in value.advice
        ],
    )


def remember_envelope(
    value: Committed[AssertionIngested] | Replayed[AssertionIngested],
    *,
    full_receipts: bool,
) -> RememberEnvelope:
    result = remember_result(value.value)
    full = success_envelope(value, result)
    if full_receipts:
        return RememberEnvelope(
            outcome=full.outcome,
            result=result,
            mutation_receipt=full.mutation_receipt,
            audit_receipt=full.audit_receipt,
        )
    return RememberEnvelope(
        outcome=full.outcome,
        result=RememberSummary(
            fact_ids=result.fact_ids,
            fact_indexes=result.fact_indexes,
            evidence_id=result.evidence_id,
            advice=result.advice,
        ),
        audit_sequence=full.audit_receipt.sequence,
    )


def _source_principals(values: list[str]) -> frozenset[UUID]:
    """Canonical and distinct, refused by position as ``trust_filters`` is."""
    found: set[UUID] = set()
    for index, value in enumerate(values):
        path = f"source_principal_ids[{index}]"
        identity = _uuid(value, path)
        if identity in found:
            raise WireRejection(400, RULE_INVALID_VALUE, path)
        found.add(identity)
    return frozenset(found)


def recall_command(model: RecallRequest) -> Recall:
    command = retrieve_command(
        RetrieveRequest(
            **model.model_dump(
                exclude={
                    "relevant_only",
                    "max_hit_bytes",
                    "intent",
                    "as_given",
                    "detail",
                    "source_principal_ids",
                }
            )
        )
    )
    source_principals = _source_principals(model.source_principal_ids)
    _refuse_question(command.query, model.as_given)
    return Recall(
        command.scope,
        command.query,
        command.budget,
        command.trust_filters,
        relevant_only=model.relevant_only,
        max_hit_bytes=model.max_hit_bytes,
        intent=model.intent,
        detail=model.detail,
        source_principals=source_principals,
    )


def history_command(model: HistoryRequest) -> History:
    return History(
        _scope(model.scope, "scope"), _uuid(model.fact_id, "fact_id"), model.budget
    )


def disagree_command(model: DisagreeRequest) -> Disagree:
    return Disagree(
        _scope(model.scope, "scope"),
        _uuid(model.left_fact_id, "left_fact_id"),
        _uuid(model.right_fact_id, "right_fact_id"),
        _coerce(Classification, model.classification, "classification"),
        model.reason,
    )


def resolve_command(model: ResolveRequest) -> Resolve:
    return Resolve(
        _scope(model.scope, "scope"),
        _uuid(model.disagreement_id, "disagreement_id"),
        _uuid(model.evidence_id, "evidence_id"),
        None
        if model.selected_fact_id is None
        else _uuid(model.selected_fact_id, "selected_fact_id"),
        model.reason,
    )


def recall_result(value: RecallResult) -> RecallBody:
    return RecallBody.model_validate(
        memory_value(replace(value, policy=named_lists(value.policy)))
    )


def history_result(value: MemoryHistory) -> HistoryBody:
    return HistoryBody.model_validate(memory_value(value))


def recall_page_command(model: RecallPageRequest) -> RecallPage | RecallContinue:
    """Initial or continuation page, from ``recall_page_request``'s model."""
    if model.cursor is not None:
        return RecallContinue(
            _scope(model.scope, "scope"), model.cursor, model.budget, model.limit
        )
    if model.query is None:
        raise WireRejection(400, RULE_MISSING_FIELD, "query")
    order = Order(model.order)
    if "time_basis" in model.model_fields_set and order is Order.RELEVANCE:
        raise WireRejection(400, RULE_INVALID_VALUE, "time_basis")
    base = retrieve_command(
        RetrieveRequest(
            scope=model.scope,
            query=model.query,
            budget=model.budget,
            trust_filters=model.trust_filters,
        )
    )
    source_principals = _source_principals(model.source_principal_ids)
    _refuse_question(base.query, model.as_given)
    return RecallPage(
        base.scope,
        base.query,
        order,
        None if model.time_basis is None else TimeBasis(model.time_basis),
        model.relevant_only,
        base.budget,
        model.limit,
        base.trust_filters,
        source_principals,
    )


def recall_page_result(value: RecallPageResult) -> RecallPageBody:
    return RecallPageBody.model_validate(
        memory_value(replace(value, policy=named_lists(value.policy)))
    )


def evidence_window_command(model: EvidenceWindowRequest) -> EvidenceWindow:
    """Query or offset, never both; every other bound belongs to the authority."""
    if model.query is not None and model.start is not None:
        raise WireRejection(400, RULE_INVALID_VALUE, "start")
    return EvidenceWindow(
        _scope(model.scope, "scope"),
        _uuid(model.evidence_id, "evidence_id"),
        model.budget,
        model.query,
        model.start,
    )


def evidence_window_result(value: EvidenceWindowResult) -> EvidenceWindowBody:
    return EvidenceWindowBody.model_validate(memory_value(value))
