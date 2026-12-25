import json
import logging
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

import anyio
import anyio.abc
import pytest
import uvicorn
from asgi_lifespan import LifespanManager
from mcp.types import JSONRPCMessage
from memory_support import SCOPE, Api, Instance, serve
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from support.served import driving

from cairn.authority.memory import CairnMemory
from cairn.catalogue.transactions import CatalogueContention
from cairn.operations.metrics import Metrics
from cairn.runtime.logging import SafeLogger
from cairn.transports.mcp.server import MAX_FRAME_DEPTH, _nests_beyond, screen_frame
from cairn.transports.memory.operations import BY_TOOL
from cairn.transports.memory.server import EVERYDAY_MOUNT_PATH, build_memory_tool
from cairn.transports.rest.middleware import FoundationMiddleware
from cairn.transports.v1.parsing import MAX_REQUEST_BYTES, WireRejection


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/memory/v2/remember", "/memory/v2/mcp"])
async def test_authentication_does_not_wait_for_the_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The body, which never arrives, is read only to be discarded, once the
    denial is sent."""
    monkeypatch.setattr("cairn.transports.rest.middleware.UNREAD_BODY_SECONDS", 0.1)
    instance = Instance(tmp_path)

    async def hostile_body() -> AsyncIterator[bytes]:
        await anyio.sleep_forever()
        yield b""

    async with serve(instance) as http:
        with anyio.fail_after(10):
            response = await http.post(
                path,
                content=hostile_body(),
                headers={"Content-Type": "application/json"},
            )
        assert response.status_code == 401
        assert response.json()["failure"]["code"] == "authentication_failed"


@pytest.mark.anyio
async def test_exact_mounts_and_independent_tool_inventories(tmp_path: Path) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    async with serve(instance) as http:
        for path, forbidden in [
            ("/v1/mcp", "remember"),
            ("/memory/v2/mcp", "create-grant"),
        ]:
            listed = await http.post(
                path,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            names = {tool["name"] for tool in listed.json()["result"]["tools"]}
            assert forbidden not in names
            if path.startswith("/memory"):
                assert names == {
                    "diagnose",
                    "remember",
                    "recall",
                    "recall-page",
                    "evidence-window",
                    "history",
                    "suggest",
                    "propose",
                    "proposal-list",
                    "proposal-read",
                    "proposal-accept",
                    "proposal-reject",
                    "disagree",
                    "resolve",
                    "correct",
                    "session-open",
                    "turn-begin",
                    "turn-prepare",
                    "turn-commit",
                    "turn-abandon",
                    "session-read",
                    "visit-issue",
                    "visit-acknowledge",
                }
            response = await http.post(
                path,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": forbidden, "arguments": {}},
                },
            )
            assert "error" in response.json()
        for path in ["/memory/v2/missing", "/memory/v2/mcp/child", "/memory/v2/mcp/"]:
            response = await http.post(path, headers=headers)
            assert response.status_code == 404
            assert response.json()["failure"]["code"] == "not_found"
        response = await http.get("/memory/v2/recall", headers=headers)
        assert response.status_code == 405
        assert response.json()["failure"]["detail"]["rule"] == "method_not_allowed"


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/memory/v1/recall", "/memory/v1/mcp"])
async def test_memory_v1_is_not_served(tmp_path: Path, path: str) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    async with serve(instance) as http:
        response = await http.post(path, headers=headers, json={})
        assert response.status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_strict_json_admission(tmp_path: Path, transport: str) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    path = "/memory/v2/recall" if transport == "rest" else "/memory/v2/mcp"
    async with serve(instance) as http:
        for raw, rule in [
            ("[]", "body_not_object"),
            ('{"scope":{},"scope":{}}', "duplicate_json_key"),
            ('{"secret":"do not echo"', "malformed_json"),
            (" " * (MAX_REQUEST_BYTES + 1), "body_too_large"),
        ]:
            response = await http.post(path, headers=headers, content=raw)
            document = response.json()
            failure = (
                document["failure"]
                if transport == "rest"
                else document["error"]["data"]["failure"]
            )
            assert failure["detail"]["rule"] == rule
            assert "do not echo" not in response.text


@asynccontextmanager
async def _listening(instance: Instance) -> AsyncIterator[int]:
    """The application behind a real uvicorn socket: its port."""
    application = instance.application()
    async with LifespanManager(application):
        with driving(instance.handle):
            async with _uvicorn(application) as port:
                yield port


@asynccontextmanager
async def _uvicorn(application: ASGIApp) -> AsyncIterator[int]:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        server = uvicorn.Server(
            uvicorn.Config(application, lifespan="off", log_config=None)
        )
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(server.serve, [listener])
            try:
                yield listener.getsockname()[1]
            finally:
                server.should_exit = True


async def _stalled(port: int, path: str, token: str) -> anyio.abc.SocketStream:
    """A kept-alive request whose body stops after its first bytes."""
    client = await anyio.connect_tcp("127.0.0.1", port)
    await client.send(
        f"POST {path} HTTP/1.1\r\nHost: cairn\r\nConnection: keep-alive\r\n"
        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
        'Accept: application/json\r\nContent-Length: 100\r\n\r\n{"private": '.encode()
    )
    return client


_BODY_PATHS = ["/v1/retrieve", "/memory/v2/recall", "/v1/mcp", "/memory/v2/mcp"]
_MOUNTS = [*_BODY_PATHS, EVERYDAY_MOUNT_PATH]


@pytest.mark.anyio
async def test_a_silent_body_is_answered_and_its_connection_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over a real socket: without the close, uvicorn keeps the connection
    for its keep-alive time, 5 s, or for as long as the client sends."""
    monkeypatch.setattr("cairn.transports.v1.parsing.BODY_SILENCE_SECONDS", 0.2)
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with _listening(instance) as port:
        for path in _BODY_PATHS:
            answer = b""
            async with await _stalled(port, path, token) as client:
                with anyio.fail_after(4):
                    async for part in client:
                        answer += part
            head, _, body = answer.partition(b"\r\n\r\n")
            document = json.loads(body)
            if path.endswith("/mcp"):
                assert head.startswith(b"HTTP/1.1 400 ")
                assert document["id"] is None
                document = document["error"]["data"]
            else:
                assert head.startswith(b"HTTP/1.1 408 ")
            assert b"connection: close" in head.lower().split(b"\r\n")
            failure = document["failure"]
            assert (failure["code"], failure["retry"]) == ("invalid_request", "never")
            assert failure["detail"] == {"field_path": "body", "rule": "body_timeout"}


