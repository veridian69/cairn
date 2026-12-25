"""REST and MCP renderers for the operation-local failure packets of recall,
recall-page and evidence-window.

Legacy FailureBody/StableFailure.detail stay closed; these operations carry
their own detail (models.PageFailureEnvelope, models.QuestionFailureEnvelope),
rendered identically here on both transports.
"""

from uuid import UUID

from mcp.types import CallToolResult, TextContent
from starlette.requests import Request
from starlette.responses import JSONResponse

from cairn.authority.memory_page_types import (
    QUESTION_MESSAGE,
    PageBudgetTooSmall,
    PageRejected,
    QuestionShaped,
)
from cairn.catalogue.transactions import FailureCode, RetryClass, StableFailure
from cairn.transports.mcp.server import _canonical_json
from cairn.transports.memory.models import (
    AlreadyInvalidatedDetailBody,
    AlreadyInvalidatedFailureBody,
    AlreadyInvalidatedFailureEnvelope,
    ContinuationDetailBody,
    InvalidTargetDetailBody,
    InvalidTargetFailureBody,
    InvalidTargetFailureEnvelope,
    PageBudgetDetailBody,
    PageFailureBody,
    PageFailureEnvelope,
    QuestionFailureBody,
    QuestionFailureEnvelope,
    QuestionShapedDetailBody,
    UnreadableWriteDetailBody,
    UnreadableWriteFailureBody,
    UnreadableWriteFailureEnvelope,
)
from cairn.transports.rest.v1.errors import (
    _RETRY_AFTER_CODES,
    RETRY_AFTER_SECONDS,
    STATUS_BY_FAILURE_CODE,
    signal_failure,
)


def question_refusal(correlation_id: UUID) -> PageRejected:
    """The question_shaped_query refusal: fixed text, never the query."""
    return PageRejected(
        StableFailure(
            FailureCode.INVALID_REQUEST,
            QUESTION_MESSAGE,
            correlation_id,
            RetryClass.NEVER,
        ),
        QuestionShaped(),
    )


def page_failure_envelope(
    value: PageRejected,
) -> PageFailureEnvelope | QuestionFailureEnvelope:
    detail = value.detail
    code = value.failure.code.value
    message = value.failure.safe_message
    retry = value.failure.retry.value
    correlation_id = str(value.failure.correlation_id)
    if isinstance(detail, QuestionShaped):
        # question_refusal() builds exactly these; the envelope admits no other.
        if (code, retry) != ("invalid_request", "never"):
            raise ValueError("question refusal metadata")
        return QuestionFailureEnvelope(
            failure=QuestionFailureBody(
                code="invalid_request",
                message=message,
                retry="never",
                correlation_id=correlation_id,
                detail=QuestionShapedDetailBody(
                    reason="question_shaped_query", remedy=detail.remedy
                ),
            )
        )
    return PageFailureEnvelope(
        failure=PageFailureBody(
            code=code,
            message=message,
            retry=retry,
            correlation_id=correlation_id,
            detail=PageBudgetDetailBody(
                reason="page_budget_too_small",
                minimum_budget=detail.minimum_budget,
            )
            if isinstance(detail, PageBudgetTooSmall)
            else ContinuationDetailBody(reason="continuation_unavailable"),
        )
    )


def page_failure_response(value: PageRejected, *, request: Request) -> JSONResponse:
    signal_failure(request, value.failure.code)
    headers = (
        {"Retry-After": str(RETRY_AFTER_SECONDS)}
        if value.failure.code in _RETRY_AFTER_CODES
        else {}
    )
    return JSONResponse(
        page_failure_envelope(value).model_dump(mode="json", exclude_none=True),
        status_code=STATUS_BY_FAILURE_CODE[value.failure.code],
        headers=headers,
    )


def page_failure_result(value: PageRejected) -> CallToolResult:
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=_canonical_json(
                    page_failure_envelope(value).model_dump(
                        mode="json", exclude_none=True
                    )
                ),
            )
        ],
        structuredContent=None,
        isError=True,
    )


# The tools whose refusal may be named, and the reasons each can carry.
# The authority puts the reason in ``StableFailure.detail.rule``; the legacy
# envelope drops it (it is no wire rule), and any other tool keeps that
# envelope even if a reason arrives.
REFUSAL_REASONS: dict[str, tuple[str, ...]] = {
    "correct": ("fact_already_invalidated",),
    "remember": (
        "fact_already_invalidated",
        "invalid_body",
        "invalid_validity",
        "invalid_descriptor_text",
    ),
    "propose": ("invalid_target",),
}

RefusalEnvelope = (
    AlreadyInvalidatedFailureEnvelope
    | InvalidTargetFailureEnvelope
    | UnreadableWriteFailureEnvelope
)


def refusal_envelope(tool: str, failure: StableFailure) -> RefusalEnvelope | None:
    """The named data refusal ``tool`` may return for ``failure``, if it is
    one: invalid_request, never retried, carrying one of that tool's
    reasons."""
    if (
        failure.detail is None
        or failure.detail.rule not in REFUSAL_REASONS.get(tool, ())
        or (failure.code, failure.retry)
        != (FailureCode.INVALID_REQUEST, RetryClass.NEVER)
    ):
        return None
    reason = failure.detail.rule
    message = failure.safe_message
    correlation_id = str(failure.correlation_id)
    if reason == "invalid_target":
        return InvalidTargetFailureEnvelope(
            failure=InvalidTargetFailureBody(
                code="invalid_request",
                message=message,
                retry="never",
                correlation_id=correlation_id,
                detail=InvalidTargetDetailBody(reason="invalid_target"),
            )
        )
    if reason in ("invalid_body", "invalid_validity", "invalid_descriptor_text"):
        return UnreadableWriteFailureEnvelope(
            failure=UnreadableWriteFailureBody(
                code="invalid_request",
                message=message,
                retry="never",
                correlation_id=correlation_id,
                detail=UnreadableWriteDetailBody.model_validate({"reason": reason}),
            )
        )
    return AlreadyInvalidatedFailureEnvelope(
        failure=AlreadyInvalidatedFailureBody(
            code="invalid_request",
            message=message,
            retry="never",
            correlation_id=correlation_id,
            detail=AlreadyInvalidatedDetailBody(reason="fact_already_invalidated"),
        )
    )


def refusal_response(
    envelope: RefusalEnvelope,
    *,
    request: Request,
) -> JSONResponse:
    signal_failure(request, FailureCode.INVALID_REQUEST)
    return JSONResponse(
        envelope.model_dump(mode="json"),
        status_code=STATUS_BY_FAILURE_CODE[FailureCode.INVALID_REQUEST],
    )


def refusal_result(
    envelope: RefusalEnvelope,
) -> CallToolResult:
    return CallToolResult(
        content=[
            TextContent(
                type="text", text=_canonical_json(envelope.model_dump(mode="json"))
            )
        ],
        structuredContent=None,
        isError=True,
    )
