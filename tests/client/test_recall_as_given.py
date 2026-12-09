"""The client's as_given argument and the question_shaped_query refusal."""

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest

from cairn.authority.memory_page_types import QUESTION_MESSAGE, QUESTION_REMEDY
from cairn.catalogue.audit import Classification, Scope, ScopeSegment
from cairn.client.cli_input import parse
from cairn.client.command_io import CommandInputError
from cairn.client.errors import RecallFailure
from cairn.client.memory import MemoryClient

SCOPE = Scope("cairn", (ScopeSegment("project", "synthetic"),))
CORRELATION = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
REFUSAL = {
    "failure": {
        "code": "invalid_request",
        "message": QUESTION_MESSAGE,
        "retry": "never",
        "correlation_id": CORRELATION,
        "detail": {"reason": "question_shaped_query", "remedy": QUESTION_REMEDY},
    }
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _refused(
    call: Callable[[MemoryClient], Awaitable[object]],
) -> tuple[dict[str, Any], RecallFailure]:
    sent: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(400, json=REFUSAL)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://cairn.invalid"
    ) as http:
        client = MemoryClient(http, scope=SCOPE, classification=Classification.INTERNAL)
        with pytest.raises(RecallFailure) as caught:
            await call(client)
    (body,) = sent
    return body, caught.value


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("call", "operation"),
    [
        (lambda c: c.recall("What is the port"), "recall"),
        (lambda c: c.recall_page("What is the port"), "recall-page"),
    ],
)
async def test_refusal_is_the_typed_recall_failure_with_detail(
    call: Callable[[MemoryClient], Awaitable[object]], operation: str
) -> None:
    body, failure = await _refused(call)
    assert "as_given" not in body
    assert failure.operation == operation
    assert failure.failure.code == "invalid_request"
    assert failure.failure.retry == "never"
    assert str(failure.failure.correlation_id) == CORRELATION
    assert failure.failure.status_code == 400
    assert failure.failure.detail == (
        ("reason", "question_shaped_query"),
        ("remedy", QUESTION_REMEDY),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.recall("What is the port", as_given=True),
        lambda c: c.recall_page("What is the port", as_given=True),
    ],
)
async def test_as_given_is_sent_when_asked(
    call: Callable[[MemoryClient], Awaitable[object]],
) -> None:
    body, _ = await _refused(call)
    assert body["as_given"] is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.recall("x", as_given=1),
        lambda c: c.recall_page("x", as_given="true"),
    ],
)
async def test_non_boolean_as_given_is_refused_locally(
    call: Callable[[MemoryClient], Awaitable[object]],
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise AssertionError("sent")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://cairn.invalid"
    ) as http:
        client = MemoryClient(http, scope=SCOPE, classification=Classification.INTERNAL)
        with pytest.raises(RecallFailure) as caught:
            await call(client)
    assert caught.value.failure.code == "invalid_as_given"


def _stdin(document: Any) -> Any:
    import io

    return io.BytesIO(json.dumps(document).encode())


def test_cli_input_accepts_as_given_on_initial_requests_only() -> None:
    assert parse("recall", _stdin({"query": "q"})).as_given is False
    assert parse("recall", _stdin({"query": "q", "as_given": True})).as_given is True
    assert (
        parse("recall-page", _stdin({"query": "q", "as_given": True})).as_given is True
    )
    for command, document in (
        ("recall", {"query": "q", "as_given": "yes"}),
        ("recall", {"query": "q", "as_given": None}),
        ("recall-page", {"query": "q", "as_given": 1}),
        ("recall-page", {"cursor": "A" * 43, "as_given": True}),
        (
            "history",
            {"fact_id": "11111111-1111-4111-8111-111111111111", "as_given": True},
        ),
    ):
        with pytest.raises(CommandInputError):
            parse(command, _stdin(document))


# Callers that relay a query a model or a command line supplied: they pass
# the caller's own choice through unchanged, never True on its behalf.
_RELAYS = {"cli.py": "value.as_given", "conversation.py": "value.as_given"}


def test_every_automatic_client_recall_sends_as_given_true() -> None:
    """Each recall or recall_page call in the client package passes
    as_given=True, except the relays above, which pass the caller's choice."""
    import ast
    from pathlib import Path

    import cairn.client

    root = Path(cairn.client.__file__).parent
    seen: dict[str, list[str | None]] = {}
    for path in sorted(root.glob("*.py")):
        if path.name == "memory.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"recall", "recall_page"}
            ):
                continue
            value = next((k.value for k in node.keywords if k.arg == "as_given"), None)
            seen.setdefault(path.name, []).append(
                None if value is None else ast.unparse(value)
            )
    assert set(seen) == {
        "briefing.py",
        "browse_terminal.py",
        "chat_host.py",
        "cli.py",
        "conversation.py",
        "durable_session.py",
        "session.py",
    }, seen
    for name, values in seen.items():
        expected = _RELAYS.get(name, "True")
        assert values and all(v == expected for v in values), (name, values)


def test_lifecycle_hook_recall_document_sets_as_given() -> None:
    import inspect

    from cairn.client import claude_lifecycle

    source = inspect.getsource(claude_lifecycle)
    assert '"as_given": True' in source


@pytest.mark.anyio
async def test_arrival_briefing_recall_sends_as_given() -> None:
    from cairn.client.briefing import build_arrival_briefing

    sent: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(400, json=REFUSAL)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://cairn.invalid"
    ) as http:
        client = MemoryClient(http, scope=SCOPE, classification=Classification.INTERNAL)
        briefing = await build_arrival_briefing(client, "What changed today?")
    assert sent and all(body["as_given"] is True for body in sent)
    assert briefing is not None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        {"code": "authentication_failed"},
        {"code": "dependency_unavailable", "retry": "after-delay"},
        {"retry": "same-request"},
    ],
)
async def test_question_detail_with_other_metadata_is_not_trusted(
    change: dict[str, str],
) -> None:
    """The client agrees with the contract: the question detail is kept only
    on invalid_request with retry never."""

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"failure": {**REFUSAL["failure"], **change}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://cairn.invalid"
    ) as http:
        client = MemoryClient(http, scope=SCOPE, classification=Classification.INTERNAL)
        for call in (client.recall, client.recall_page):
            with pytest.raises(RecallFailure) as caught:
                await call("What is the port")
            assert caught.value.failure.detail is None