async def _answer(client: anyio.abc.SocketStream) -> tuple[bytes, dict[str, str]]:
    """The next answer's status line and its headers, its body read too."""
    received = b""
    while b"\r\n\r\n" not in received:
        received += await client.receive()
    head, _, body = received.partition(b"\r\n\r\n")
    status, *lines = head.split(b"\r\n")
    headers = dict(line.decode().lower().split(": ", 1) for line in lines)
    length = int(headers["content-length"])
    while len(body) < length:
        body += await client.receive()
    assert len(body) == length, body[length:]
    json.loads(body)
    return status, headers


def _head(method: str, path: str, *headers: str) -> bytes:
    lines = (f"{method} {path} HTTP/1.1", "Host: cairn", *headers)
    return "\r\n".join((*lines, "", "")).encode()


_JSON = ("Accept: application/json", "Content-Type: application/json")
_BEARER = "Authorization: Bearer {token}"


@pytest.mark.anyio
@pytest.mark.parametrize("framing", ["length", "chunked"])
@pytest.mark.parametrize(
    ("method", "path", "headers", "status"),
    [
        *[("POST", path, _JSON, 401) for path in _MOUNTS],
        *[
            ("POST", path, (_BEARER,), 400 if "/mcp" in path else 415)
            for path in _MOUNTS
        ],
        ("POST", "/v1/missing", _JSON, 404),
        ("PUT", "/v1/retrieve", _JSON, 405),
        ("PUT", "/v1/mcp", _JSON, 405),
        ("GET", "/health/live", (), 200),
    ],
)
async def test_an_answer_before_the_body_is_complete_closes_the_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    framing: str,
    method: str,
    path: str,
    headers: tuple[str, ...],
    status: int,
) -> None:
    """Though the client goes on sending, which stops uvicorn's keep-alive
    timer."""
    monkeypatch.setattr("cairn.transports.rest.middleware.UNREAD_BODY_SECONDS", 0.3)
    chunked = framing == "chunked"
    body = "Transfer-Encoding: chunked" if chunked else "Content-Length: 100000"
    piece = b"1\r\n{\r\n" if chunked else b"{"
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    sent = _head(method, path, *(h.format(token=token) for h in headers), body)
    async with _listening(instance) as port:
        async with await anyio.connect_tcp("127.0.0.1", port) as client:
            await client.send(sent + piece)
            answered, answer = await _answer(client)
            assert answered.startswith(f"HTTP/1.1 {status} ".encode())
            closed, surplus = False, b""
            with anyio.move_on_after(3):
                while not closed:
                    # A failed send does not end this: bytes that arrived
                    # before it are still queued, and only a read shows them.
                    with suppress(anyio.BrokenResourceError):
                        await client.send(piece)
                    try:
                        with anyio.move_on_after(0.05):
                            surplus += await client.receive()
                    except (anyio.EndOfStream, anyio.BrokenResourceError):
                        closed = True
            assert closed
            assert surplus == b""
            assert answer["connection"] == "close"


