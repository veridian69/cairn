"""Memory-only MCP inventory, with safe errors and the shared dispatcher."""

from typing import cast
from uuid import UUID

from mcp.server.lowlevel import Server
from mcp.types import CallToolResult, Tool, ToolAnnotations
from starlette.requests import Request

from cairn.authority.gate import Actor
from cairn.authority.memory_page_types import PageRejected
from cairn.catalogue.transactions import (
    CatalogueContention,
    CatalogueUnavailable,
    Rejected,
    contention_failure,
    unavailable_failure,
)
from cairn.runtime.logging import OutcomeCode
from cairn.transports.mcp.server import (
    ACTOR_STATE_KEY,
    IDEMPOTENCY_KEY_ARGUMENT,
    _idempotency_key,
    build_tool,
    failure_result,
    forbid_idempotency_key,
    internal_error_result,
    outcome_of,
    rejection_result,
    success_result,
)
from cairn.transports.memory.diagnostic_audit import argument_fingerprint
from cairn.transports.memory.dispatch import MemoryDispatch
from cairn.transports.memory.instructions import SCOPE_DESCRIPTION
from cairn.transports.memory.operations import (
    AUDITED_READ_TOOL_NAMES,
    BY_TOOL,
    MCP_DESCRIPTIONS,
    OPERATIONS,
    PROPOSAL_TOOL_NAMES,
    SESSION_TOOL_NAMES,
)
from cairn.transports.memory.page_failures import (
    page_failure_result,
    question_refusal,
    refusal_envelope,
    refusal_result,
)
from cairn.transports.memory.translation import QuestionShapedQuery
from cairn.transports.rest.middleware import OPERATION_STATE_KEY, OUTCOME_STATE_KEY
from cairn.transports.v1.operations import OperationEntry
from cairn.transports.v1.parsing import WireRejection
from cairn.transports.v1.wire import failure_envelope

MOUNT_PATH = "/memory/v2/mcp"

KEY_RETRY_DESCRIPTION = (
    "Fresh UUIDv4 per new write. On uncertainty, retry with the "
    "same key and identical arguments, never a new key."
)
MUTATION_KEY_DESCRIPTION = (
    "Canonical lowercase hyphenated RFC 4122 variant UUID, any version. "
    + KEY_RETRY_DESCRIPTION
)

# I-27: mutation identity, not a Cairn-assigned UUIDv4 object reference.
PROPOSAL_KEY_SCHEMA = {
    "type": "string",
    "format": "uuid",
    "minLength": 36,
    "maxLength": 36,
    "pattern": r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    "description": (
        "Canonical lowercase hyphenated RFC 4122 variant UUID, any version, including UUIDv5. "
        + KEY_RETRY_DESCRIPTION
    ),
}


def build_memory_tool(entry: OperationEntry) -> Tool:
    tool = build_tool(entry)
    tool.description = MCP_DESCRIPTIONS.get(entry.tool, entry.summary)
    if "scope" in tool.inputSchema["properties"]:
        tool.inputSchema["properties"]["scope"]["description"] = SCOPE_DESCRIPTION
    if entry.mutation:
        properties = tool.inputSchema["properties"]
        if entry.tool in PROPOSAL_TOOL_NAMES:
            properties[IDEMPOTENCY_KEY_ARGUMENT] = dict(PROPOSAL_KEY_SCHEMA)
        else:
            properties[IDEMPOTENCY_KEY_ARGUMENT]["description"] = (
                MUTATION_KEY_DESCRIPTION
            )
    if entry.tool in {"suggest", "proposal-list", "proposal-read"}:
        tool.annotations = ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    return tool


TOOLS = tuple(build_memory_tool(entry) for entry in OPERATIONS)


def build_server(
    dispatch: MemoryDispatch, instructions: str | None = None, *, version: str
) -> Server:
    # Without a version the SDK reports its own package version as
    # serverInfo.version, which reads as Cairn's.
    server: Server = Server("cairn-memory", version=version, instructions=instructions)

    @server.list_tools()  # type: ignore[no-untyped-call, untyped-decorator]
    async def list_tools() -> list[Tool]:
        return list(TOOLS)

    @server.call_tool(validate_input=False)  # type: ignore[untyped-decorator]
    async def call_tool(name: str, arguments: dict[str, object]) -> CallToolResult:
        cid = UUID(int=0)
        signal: dict[str, object] | None = None
        try:
            state = cast(Request, server.request_context.request).scope["state"]
            signal = state
            cid = state["correlation_id"]
            actor: Actor = state[ACTOR_STATE_KEY]
            entry = BY_TOOL[name]
            state[OPERATION_STATE_KEY] = entry.operation
            try:
                key = None
                if entry.mutation:
                    key, body = _idempotency_key(arguments)
                else:
                    forbid_idempotency_key(arguments)
                    body = arguments
                value = await dispatch.run(name, body, actor, key, cid)
                if isinstance(value, PageRejected):
                    result = page_failure_result(value)
                elif isinstance(value, Rejected):
                    named = refusal_envelope(name, value.failure)
                    result = (
                        failure_result(failure_envelope(value.failure))
                        if named is None
                        else refusal_result(named)
                    )
                else:
                    result = success_result(value)
            except QuestionShapedQuery:
                # The same safe denial event as a wire refusal of this read.
                await dispatch.audit_read_rejection(
                    actor, cid, argument_fingerprint(arguments), name
                )
                result = page_failure_result(question_refusal(cid))
            except WireRejection as rejection:
                if name in AUDITED_READ_TOOL_NAMES:
                    await dispatch.audit_read_rejection(
                        actor, cid, argument_fingerprint(arguments), name
                    )
                if name in PROPOSAL_TOOL_NAMES:
                    await dispatch.audit_proposal_rejection(
                        actor, cid, argument_fingerprint(arguments), name
                    )
                if name == "suggest":
                    await dispatch.audit_suggestion_rejection(
                        actor, cid, argument_fingerprint(arguments)
                    )
                if name == "diagnose":
                    await dispatch.audit_diagnostic_rejection(
                        actor, cid, argument_fingerprint(arguments)
                    )
                elif name in SESSION_TOOL_NAMES:
                    await dispatch.audit_session_rejection(
                        actor, cid, argument_fingerprint(arguments), name
                    )
                result = rejection_result(rejection, cid)
            state[OUTCOME_STATE_KEY] = outcome_of(result)
            return result
        except CatalogueContention:
            if signal is not None:
                signal[OUTCOME_STATE_KEY] = OutcomeCode.UNAVAILABLE
            return failure_result(failure_envelope(contention_failure(cid)))
        except CatalogueUnavailable:
            if signal is not None:
                signal[OUTCOME_STATE_KEY] = OutcomeCode.UNAVAILABLE
            return failure_result(failure_envelope(unavailable_failure(cid)))
        except Exception:
            if signal is not None:
                signal[OUTCOME_STATE_KEY] = OutcomeCode.UNAVAILABLE
            return internal_error_result(cid)

    return server