@pytest.mark.anyio
@pytest.mark.parametrize("framing", ["length", "chunked"])
@pytest.mark.parametrize("path", _MOUNTS)
async def test_a_body_over_the_limit_is_answered_to_a_client_that_sends_it_all(
    tmp_path: Path, framing: str, path: str
) -> None:
    """The client reads only once it has sent everything. A connection closed
    with data still arriving is reset, and the answer is lost."""
    size = MAX_REQUEST_BYTES + 1024 * 1024
    chunked = framing == "chunked"
    body = "Transfer-Encoding: chunked" if chunked else f"Content-Length: {size}"
    piece = b" " * 65536
    if chunked:
        piece = b"10000\r\n" + piece + b"\r\n"
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with _listening(instance) as port:
        async with await anyio.connect_tcp("127.0.0.1", port) as client:
            with anyio.fail_after(10):
                await client.send(
                    _head("POST", path, *_JSON, _BEARER.format(token=token), body)
                )
                for _ in range(size // 65536):
                    await client.send(piece)
                if chunked:
                    await client.send(b"0\r\n\r\n")
                status, headers = await _answer(client)
                assert status.split()[1] == (b"400" if "/mcp" in path else b"413")
                assert headers["connection"] == "close"
                with pytest.raises(anyio.EndOfStream):
                    await client.receive()


@pytest.mark.anyio
@pytest.mark.parametrize("framing", ["length", "chunked"])
@pytest.mark.parametrize("path", _MOUNTS)
async def test_a_refusal_of_a_body_read_whole_keeps_the_connection(
    tmp_path: Path, framing: str, path: str
) -> None:
    chunked = framing == "chunked"
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    bearer = _BEARER.format(token=token)
    refused = _head(
        "POST",
        path,
        *_JSON,
        bearer,
        "Transfer-Encoding: chunked" if chunked else "Content-Length: 2",
    ) + (b"2\r\n[]\r\n0\r\n\r\n" if chunked else b"[]")
    async with _listening(instance) as port:
        async with await anyio.connect_tcp("127.0.0.1", port) as client:
            with anyio.fail_after(10):
                # A request without a body is complete, answered unread or not.
                for request, status in (
                    (refused, b"400"),
                    (refused, b"400"),
                    (_head("GET", "/health/live"), b"200"),
                    (_head("POST", path, "Content-Length: 0"), b"401"),
                    (_head("POST", path, "Content-Length: 00"), b"401"),
                    (refused, b"400"),
                ):
                    await client.send(request)
                    answered, headers = await _answer(client)
                    assert answered.split()[1] == status
                    assert "connection" not in headers


_LARGE = b"x" * (8 * 1024 * 1024)


def _large_answer(*headers: tuple[bytes, bytes]) -> ASGIApp:
    """An answer beyond every socket buffer, sent in two parts without reading
    the body."""

    async def application(scope: Scope, receive: Receive, send: Send) -> None:
        await send(
            {"type": "http.response.start", "status": 200, "headers": [*headers]}
        )
        half = len(_LARGE) // 2
        await send(
            {"type": "http.response.body", "body": _LARGE[:half], "more_body": True}
        )
        await send({"type": "http.response.body", "body": _LARGE[half:]})

    return FoundationMiddleware(
        application, logger=SafeLogger(logging.getLogger("answer")), metrics=Metrics()
    )


_LARGE_REQUEST = _head("GET", "/", "Content-Length: 10") + b"{"


@pytest.mark.anyio
@pytest.mark.parametrize("declared", [True, False])
async def test_a_client_that_never_reads_a_large_answer_does_not_hold_the_request(
    monkeypatch: pytest.MonkeyPatch, declared: bool
) -> None:
    """The abandoned end still closes the connection, once the client has
    taken what uvicorn buffered; nothing of that is lost. The answer is
    complete without the end, as its length is stated even where the
    application did not."""
    monkeypatch.setattr("cairn.transports.rest.middleware.UNREAD_BODY_SECONDS", 0.3)
    length = (b"content-length", str(len(_LARGE)).encode())
    served = _large_answer(*[length] * declared)
    ended = anyio.Event()

    async def application(scope: Scope, receive: Receive, send: Send) -> None:
        await served(scope, receive, send)
        ended.set()

    async with _uvicorn(application) as port:
        async with await anyio.connect_tcp("127.0.0.1", port) as client:
            await client.send(_LARGE_REQUEST)
            with anyio.fail_after(5):
                await ended.wait()
            with anyio.fail_after(10):
                answer = b"".join([part async for part in client])
            head, _, body = answer.partition(b"\r\n\r\n")
            lines = head.lower().split(b"\r\n")
            assert b"connection: close" in lines
            assert lines.count(b": ".join(length)) == 1
            assert body == _LARGE


@pytest.mark.anyio
async def test_a_client_that_reads_slowly_within_the_limit_gets_the_whole_answer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with _uvicorn(_large_answer()) as port:
        async with await anyio.connect_tcp("127.0.0.1", port) as client:
            await client.send(_LARGE_REQUEST[:-1] + b'{"a": 123}')
            answer = b""
            with anyio.fail_after(10):
                await anyio.sleep(1)
                async for part in client:
                    answer += part
            _, _, body = answer.partition(b"\r\n\r\n")
            assert body == _LARGE
    assert "without completing response" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("length", [b"abc", b"\xb2", b"-1", b"9" * 5000])
async def test_a_length_that_is_no_usable_number_counts_as_an_unread_body(
    monkeypatch: pytest.MonkeyPatch, length: bytes
) -> None:
    """uvicorn refuses these itself; the middleware must not fail on one. The
    end is sent although the time for the body is used up."""
    monkeypatch.setattr("cairn.transports.rest.middleware.UNREAD_BODY_SECONDS", 0.05)
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        await anyio.sleep_forever()
        raise AssertionError

    scope: Scope = {"type": "http", "headers": [(b"content-length", length)]}
    with anyio.fail_after(5):
        await _large_answer()(scope, receive, send)
    assert (b"connection", b"close") in sent[0]["headers"]
    assert [m.get("more_body", False) for m in sent[1:]] == [True, False]


@pytest.mark.anyio
async def test_a_client_that_leaves_during_its_body_is_not_an_internal_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    logs = ""
    async with _listening(instance) as port:
        for path in _BODY_PATHS:
            await (await _stalled(port, path, token)).aclose()
        with anyio.fail_after(10):
            while logs.count('"request_completed"') < len(_BODY_PATHS):
                await anyio.sleep(0.01)
                logs += capsys.readouterr().err
    records = [json.loads(line) for line in logs.splitlines() if line.startswith("{")]
    requests = [r for r in records if r["event"] == "request_completed"]
    assert [r["outcome_code"] for r in requests] == ["client_disconnected"] * 4
    assert not any("exception_type" in r for r in requests)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_contention_and_internal_errors_are_safe_and_labelled(
    tmp_path: Path,
    transport: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        for exception, code, retry in [
            (CatalogueContention(), "dependency_unavailable", "after-delay"),
            (
                RuntimeError("secret payload must stay hidden"),
                "internal_error",
                "never",
            ),
        ]:

            def fail(*args: Any, error: Exception = exception, **kwargs: Any) -> Any:
                raise error

            monkeypatch.setattr(CairnMemory, "recall", fail)
            result = await api.call("recall", {"scope": SCOPE, "query": "safe"})
            assert result["failure"]["code"] == code, result
            assert result["failure"]["retry"] == retry, result
            assert "secret payload" not in str(result)
        metrics = (await http.get("/metrics")).text
        assert 'operation="memory_recall"' in metrics
        assert 'outcome_code="unavailable"' in metrics
    logs = capsys.readouterr().err
    assert token not in logs
    assert "secret payload" not in logs
    assert '"operation": "memory_recall"' in logs


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_hidden_relationships_do_not_disclose_identifiers(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, author_token = instance.add_actor()
    _, reader_token = instance.add_actor(read_clearance="internal")
    async with serve(instance) as http:
        author = Api(http, author_token, transport)
        visible = await author.remember("Public approach.")
        hidden = await author.remember(
            "Restricted approach.", classification="restricted"
        )
        left, right = visible["result"]["fact_ids"][0], hidden["result"]["fact_ids"][0]
        disagreement = await author.call(
            "disagree",
            {
                "scope": SCOPE,
                "left_fact_id": left,
                "right_fact_id": right,
                "classification": "restricted",
                "reason": "Restricted comparison.",
            },
            key=str(uuid4()),
        )
        relation = disagreement["result"]["relationship_id"]
        reader = Api(http, reader_token, transport)
        recall = await reader.call("recall", {"scope": SCOPE, "query": "approach"})
        history = await reader.call("history", {"scope": SCOPE, "fact_id": left})
        for result in (recall, history):
            assert result["disagreements"] == []
            assert right not in json.dumps(result)
            assert relation not in json.dumps(result)
            assert "Restricted" not in json.dumps(result)


# A lone surrogate is legal as a JSON escape and has no UTF-8 bytes, so an
# answer that repeats one cannot be sent. Written as the escape throughout.
LONE = "\\ud800"
WRITE_TOOLS = [
    pytest.param("/memory/v2/mcp", "remember", {}, id="memory"),
    pytest.param("/v1/mcp", "ingest", {"source_type": "agent-claim"}, id="v1"),
]


def _headers(token: str, **extra: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        **extra,
    }


def _protocol_refusal(response: Any, *, request_id: object, field: str) -> None:
    assert response.status_code == 400, response.text
    frame = response.json()
    assert frame["id"] == request_id
    failure = frame["error"]["data"]["failure"]
    assert failure["code"] == "invalid_request"
    assert failure["detail"] == {"field_path": field, "rule": "invalid_value"}


@pytest.mark.anyio
@pytest.mark.parametrize(("path", "tool", "extra"), WRITE_TOOLS)
async def test_an_id_no_answer_can_carry_is_refused_before_the_write(
    tmp_path: Path, path: str, tool: str, extra: dict[str, str]
) -> None:
    """The write used to commit and the answer then fail as internal_error,
    retry never. Now nothing runs: the same key commits fresh afterwards."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    call = {
        "jsonrpc": "2.0",
        "id": "ID",
        "method": "tools/call",
        "params": {
            "name": tool,
            "arguments": {
                "scope": SCOPE,
                "classification": "internal",
                "facts": [{"body": "The kiln is booked for Friday."}],
                "idempotency_key": str(uuid4()),
                **extra,
            },
        },
    }
    async with serve(instance) as http:
        refused = await http.post(
            path,
            headers=_headers(token),
            content=json.dumps(call).replace('"ID"', f'"{LONE}"'),
        )
        _protocol_refusal(refused, request_id=None, field="id")
        assert instance.rows("SELECT COUNT(*) FROM facts") == [(0,)]
        again = await http.post(path, headers=_headers(token), json=call)
        document = json.loads(again.json()["result"]["content"][0]["text"])
        assert document["outcome"] == "committed"


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/memory/v2/mcp", "/v1/mcp"])
@pytest.mark.parametrize("method", ["ping", "tools/list", "initialize", "unknown"])
async def test_an_id_no_answer_can_carry_is_refused_on_every_method(
    tmp_path: Path, path: str, method: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        response = await http.post(
            path,
            headers=_headers(token),
            content=f'{{"jsonrpc":"2.0","id":"{LONE}","method":"{method}"}}',
        )
        _protocol_refusal(response, request_id=None, field="id")


@pytest.mark.anyio
@pytest.mark.parametrize(("path", "tool", "extra"), WRITE_TOOLS)
@pytest.mark.parametrize("place", ["metadata", "arguments", "_meta"])
async def test_a_frame_key_with_no_utf8_form_is_refused_by_the_screen(
    tmp_path: Path, path: str, tool: str, extra: dict[str, str], place: str
) -> None:
    """The SDK answered these itself, with no Cairn failure in the error."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    arguments: dict[str, Any] = {
        "scope": SCOPE,
        "classification": "internal",
        "facts": [{"body": "The kiln is booked for Friday."}],
        "idempotency_key": str(uuid4()),
        **extra,
    }
    params: dict[str, Any] = {"name": tool, "arguments": arguments}
    if place == "metadata":
        arguments["metadata"] = {"list": [{"KEY": 1}]}
    elif place == "arguments":
        arguments["KEY"] = 1
    else:
        params["_meta"] = {"KEY": 1}
    frame = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}
    async with serve(instance) as http:
        response = await http.post(
            path,
            headers=_headers(token),
            content=json.dumps(frame).replace('"KEY"', f'"{LONE}"'),
        )
        _protocol_refusal(response, request_id=7, field="params")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    [
        "/memory/v2/recall",
        "/memory/v2/remember",
        "/memory/v2/mcp",
        "/v1/retrieve",
        "/v1/ingest",
        "/v1/mcp",
    ],
)
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(f'{{"{LONE}":1,"{LONE}":2}}', id="top-level"),
        pytest.param(f'{{"metadata":{{"{LONE}":1,"{LONE}":2}}}}', id="nested"),
    ],
)
async def test_a_duplicated_key_with_no_utf8_form_is_refused_as_a_duplicate(
    tmp_path: Path, path: str, body: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        response = await http.post(path, headers=_headers(token), content=body)
        assert response.status_code == 400, response.text
        document = response.json()
        failure = (document["error"]["data"] if path.endswith("/mcp") else document)[
            "failure"
        ]
        assert failure["code"] == "invalid_request"
        assert failure["detail"] == {
            "field_path": LONE,
            "rule": "duplicate_json_key",
        }


@pytest.mark.anyio
@pytest.mark.parametrize(("path", "tool", "extra"), WRITE_TOOLS)
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_an_evidence_payload_with_no_utf8_form_is_refused(
    tmp_path: Path, path: str, tool: str, extra: dict[str, str], transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    key = str(uuid4())
    body: dict[str, Any] = {
        "scope": SCOPE,
        "classification": "internal",
        "facts": [{"body": "The kiln is booked for Friday."}],
        "evidence_payload": "\ud800",
        **extra,
    }
    async with serve(instance) as http:
        if transport == "rest":
            response = await http.post(
                path.replace("mcp", tool),
                headers=_headers(token, **{"Idempotency-Key": key}),
                content=json.dumps(body),
            )
            document = response.json()
        else:
            params = {"name": tool, "arguments": {**body, "idempotency_key": key}}
            response = await http.post(
                path,
                headers=_headers(token),
                content=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": params,
                    }
                ),
            )
            document = json.loads(response.json()["result"]["content"][0]["text"])
        assert document["failure"]["code"] == "invalid_request"
        assert document["failure"]["detail"] == {
            "field_path": "evidence_payload",
            "rule": "invalid_value",
        }


REALM_ID_TOOLS: list[tuple[str, dict[str, Any]]] = [
    ("create-principal", {"kind": "human", "label": "x"}),
    ("issue-credential", {"principal_id": str(uuid4())}),
    ("revoke-credential", {"credential_id": str(uuid4()), "reason_code": "x"}),
    ("revoke-grant", {"grant_id": str(uuid4()), "reason_code": "x"}),
    (
        "create-grant",
        {
            "grant": {
                "principal_id": str(uuid4()),
                "realm_id": "acme",
                "segments": [],
                "operations": ["retrieve"],
                "read_clearance": "internal",
                "write_classifications": [],
            }
        },
    ),
    ("read-audit-events", {"scope_prefix": []}),
]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize(("tool", "extra"), REALM_ID_TOOLS)
async def test_a_realm_id_with_no_utf8_form_is_refused_as_a_malformed_one(
    tmp_path: Path, transport: str, tool: str, extra: dict[str, Any]
) -> None:
    """The answer is a malformed realm identifier's, which comes before any
    grant is looked at, and a secret beside the surrogate changes nothing."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    failures = []
    async with serve(instance) as http:
        # The key is the screening corpus's fabricated one.
        for realm_id in ("Not A Realm", "acme\ud800", "AKIATTD4UVLFC705B0VV \ud800"):
            body: dict[str, Any] = {"realm_id": realm_id, **extra}
            key = str(uuid4())
            read = tool == "read-audit-events"
            if transport == "rest":
                response = await http.post(
                    f"/v1/{tool}",
                    headers=_headers(
                        token, **({} if read else {"Idempotency-Key": key})
                    ),
                    content=json.dumps(body),
                )
                assert response.status_code == 400, response.text
                document = response.json()
            else:
                if not read:
                    body["idempotency_key"] = key
                response = await http.post(
                    "/v1/mcp",
                    headers=_headers(token),
                    content=json.dumps(_tool_call(tool, body)),
                )
                document = json.loads(response.json()["result"]["content"][0]["text"])
            failure = document["failure"]
            failure.pop("correlation_id")
            failures.append(failure)
    assert failures[0]["code"] == "invalid_request"
    assert failures[1] == failures[2] == failures[0]


def _tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


SUBMITTED = "the submitted words"


def _nested(depth: int, kind: str) -> object:
    """Text inside ``depth`` lists or objects."""
    value: object = SUBMITTED
    for _ in range(depth):
        value = [value] if kind == "list" else {"k": value}
    return value


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.text = ""

    def emit(self, record: logging.LogRecord) -> None:
        self.text += record.getMessage()


@pytest.fixture
def root_log() -> Iterator[_Records]:
    root = logging.getLogger()
    handler, level = _Records(), root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


def _deep_frame(place: str, depth: int, kind: str) -> dict[str, Any]:
    """A frame whose containers nest exactly ``depth`` deep, itself counted."""
    if place == "cancelled":
        return {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 1, "extra": _nested(depth - 2, kind)},
        }
    if place == "ping":
        return {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "ping",
            "params": {"_meta": {"extra": _nested(depth - 3, kind)}},
        }
    return _tool_call(
        "remember" if place == "memory-call" else "ingest",
        {"metadata": {"extra": _nested(depth - 4, kind)}},
    )


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["list", "object"])
@pytest.mark.parametrize("depth", [MAX_FRAME_DEPTH + 1, 300, 900])
@pytest.mark.parametrize(
    ("path", "place"),
    [
        ("/memory/v2/mcp", "cancelled"),
        ("/v1/mcp", "cancelled"),
        ("/memory/v2/mcp", "ping"),
        ("/memory/v2/mcp", "memory-call"),
        ("/v1/mcp", "v1-call"),
    ],
)
async def test_a_frame_nested_too_deeply_is_refused_and_not_logged(
    tmp_path: Path, root_log: _Records, path: str, place: str, depth: int, kind: str
) -> None:
    """The SDK cannot serialise such a frame again, and logged a
    notification it failed on in full."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        response = await http.post(
            path,
            headers=_headers(token),
            content=json.dumps(_deep_frame(place, depth, kind)),
        )
        _protocol_refusal(
            response, request_id=None if place == "cancelled" else 7, field="params"
        )
    assert SUBMITTED not in response.text
    assert SUBMITTED not in root_log.text


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/memory/v2/mcp", "/v1/mcp"])
async def test_a_frame_at_the_depth_limit_reaches_the_sdk_and_is_not_logged(
    tmp_path: Path, root_log: _Records, path: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        for place, status in (("cancelled", 202), ("ping", 200)):
            response = await http.post(
                path,
                headers=_headers(token),
                content=json.dumps(_deep_frame(place, MAX_FRAME_DEPTH, "list")),
            )
            assert response.status_code == status, response.text
    assert SUBMITTED not in root_log.text


@pytest.mark.anyio
@pytest.mark.parametrize(("path", "tool", "extra"), WRITE_TOOLS)
async def test_the_deepest_write_cairn_accepts_is_far_from_the_depth_limit(
    tmp_path: Path, path: str, tool: str, extra: dict[str, str]
) -> None:
    """Metadata at custody's limit commits, one deeper is custody's own
    refusal, and the frame that commits nests 11 deep."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    outcomes = []
    async with serve(instance) as http:
        for depth in (7, 8):
            call = _tool_call(
                tool,
                {
                    "scope": SCOPE,
                    "classification": "internal",
                    "facts": [{"body": "The kiln is booked for Friday."}],
                    "metadata": {"extra": _nested(depth, "list")},
                    "idempotency_key": str(uuid4()),
                    **extra,
                },
            )
            response = await http.post(
                path, headers=_headers(token), content=json.dumps(call)
            )
            text = response.json()["result"]["content"][0]["text"]
            document = json.loads(text)
            outcomes.append(document.get("outcome") or document["failure"]["code"])
            if depth == 7:
                assert _nests_beyond(call, 10) and not _nests_beyond(call, 11)
    assert outcomes == ["committed", "invalid_request"]


def test_the_depth_limit_is_half_what_the_sdk_can_serialise() -> None:
    """The measurement ``MAX_FRAME_DEPTH`` rests on, made the way the SDK's
    session does it. An SDK or Pydantic update that lowers it fails here."""

    def serialises(depth: int) -> bool:
        message = JSONRPCMessage.model_validate(_deep_frame("cancelled", depth, "list"))
        try:
            message.root.model_dump(by_alias=True, mode="json", exclude_none=True)
        except ValueError:
            return False
        return True

    assert serialises(2 * MAX_FRAME_DEPTH)
    assert not serialises(2 * MAX_FRAME_DEPTH + 1)


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/memory/v2/mcp", "/v1/mcp"])
@pytest.mark.parametrize(
    "member",
    [
        pytest.param({"error": {"code": 1, "message": SUBMITTED}}, id="error"),
        pytest.param({"error": SUBMITTED}, id="malformed-error"),
        pytest.param({"result": {"text": SUBMITTED}}, id="result"),
        pytest.param({"result": None}, id="null-result"),
    ],
)
@pytest.mark.parametrize(
    ("call", "echoed"),
    [
        pytest.param({"id": 7, "method": "ping"}, 7, id="request"),
        pytest.param(
            {"id": 1.0, "method": "notifications/initialized"}, None, id="notification"
        ),
    ],
)
async def test_a_call_that_is_also_an_answer_is_refused_and_not_logged(
    tmp_path: Path,
    root_log: _Records,
    path: str,
    member: dict[str, Any],
    call: dict[str, Any],
    echoed: int | None,
) -> None:
    """Cairn read it as the call; the SDK read it as an error, answered 202
    and logged its text."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        response = await http.post(
            path,
            headers=_headers(token),
            content=json.dumps({"jsonrpc": "2.0", **call, **member}),
        )
        _protocol_refusal(response, request_id=echoed, field="body")
    assert SUBMITTED not in response.text
    assert SUBMITTED not in root_log.text


def test_a_frame_as_deep_as_the_parser_admits_is_refused_without_recursion() -> None:
    with pytest.raises(WireRejection) as caught:
        screen_frame(_deep_frame("cancelled", 100_000, "list"))
    assert caught.value.field_path == "params"


def test_a_refused_frame_is_not_kept_by_the_exception() -> None:
    call: dict[str, object] = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    for frame in (
        {**call, "id": [SUBMITTED]},
        {**call, "params": {"_meta": SUBMITTED}},
    ):
        with pytest.raises(WireRejection) as caught:
            screen_frame(frame)
        assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    [
        "/memory/v2/recall/",
        "/memory/v2/remember/",
        "/memory/v2/mcp/",
        "/v1/ingest/",
        "/v1/retrieve/",
    ],
)
async def test_a_trailing_slash_is_an_unknown_path(tmp_path: Path, path: str) -> None:
    """The router's redirect sent the caller to whatever host it had named,
    before authentication."""
    instance = Instance(tmp_path)
    async with serve(instance) as http:
        unknown = await http.post("/memory/v2/missing", json={})
        response = await http.post(path, headers={"Host": "elsewhere.example"}, json={})
        operational = await http.get(
            "/health/live/", headers={"Host": "elsewhere.example"}
        )
    assert response.status_code == unknown.status_code == 404
    assert "location" not in response.headers
    refused, expected = response.json()["failure"], unknown.json()["failure"]
    del refused["correlation_id"], expected["correlation_id"]
    assert refused == expected
    assert operational.status_code == 404
    assert "location" not in operational.headers


PING = {"jsonrpc": "2.0", "id": 7, "method": "ping"}


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/memory/v2/mcp", "/v1/mcp"])
@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("Accept", None),
        ("Accept", "text/html"),
        ("Accept", "*/*"),
        ("Accept", "text/event-stream"),
        ("MCP-Protocol-Version", "submitted-value"),
        ("MCP-Protocol-Version", ""),
    ],
)
async def test_a_header_the_sdk_would_refuse_is_refused_as_a_cairn_failure(
    tmp_path: Path, path: str, header: str, value: str | None
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        # The client library adds an Accept of its own when none is given.
        request = http.build_request("POST", path, headers=_headers(token), json=PING)
        request.headers.pop(header, None)
        if value is not None:
            request.headers[header] = value
        response = await http.send(request)
    _protocol_refusal(response, request_id=7, field=header)
    assert response.json()["error"]["code"] == -32600
    assert "submitted-value" not in response.text


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/memory/v2/mcp", "/v1/mcp"])
@pytest.mark.parametrize(
    ("method", "extra"),
    [
        ("ping", {}),
        ("ping", {"Accept": "application/json, text/event-stream"}),
        ("ping", {"Accept": "text/event-stream, application/json;q=0.9"}),
        ("ping", {"MCP-Protocol-Version": "2024-11-05"}),
        ("ping", {"MCP-Protocol-Version": "2025-11-25"}),
        # The handshake names its revision in the body; the header is not read.
        ("initialize", {"MCP-Protocol-Version": "submitted-value"}),
    ],
)
async def test_every_header_the_sdk_serves_is_still_served(
    tmp_path: Path, path: str, method: str, extra: dict[str, str]
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    frame: dict[str, Any] = {**PING, "method": method}
    if method == "initialize":
        frame["params"] = {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        }
    async with serve(instance) as http:
        response = await http.post(path, headers=_headers(token, **extra), json=frame)
    assert response.status_code == 200, response.text
    assert "result" in response.json()


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_suggest_takes_exactly_one_input_and_its_description_says_so(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    base = {"scope": SCOPE, "expected_instance_id": str(instance.config.instance_id)}
    observation = {"observation": "The kiln is booked for Friday."}
    identity = {"fact_ids": [str(uuid4())]}
    async with serve(instance) as http:
        api = Api(http, token, transport)
        for refused in ({}, {**observation, **identity}):
            answer = await api.call("suggest", {**base, **refused})
            assert answer["failure"]["detail"] == {
                "field_path": "body",
                "rule": "invalid_value",
            }
        accepted = await api.call("suggest", {**base, **observation})
        assert "items" in accepted, accepted
    described = build_memory_tool(BY_TOOL["suggest"]).description
    assert described is not None
    assert "send either observation" in described
    assert "never both and never neither" in described
