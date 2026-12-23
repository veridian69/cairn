"""The PostgreSQL index's production embedder (design note 2, Part I; PR 6.1).

Every provider is a local stub: an in-process transport, or a loopback server
where the proxy and the transports' logging need a real socket. The standard
is accidents and ordinary faults, not an adversary.
"""

import array
import asyncio
import base64
import contextlib
import errno
import gzip
import json
import logging
import math
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
import tracemalloc
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock
from uuid import UUID

import httpcore2
import httpx2
import openai._base_client as openai_base_client
import pytest
from httpcore2._backends.sync import SyncStream
from openai import AsyncOpenAI, OpenAI
from support.tls_server import tls_server

import cairn.projection.embedding as embedding_module
import cairn.projection.fact_vectors as fact_vectors_module
from cairn.projection.embedding import (
    EMBEDDING_CANARIES,
    CompatibleEmbedding,
    EmbeddingError,
    Forbidden,
    OpenAIEmbedding,
    open_openai_embedding,
    provider_token,
    run_embedding,
)
from cairn.projection.fact_vectors import FactRepresentation
from cairn.projection.models import (
    EMBEDDING_MODEL,
    EMBEDDING_SPACE,
    TEST_EMBEDDING_SPACE,
    resolve_embedding_recipe,
)
from cairn.projection.pg_index import QUERY_WORKERS, offline_index
from cairn.projection.semantic_evidence import (
    local_body_fingerprint,
    local_representation_sha256,
)
from cairn.runtime.config import CairnConfig
from cairn.runtime.logging import configure_logging

AMBIENT = (
    "OPENAI_BASE_URL",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT_ID",
    "OPENAI_ADMIN_KEY",
    "OPENAI_CUSTOM_HEADERS",
)
STUB_A = "https://stub-a.invalid/v1"
STUB_B = "https://stub-b.invalid/v1"
KEY = "sk-synthetic-canary-key-6d1f"
CANARY = "provider-canary-93c1e"
LOADED_PASSWORD = b"synthetic-loaded-store-password"
COMPONENT = 0.7109375  # exact in float32
CAP = 4 * 1024 * 1024  # pinned here, not read from the implementation
# Read at call time by the SDK, httpx2 or httpcore2.
AMBIENT_READS = ("SSL_CERT_FILE", "SSL_CERT_DIR", "REQUEST_METHOD")


@pytest.fixture(autouse=True)
def _closed_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if (
            name.lower().endswith("_proxy")
            or name.startswith("OPENAI_")
            or name in AMBIENT_READS
        ):
            monkeypatch.delenv(name)


def _vector(seed: int, size: int = 1536) -> list[float]:
    return [COMPONENT if i == 0 else ((i + seed) % 97 + 1) / 128 for i in range(size)]


def _base64(values: list[float]) -> str:
    return base64.b64encode(array.array("f", values).tobytes()).decode()


def _document(items: list[dict[str, Any]]) -> dict[str, Any]:
    usage = {"prompt_tokens": 1, "total_tokens": 1}
    return {"object": "list", "model": EMBEDDING_MODEL, "data": items, "usage": usage}


def _answer(texts: list[str]) -> dict[str, Any]:
    return _document(
        [
            {"object": "embedding", "index": i, "embedding": _base64(_vector(i))}
            for i in range(len(texts))
        ]
    )


def _respond(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json=_answer(json.loads(request.content)["input"]))


class Stub:
    """An in-process provider that records what reaches it."""

    def __init__(
        self, answer: Callable[[httpx2.Request], httpx2.Response] = _respond
    ) -> None:
        self.answer = answer
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.answer(request)


class _Wire(httpx2.SyncByteStream):
    """A body as a socket delivers it, in fragments read only on demand."""

    def __init__(self, body: bytes, fragment: int = 65536) -> None:
        self.body, self.fragment, self.pulled = body, fragment, 0

    def __iter__(self) -> Iterator[bytes]:
        for start in range(0, len(self.body), self.fragment):
            self.pulled += 1
            yield self.body[start : start + self.fragment]


@pytest.fixture
def build(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., OpenAIEmbedding]]:
    made: list[OpenAIEmbedding] = []

    def construct(
        stub: Stub | None, *, base_url: str | None = STUB_A
    ) -> OpenAIEmbedding:
        if stub is not None:
            monkeypatch.setattr(
                embedding_module, "_transport", lambda: httpx2.MockTransport(stub)
            )
        embedding = (
            open_openai_embedding(KEY)
            if base_url is None
            else OpenAIEmbedding(KEY, base_url=base_url)
        )
        made.append(embedding)
        return embedding

    yield construct
    for embedding in made:
        embedding.close()


def _query(embedding: OpenAIEmbedding, text: str = "query") -> list[list[float]]:
    return run_embedding(embedding.query.create_batch([text]))


def _project(embedding: OpenAIEmbedding, texts: list[str]) -> list[list[float]]:
    return run_embedding(embedding.projection.create_batch(texts))


def _code(error: pytest.ExceptionInfo[EmbeddingError]) -> str:
    return error.value.code


# The protocol, the batch call and the strict response check.


class _ReferenceEmbedder:
    """The plain SDK call the projection embedder must match: one
    ``embeddings.create`` with the model and the texts, each vector cut to
    its leading dimensions. It is what graphiti-core's ``OpenAIEmbedder``
    did, kept here as the comparator after Graphiti's removal (v3.0.0)."""

    def __init__(self, client: AsyncOpenAI) -> None:
        self.client = client
        self.config = SimpleNamespace(
            embedding_model=EMBEDDING_MODEL, embedding_dim=1024
        )

    async def create_batch(self, input_data_list: list[str]) -> list[list[float]]:
        result = await self.client.embeddings.create(
            input=input_data_list, model=self.config.embedding_model
        )
        dimension = self.config.embedding_dim
        return [embedding.embedding[:dimension] for embedding in result.data]


def test_reference_parity_of_metadata_request_body_and_floats(
    build: Callable[..., OpenAIEmbedding],
) -> None:
    texts = ["first text", "second\ntext"]
    ours_stub, reference_stub = Stub(), Stub()
    ours = build(ours_stub)
    reference = _ReferenceEmbedder(
        AsyncOpenAI(
            api_key=KEY,
            base_url=STUB_A,
            http_client=httpx2.AsyncClient(
                transport=httpx2.MockTransport(reference_stub)
            ),
        ),
    )
    # Typed without a cast on purpose: mypy checks both call sites.
    assert (
        FactRepresentation(ours.projection).metadata()
        == FactRepresentation(reference).metadata()
    )

    async def reference_call() -> list[list[float]]:
        try:
            return await reference.create_batch(texts)
        finally:
            await reference.client.close()

    assert _project(ours, texts) == asyncio.run(reference_call())
    assert ours_stub.requests[0].content == reference_stub.requests[0].content
    assert json.loads(ours_stub.requests[0].content) == {
        "model": EMBEDDING_MODEL,
        "input": texts,
        "encoding_format": "base64",
    }


def _items() -> list[dict[str, Any]]:
    return [
        {"object": "embedding", "index": i, "embedding": _vector(i, 1024)}
        for i in range(2)
    ]


def _with(change: Callable[[list[dict[str, Any]]], object]) -> Callable[[], Any]:
    def document() -> Any:
        items = _items()
        change(items)
        return _document(items)

    return document


MALFORMED: dict[str, Callable[[], Any]] = {
    "reordered": lambda: _document(_items()[::-1]),
    "short": lambda: _document(_items()[:1]),
    "duplicated": lambda: _document([_items()[0], _items()[0]]),
    "index-false": _with(lambda items: items[0].update(index=False)),
    "index-true": _with(lambda items: items[1].update(index=True)),
    "index-string": _with(lambda items: items[0].update(index="0")),
    "index-missing": _with(lambda items: items[0].pop("index")),
    "data-object": lambda: {**_document(_items()), "data": {"0": _items()[0]}},
    "embedding-missing": _with(lambda items: items[1].pop("embedding")),
    "embedding-number": _with(lambda items: items[1].update(embedding=5)),
    "string-component": _with(lambda items: items[1]["embedding"].__setitem__(7, "1")),
    "nan": _with(lambda items: items[1]["embedding"].__setitem__(7, math.nan)),
    "other-model": lambda: {**_document(_items()), "model": "text-embedding-3-large"},
    "model-missing": lambda: {
        k: v for k, v in _document(_items()).items() if k != "model"
    },
    "base64-short": _with(
        lambda items: items[1].update(embedding=_base64(_vector(1, 1023)))
    ),
    "base64-ragged": _with(
        lambda items: items[1].update(embedding=base64.b64encode(b"\0" * 4097).decode())
    ),
}


@pytest.mark.parametrize("name", MALFORMED)
def test_a_malformed_wire_response_binds_nothing(
    build: Callable[..., OpenAIEmbedding], name: str
) -> None:
    raw = json.dumps(MALFORMED[name](), allow_nan=True).encode()
    headers = {"content-type": "application/json"}
    embedding = build(
        Stub(lambda request: httpx2.Response(200, content=raw, headers=headers))
    )
    with pytest.raises(EmbeddingError) as error:
        _project(embedding, ["one", "two"])
    assert _code(error) == "embedding_invalid"


def test_a_boolean_component_arrives_converted_by_the_sdk(
    build: Callable[..., OpenAIEmbedding],
) -> None:
    document = _with(lambda items: items[1]["embedding"].__setitem__(7, True))()
    embedding = build(Stub(lambda request: httpx2.Response(200, json=document)))
    vectors = _project(embedding, ["one", "two"])
    assert vectors[1][7] == 1.0 and type(vectors[1][7]) is float


# The pinned endpoint and the five ambient variables.


@pytest.mark.parametrize(
    ("variable", "value"),
    [(name, CANARY) for name in AMBIENT] + [("OPENAI_ORG_ID", "")],
)
def test_an_ambient_variable_is_refused_before_anything_is_sent(
    build: Callable[..., OpenAIEmbedding],
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    value: str,
) -> None:
    # An empty organisation passes the first check; the SDK still turns it
    # into a header, which the check after construction refuses.
    monkeypatch.setenv(variable, value)
    stub = Stub()
    with pytest.raises(EmbeddingError) as error:
        build(stub)
    assert str(error.value) == f"embedding_environment_refused: {variable}"
    assert stub.requests == []


def test_variables_set_after_construction_reach_no_request(
    build: Callable[..., OpenAIEmbedding], monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = Stub()
    embedding = build(stub)
    for name in AMBIENT:
        monkeypatch.setenv(name, STUB_B if name == "OPENAI_BASE_URL" else CANARY)
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", f"X-Canary: {CANARY}")
    _query(embedding)
    _project(embedding, ["fact"])
    assert [str(r.url) for r in stub.requests] == [f"{STUB_A}/embeddings"] * 2
    for request in stub.requests:
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert CANARY not in str(request.headers)


def test_the_factory_pins_the_endpoint_and_one_attempt_per_call(
    build: Callable[..., OpenAIEmbedding],
) -> None:
    embedding = build(None, base_url=None)
    for embedder, read in ((embedding.query, 3.0), (embedding.projection, 10.0)):
        client = embedder._client
        assert str(client.base_url) == "https://api.openai.com/v1/"
        assert client.max_retries == 0
        assert client._client.follow_redirects is False
        assert client._client._mounts == {}
        assert isinstance(client.timeout, httpx2.Timeout)
        assert client.timeout.read == read


def test_the_key_never_reaches_the_environment(
    build: Callable[..., OpenAIEmbedding],
) -> None:
    before = dict(os.environ)
    build(None, base_url=None)
    assert dict(os.environ) == before


def test_the_embedding_spaces_are_the_pinned_constants() -> None:
    assert (
        EMBEDDING_SPACE == "cairn.embedding-space/openai/text-embedding-3-small/1024/v1"
    )
    assert TEST_EMBEDDING_SPACE == "cairn.embedding-space/test/v1"
    assert offline_index(Mock(), "production").identity == (
        "cc99acaf79a475f346f475f12c8f8b4437ee475234b913110b30b096f78650da"
    )
    assert offline_index(Mock(), "test").identity == (
        "83bbc461ad124ab5141f2f35b464cdc6da14f1f556f835936116cadcc41623c7"
    )
    assert local_representation_sha256() == (
        "8dc6d82b0e86630b9529e1735ea037d9583f55a99384f5558b49b022cabb1229"
    )
    assert local_body_fingerprint("Cairn legacy parity.") == (
        "6e407a0b2be64e76f5ec9543b74757fe161f42338568d49d7f04b424622b284f"
    )


# Egress: the proxy, trust roots and redirects.


def _listener(records: list[bytes]) -> socket.socket:
    """Records each connection's first bytes, then closes it: a CONNECT line
    from a proxy client, a TLS ClientHello from a direct one."""
    server = socket.create_server(("127.0.0.1", 0))

    def accept() -> None:
        try:
            while True:
                connection, _ = server.accept()
                with connection:
                    records.append(connection.recv(64))
        except OSError:
            return

    threading.Thread(target=accept, daemon=True).start()
    return server


@pytest.mark.parametrize(
    "bypass", [None, ("NO_PROXY", "127.0.0.1"), ("no_proxy", "*")], ids=str
)
@pytest.mark.parametrize(
    "variable",
    [
        "https_proxy",
        "ALL_PROXY",
        "HTTPS_PROXY under an empty https_proxy",
        "Https_Proxy",
        "All_Proxy",
        "https_proxy over a stale HTTPS_PROXY",
        "all_proxy over a stale ALL_PROXY",
    ],
)
def test_https_egress_goes_through_the_proxy_whatever_the_bypass(
    build: Callable[..., OpenAIEmbedding],
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    bypass: tuple[str, str] | None,
) -> None:
    proxied: list[bytes] = []
    direct: list[bytes] = []
    proxy, target = _listener(proxied), _listener(direct)
    port = target.getsockname()[1]
    if variable.startswith("HTTPS_PROXY"):
        variable = "HTTPS_PROXY"
        monkeypatch.setenv("https_proxy", "")
    elif " over a stale " in variable:
        # Both spellings set: the lowercase one is used, as the standard
        # library prefers it; the uppercase one names a port nothing serves.
        variable, stale = variable.split(" over a stale ")
        monkeypatch.setenv(stale, "127.0.0.1:1")
    monkeypatch.setenv(variable, f"127.0.0.1:{proxy.getsockname()[1]}")
    if bypass is not None:
        monkeypatch.setenv(*bypass)
    try:
        embedding = build(None, base_url=f"https://127.0.0.1:{port}/v1")
        with pytest.raises(EmbeddingError) as error:
            _query(embedding)
    finally:
        proxy.close()
        target.close()
    assert _code(error) == "embedding_unavailable"
    assert [record.split(b"\r\n")[0] for record in proxied] == [
        f"CONNECT 127.0.0.1:{port} HTTP/1.1".encode()
    ]
    assert direct == []  # recorded before the listener closes, so before failing


def test_without_an_https_proxy_egress_is_direct(
    build: Callable[..., OpenAIEmbedding], monkeypatch: pytest.MonkeyPatch
) -> None:
    direct: list[bytes] = []
    http_only: list[bytes] = []
    target, proxy = _listener(direct), _listener(http_only)
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.getsockname()[1]}")
    try:
        embedding = build(
            None, base_url=f"https://127.0.0.1:{target.getsockname()[1]}/v1"
        )
        with pytest.raises(EmbeddingError):
            _query(embedding)
    finally:
        proxy.close()
        target.close()
    assert http_only == []
    assert len(direct) == 1 and direct[0].startswith(b"\x16\x03")  # TLS record


def test_the_environment_still_chooses_the_trust_roots(
    build: Callable[..., OpenAIEmbedding],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    # Honoured: a missing SSL_CERT_FILE fails the build.
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    with pytest.raises(EmbeddingError) as error:
        build(None, base_url=None)
    assert _code(error) == "embedding_environment_refused"


def test_a_malformed_proxy_url_is_refused_without_echo(
    build: Callable[..., OpenAIEmbedding], monkeypatch: pytest.MonkeyPatch
) -> None:
    # An unescaped "#" in a password: httpx2's own error quotes part of it.
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pa#secret-part@127.0.0.1:1")
    with pytest.raises(EmbeddingError) as error:
        build(None, base_url=None)
    failure = error.value
    assert failure.args == ("embedding_environment_refused",)
    assert failure.__cause__ is None and failure.__context__ is None


@pytest.mark.parametrize(
    "location",
    [f"{STUB_B}/embeddings", f"{STUB_A}/elsewhere"],
    ids=["cross-origin", "same-origin"],
)
@pytest.mark.parametrize("status", [307, 308])
def test_every_redirect_is_refused(
    build: Callable[..., OpenAIEmbedding], status: int, location: str
) -> None:
    def answer(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) == f"{STUB_A}/embeddings":
            return httpx2.Response(status, headers={"location": location})
        return _respond(request)

    stub = Stub(answer)
    with pytest.raises(EmbeddingError) as error:
        _project(build(stub), ["fact"])
    assert _code(error) == "embedding_unavailable"
    assert [str(r.url) for r in stub.requests] == [f"{STUB_A}/embeddings"]


# One attempt, no cache.


@pytest.mark.parametrize("client", ["query", "projection"])
def test_a_failed_call_is_not_retried_and_nothing_is_cached(
    build: Callable[..., OpenAIEmbedding], client: str
) -> None:
    stub = Stub()
    embedding = build(stub)
    embed = _query if client == "query" else lambda e, t: _project(e, [t])
    assert embed(embedding, "same") == embed(embedding, "same")
    assert len(stub.requests) == 2
    stub.answer = lambda request: httpx2.Response(500, headers={"retry-after": "0"})
    with pytest.raises(EmbeddingError) as error:
        embed(embedding, "same")
    assert _code(error) == "embedding_unavailable"
    assert len(stub.requests) == 3


# The response: size, encoding and the total deadline.


@pytest.mark.parametrize(
    ("status", "size", "expected"),
    [
        (200, CAP, None),
        (200, CAP + 1, "embedding_invalid"),
        (500, CAP, "embedding_unavailable"),
        (500, CAP + 1, "embedding_invalid"),
        (200, CAP + 1 + 5 * 65536, "embedding_invalid"),
    ],
    ids=["at-cap", "over-cap", "error-at-cap", "error-over-cap", "tail-unread"],
)
def test_a_body_over_four_mebibytes_is_refused_unparsed(
    build: Callable[..., OpenAIEmbedding],
    status: int,
    size: int,
    expected: str | None,
) -> None:
    document = json.dumps(_answer(["query"])).encode()
    wire = _Wire(document + b" " * (size - len(document)))
    stub = Stub(lambda request: httpx2.Response(status, stream=wire))
    embedding = build(stub)
    if expected is None:
        assert _query(embedding)[0][0] == COMPONENT
    else:
        with pytest.raises(EmbeddingError) as error:
            _query(embedding)
        assert _code(error) == expected
    assert stub.requests[0].headers["accept-encoding"] == "identity"
    # Reading stops at the fragment that crosses the cap.
    assert wire.pulled <= CAP // 65536 + 1


def test_an_encoded_response_is_refused_unparsed(
    build: Callable[..., OpenAIEmbedding],
) -> None:
    # A valid answer, compressed: accepted, it would decode and succeed.
    body = gzip.compress(json.dumps(_answer(["fact"])).encode())
    headers = {"content-encoding": "gzip"}
    stub = Stub(
        lambda request: httpx2.Response(200, headers=headers, stream=_Wire(body))
    )
    with pytest.raises(EmbeddingError) as error:
        _project(build(stub), ["fact"])
    assert _code(error) == "embedding_invalid"


@pytest.mark.parametrize("refused", ["encoded", "over-cap"])
@pytest.mark.parametrize(
    ("status", "fault"),
    [(200, None), (413, "content"), (429, "unreachable"), (500, None)],
)
def test_a_refused_body_keeps_what_the_status_said(
    build: Callable[..., OpenAIEmbedding],
    refused: str,
    status: int,
    fault: str | None,
) -> None:
    """A refusal of one fact must not count as a failure of the provider."""
    encoded = refused == "encoded"
    headers = {"content-encoding": "gzip"} if encoded else {}
    body = gzip.compress(b"{}") if encoded else b" " * (CAP + 1)
    stub = Stub(
        lambda request: httpx2.Response(status, headers=headers, stream=_Wire(body))
    )
    with pytest.raises(EmbeddingError) as error:
        _project(build(stub), ["fact"])
    assert (_code(error), error.value.fault) == ("embedding_invalid", fault)


def test_one_byte_fragments_are_joined_into_one_block() -> None:
    # tracemalloc fails this if the fragments reach httpx2, which keeps each
    # until it joins them (about 40 bytes apiece), or if the wrapper keeps them.
    size = 256 * 1024
    tracemalloc.start()
    try:
        stream = embedding_module._CappedStream(_Wire(b"x" * size, 1), math.inf)
        blocks = list(stream)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert [len(block) for block in blocks] == [size]
    assert peak < 4 * size


@pytest.mark.parametrize("stall", ["headers", "trickle", "late-end"])
def test_the_total_deadline_ends_a_slow_response(
    build: Callable[..., OpenAIEmbedding], monkeypatch: pytest.MonkeyPatch, stall: str
) -> None:
    # A clock that advances one second per reading: the stub's own reading
    # and each fragment move time on, with no sleep.
    now = [0.0]

    def monotonic() -> float:
        now[0] += 1.0
        return now[0]

    class Late(_Wire):
        def __iter__(self) -> Iterator[bytes]:
            yield from super().__iter__()
            now[0] += embedding_module.QUERY_SECONDS  # the end comes late

    document = json.dumps(_answer(["query"])).encode()
    wire = Late(document) if stall == "late-end" else _Wire(b" " * 50, fragment=1)

    def answer(request: httpx2.Request) -> httpx2.Response:
        if stall == "headers":
            now[0] += embedding_module.QUERY_SECONDS
        return httpx2.Response(200, stream=wire)

    monkeypatch.setattr(embedding_module, "time", SimpleNamespace(monotonic=monotonic))
    with pytest.raises(EmbeddingError) as error:
        _query(build(Stub(answer)))
    assert _code(error) == "embedding_unavailable"
    assert wire.pulled <= {"headers": 0, "trickle": 3, "late-end": 1}[stall]


# The SDK's platform probe never runs.


def test_the_platform_probe_never_runs(
    build: Callable[..., OpenAIEmbedding], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Recorded, not raised: get_platform() would swallow an exception and
    # answer "Unknown". The architecture lookup stays allowed.
    calls: list[str] = []
    real = openai_base_client.get_platform
    # A cached header from an earlier client would hide a probe.
    cast(Any, openai_base_client.platform_headers).cache_clear()

    def get_platform() -> Any:
        calls.append("get_platform")
        return real()

    def spawn(*_args: object, **_kwargs: object) -> Any:
        calls.append("subprocess")
        raise OSError("no process in this test")

    monkeypatch.setattr(openai_base_client, "get_platform", get_platform)
    monkeypatch.setattr(subprocess, "check_output", spawn)
    stub = Stub()
    embedding = build(stub, base_url=None)
    _project(embedding, ["fact"])
    _query(embedding)
    assert calls == []
    assert {r.headers["x-stainless-os"] for r in stub.requests} == {"Unknown"}


@pytest.mark.parametrize("state", ["missing", "already-set"])
def test_an_sdk_without_an_unset_platform_is_refused(
    build: Callable[..., OpenAIEmbedding], monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    class ChangedSDK(OpenAI):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            if state == "missing":
                del self._platform
            else:
                self._platform = "Linux"

    monkeypatch.setattr(embedding_module, "OpenAI", ChangedSDK)
    with pytest.raises(EmbeddingError) as error:
        build(Stub(), base_url=None)
    assert _code(error) == "embedding_sdk_incompatible"


def test_close_closes_both_clients(build: Callable[..., OpenAIEmbedding]) -> None:
    embedding = build(Stub())
    _query(embedding)
    embedding.close()
    assert embedding.query._client.is_closed()
    assert embedding.projection._client.is_closed()


# No provider-controlled data, text, vector or key in logs or errors.


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _reflecting_provider() -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler contract
            length = int(self.headers["Content-Length"])
            texts = json.loads(self.rfile.read(length))["input"]
            failing = texts == ["fail"]
            body = json.dumps(
                {"error": {"message": CANARY}} if failing else _answer(texts)
            ).encode()
            self.send_response(400 if failing else 200, f"Reason {CANARY}")
            self.send_header("x-request-id", CANARY)
            self.send_header("x-other", CANARY)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@contextlib.contextmanager
def _root_at_debug(*, configured: bool) -> Iterator[tuple[_Capture, StringIO]]:
    """Root and the dependency namespaces at DEBUG, captured at the root.
    Unconfigured, the namespaces start as a fresh process has them."""
    names = ("", "openai", "httpx2", "httpcore2", "asyncio")
    loggers = [logging.getLogger(name) for name in names]
    saved = [(lg.handlers[:], lg.level, lg.propagate) for lg in loggers]
    capture, safe = _Capture(), StringIO()
    try:
        for lg in loggers[1:]:
            lg.handlers, lg.propagate = [], True
        if configured:
            configure_logging(safe)
        for lg in loggers:
            lg.setLevel(logging.DEBUG)
        loggers[0].addHandler(capture)
        logging.getLogger("cairn.test.control").debug("control")
        yield capture, safe
    finally:
        for lg, (handlers, level, propagate) in zip(loggers, saved, strict=True):
            lg.handlers, lg.propagate = handlers, propagate
            lg.setLevel(level)


def _leaks(capture: _Capture, *secrets: str) -> list[str]:
    rendered = [logging.Formatter().format(r) for r in capture.records]
    return [line for line in rendered for secret in secrets if secret in line]


@pytest.mark.parametrize("configured", [True, False], ids=["configured", "bare"])
def test_logs_and_errors_carry_no_provider_data_text_vector_or_key(
    build: Callable[..., OpenAIEmbedding], configured: bool
) -> None:
    # A real socket, so httpcore2 traces headers and httpx2 logs the reason.
    # Bare: configure_logging has not run; the embedder contains them itself.
    server = _reflecting_provider()
    try:
        with _root_at_debug(configured=configured) as (capture, safe):
            url = f"http://127.0.0.1:{server.server_port}/v1"
            embedding = build(None, base_url=url)
            vectors = _project(embedding, ["text-canary"])
            with pytest.raises(EmbeddingError) as error:
                _query(embedding, "fail")
    finally:
        server.shutdown()
        server.server_close()

    assert vectors[0][0] == COMPONENT
    failure = error.value
    secrets = (CANARY, KEY, "text-canary", repr(COMPONENT))
    assert _leaks(capture, *secrets) == []
    surfaces = [safe.getvalue(), str(failure), repr(failure.args)]
    assert [s for s in surfaces for secret in secrets if secret in s] == []
    names = [r.name for r in capture.records]
    assert "cairn.test.control" in names
    assert [
        n for n in names if n.split(".")[0] in {"openai", "httpx2", "httpcore2"}
    ] == []
    assert failure.args == ("embedding_unavailable",)
    assert failure.__cause__ is None and failure.__context__ is None


@pytest.mark.parametrize("suffix", [" ", "\n", "\r"], ids=["space", "newline", "cr"])
def test_a_key_with_whitespace_is_refused_unechoed(
    build: Callable[..., OpenAIEmbedding],
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    # A key file's trailing newline, say. Refused, it builds no header.
    monkeypatch.setattr(
        embedding_module, "_transport", lambda: httpx2.MockTransport(Stub())
    )
    with _root_at_debug(configured=False) as (capture, _):
        with pytest.raises(EmbeddingError) as error:
            OpenAIEmbedding(KEY + suffix, base_url=STUB_A)
    assert error.value.args == ("embedding_key_refused",)
    assert error.value.__context__ is None
    assert _leaks(capture, KEY) == []


def test_the_driver_keeps_asyncio_debug_off(
    build: Callable[..., OpenAIEmbedding], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Debug mode logs a slow step's finished task, vectors included; the
    # environment would switch it on for a plain asyncio.run.
    monkeypatch.setenv("PYTHONASYNCIODEBUG", "1")

    def slow(request: httpx2.Request) -> httpx2.Response:
        time.sleep(0.15)  # one step longer than slow_callback_duration
        return _respond(request)

    embedding = build(Stub(slow))
    with _root_at_debug(configured=True) as (capture, _):
        assert _query(embedding)[0][0] == COMPONENT
    assert _leaks(capture, repr(COMPONENT)) == []


_Reply = tuple[int, dict[str, str], bytes]


@contextlib.contextmanager
def _compatible_server(
    respond: Callable[[list[str]], _Reply],
    *,
    tls: ssl.SSLContext | None = None,
) -> Iterator[tuple[str, list[tuple[str, dict[str, str], dict[str, Any]]]]]:
    requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler contract
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            headers_in = {key.lower(): value for key, value in self.headers.items()}
            requests.append((self.path, headers_in, body))
            status, headers, data = respond(body["input"])
            self.send_response(status, CANARY)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(data)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        scheme = "http"
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            scheme = "https"
        worker = threading.Thread(
            target=lambda: server.serve_forever(poll_interval=0.01), daemon=True
        )
        worker.start()
        try:
            yield f"{scheme}://127.0.0.1:{server.server_port}/route/v1", requests
        finally:
            server.shutdown()
            worker.join()


@contextlib.contextmanager
def _compatible_embedding(
    url: str, credentials: Path, **changes: object
) -> Iterator[CompatibleEmbedding]:
    config = CairnConfig.model_validate(
        {
            "schema_version": "cairn.config/v1",
            "instance_id": UUID("11111111-1111-4111-8111-111111111111"),
            "mode": "production",
            "http": {"host": "127.0.0.1", "port": 8000},
            "paths": {"data": credentials, "credentials": credentials},
            "store": {
                "host": "127.0.0.1",
                "port": 5432,
                "database": "test_catalogue",
                "user": "test_app",
                "password_file": credentials / "store",
                "sslmode": "disable",
            },
            "semantic": {
                "enabled": True,
                "base_url": url,
                "model": "site-model",
                "model_revision": "fixed-revision",
                "native_dimension": 8,
                "dimension": 8,
                "retrieve_similarity_floor": 0.60,
                **changes,
            },
        }
    )
    assert config.semantic is not None
    embedding = CompatibleEmbedding(
        resolve_embedding_recipe(config),
        config.semantic,
        credentials,
        forbidden=lambda: Forbidden(
            credentials, (config.store.password_file,), (LOADED_PASSWORD,)
        ),
    )
    try:
        yield embedding
    finally:
        embedding.close()


def _compatible_reply(
    inputs: list[str], *, width: int = 8, model: str = "site-model"
) -> _Reply:
    data = [
        {"index": i, "embedding": [float(i + 3), 4.0, *([0.0] * (width - 2))]}
        for i in reversed(range(len(inputs)))
    ]
    return 200, {}, json.dumps({"model": model, "data": data}).encode()


def test_compatible_wire_roles_batching_and_reordered_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "disabled-keylog"))
    with (
        _compatible_server(_compatible_reply) as (url, requests),
        _compatible_embedding(
            url,
            tmp_path,
            query_prefix="q: ",
            document_prefix=" d: ",
            max_input_bytes=520,
            max_batch_bytes=520,
            max_batch_texts=2,
        ) as embedding,
    ):
        query = run_embedding(embedding.query.create_batch(["é", "ask"]))
        assert query[0] == pytest.approx([0.6, 0.8, *([0.0] * 6)])
        assert query[1] == pytest.approx([math.sqrt(0.5), math.sqrt(0.5), *([0.0] * 6)])
        docs = ["é" * 250, "x" * 13, "x" * 13, "end"]
        run_embedding(embedding.projection.create_batch(docs))
        canaries = embedding.canary_vectors()
    assert canaries is not None
    assert len(canaries.query) == len(canaries.document) == len(EMBEDDING_CANARIES)
    assert [path for path, _, _ in requests] == ["/route/v1/embeddings"] * 12
    # The canaries go one text per request whatever the batch limits, the
    # query side first, each side with its own prefix.
    assert [body for _, _, body in requests] == [
        {"model": "site-model", "input": ["q: é", "q: ask"]},
        {"model": "site-model", "input": [" d: " + docs[0]]},
        {"model": "site-model", "input": [" d: " + docs[1], " d: " + docs[2]]},
        {"model": "site-model", "input": [" d: end"]},
        *({"model": "site-model", "input": ["q: " + t]} for t in EMBEDDING_CANARIES),
        *({"model": "site-model", "input": [" d: " + t]} for t in EMBEDDING_CANARIES),
    ]
    assert all(headers["accept-encoding"] == "identity" for _, headers, _ in requests)
    assert all("authorization" not in headers for _, headers, _ in requests)
    assert not (tmp_path / "disabled-keylog").exists()


def test_the_canaries_fit_any_configured_prefix_and_input_limit() -> None:
    """At most 256 UTF-8 bytes each, distinct, and none site-specific: the
    longest prefix (256 bytes) and the smallest input limit (512) admit
    every one."""
    assert len(EMBEDDING_CANARIES) == len(set(EMBEDDING_CANARIES)) == 4
    assert all(1 <= len(text.encode("utf-8")) <= 256 for text in EMBEDDING_CANARIES)
    assert EMBEDDING_CANARIES[0] == "Cairn embedding probe."


def test_equal_prefixes_embed_the_canaries_once_for_both_sides(
    tmp_path: Path,
) -> None:
    with (
        _compatible_server(_compatible_reply) as (url, requests),
        _compatible_embedding(
            url, tmp_path, query_prefix="p: ", document_prefix="p: "
        ) as embedding,
    ):
        canaries = embedding.canary_vectors()
    assert canaries is not None
    assert canaries.document == canaries.query
    assert canaries.query[0] == pytest.approx([0.6, 0.8, *([0.0] * 6)])
    assert [body["input"] for _, _, body in requests] == [
        ["p: " + text] for text in EMBEDDING_CANARIES
    ]


def test_canaries_stop_between_requests_and_raise_the_provider_code(
    tmp_path: Path,
) -> None:
    calls = 0

    def stopping() -> bool:
        return calls >= 2

    def reply(inputs: list[str]) -> _Reply:
        nonlocal calls
        calls += 1
        return _compatible_reply(inputs)

    with (
        _compatible_server(reply) as (url, requests),
        _compatible_embedding(url, tmp_path, document_prefix="d: ") as embedding,
    ):
        assert embedding.canary_vectors(pause=stopping) is None
        assert len(requests) == 2
    with (
        _compatible_server(lambda _: (503, {}, b"")) as (url, requests),
        _compatible_embedding(url, tmp_path) as embedding,
        pytest.raises(EmbeddingError, match="^embedding_unavailable$"),
    ):
        embedding.canary_vectors()
    assert len(requests) == 1


@pytest.mark.parametrize("prefixes", ["distinct", "equal"])
def test_each_canary_round_starts_one_request_later(
    tmp_path: Path, prefixes: str
) -> None:
    """Consecutive rounds send the same requests in an order rotated by one,
    so each request's place, and with it its parity, changes; the vectors
    come back by canary whatever the order."""
    document = "d: " if prefixes == "distinct" else "q: "
    with (
        _compatible_server(_compatible_reply) as (url, requests),
        _compatible_embedding(
            url, tmp_path, query_prefix="q: ", document_prefix=document
        ) as embedding,
    ):
        first = embedding.canary_vectors()
        second = embedding.canary_vectors()
    assert first == second
    cycle = [["q: " + text] for text in EMBEDDING_CANARIES]
    if prefixes == "distinct":
        cycle += [["d: " + text] for text in EMBEDDING_CANARIES]
    sent = [body["input"] for _, _, body in requests]
    assert sent == cycle + cycle[1:] + cycle[:1]


@pytest.mark.parametrize("inputs", [[], [""], ["é" * 260], ["\ud800"]])
def test_compatible_rejects_bad_inputs_before_a_call(
    tmp_path: Path, inputs: list[str]
) -> None:
    with (
        _compatible_server(_compatible_reply) as (url, requests),
        _compatible_embedding(
            url, tmp_path, query_prefix="q: ", max_input_bytes=520
        ) as embedding,
        pytest.raises(EmbeddingError, match="^embedding_input_refused$"),
    ):
        run_embedding(embedding.query.create_batch(inputs))
    assert not requests


def test_compatible_native_width_limits_the_batch_and_leading_rules(
    tmp_path: Path,
) -> None:
    width = 16000
    with (
        _compatible_server(lambda inputs: _compatible_reply(inputs, width=width)) as (
            url,
            requests,
        ),
        _compatible_embedding(
            url,
            tmp_path,
            native_dimension=width,
            dimension_mode="leading",
        ) as embedding,
    ):
        output = run_embedding(embedding.query.create_batch(["x"] * 9))
    assert [len(body["input"]) for _, _, body in requests] == [8, 1]
    assert len(output) == 9
    assert all(
        len(vector) == 8 and math.hypot(*vector) == pytest.approx(1)
        for vector in output
    )


def _compatible_document(*items: tuple[object, object], **fields: Any) -> bytes:
    return json.dumps(
        {
            "model": fields.pop("model", "site-model"),
            "data": [
                {"index": index, "embedding": embedding} for index, embedding in items
            ],
            **fields,
        }
    ).encode()


_WIRE_VECTOR = [1.0, *([0.0] * 7)]


@pytest.mark.parametrize(
    "body",
    [
        b"not JSON",
        b"\xff",
        b'{"data":[],"data":[]}',
        b'{"data":null,"model":"site-model"}',
        b'{"data":[null],"model":"site-model"}',
        b'{"data":[{"index":0}],"model":"site-model"}',
        b'{"data":[{"index":0,"embedding":[1e999,0,0,0,0,0,0,0]}],"model":"site-model"}',
        _compatible_document((0, _WIRE_VECTOR), model="provider-canary-wrong-name"),
        _compatible_document((0, _WIRE_VECTOR), model=None),
        _compatible_document(),
        _compatible_document((0, _WIRE_VECTOR), (1, _WIRE_VECTOR)),
        _compatible_document((True, _WIRE_VECTOR)),
        _compatible_document((0.0, _WIRE_VECTOR)),
        _compatible_document((-1, _WIRE_VECTOR)),
        _compatible_document((1, _WIRE_VECTOR)),
        _compatible_document((0, _WIRE_VECTOR[:-1])),
        _compatible_document((0, _WIRE_VECTOR + [1])),
        _compatible_document((0, "dense-not-base64")),
        _compatible_document((0, [0] * 8)),
        _compatible_document((0, [True, *(_WIRE_VECTOR[1:])])),
        _compatible_document((0, ["1.0", *(_WIRE_VECTOR[1:])])),
        _compatible_document((0, [float("nan"), *(_WIRE_VECTOR[1:])])),
        _compatible_document((0, [1e40, *(_WIRE_VECTOR[1:])])),
    ],
)
def test_compatible_refuses_bad_wire_vectors(tmp_path: Path, body: bytes) -> None:
    with (
        _compatible_server(lambda _: (200, {}, body)) as (url, requests),
        _compatible_embedding(url, tmp_path) as embedding,
        pytest.raises(EmbeddingError) as raised,
    ):
        run_embedding(embedding.query.create_batch(["query"]))
    assert _code(raised) == "embedding_invalid"
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("changes", "body", "count", "accepted"),
    [
        (
            {"native_dimension": 9, "dimension_mode": "leading"},
            _compatible_document((0, _WIRE_VECTOR + [1e50])),
            1,
            False,
        ),
        (
            {"native_dimension": 9, "dimension_mode": "leading"},
            _compatible_document((0, [0] * 8 + [1])),
            1,
            False,
        ),
        ({}, _compatible_document((0, _WIRE_VECTOR), (0, _WIRE_VECTOR)), 2, False),
        (
            {"response_model": "alias"},
            _compatible_document((0, _WIRE_VECTOR), model="alias"),
            1,
            True,
        ),
        (
            {"response_model": "alias"},
            _compatible_document((0, _WIRE_VECTOR)),
            1,
            False,
        ),
        (
            {"response_model": None},
            _compatible_document((0, _WIRE_VECTOR), model=None),
            1,
            True,
        ),
        (
            {"response_model": None},
            json.dumps({"data": [{"index": 0, "embedding": _WIRE_VECTOR}]}).encode(),
            1,
            True,
        ),
    ],
)
def test_compatible_checks_model_and_full_width(
    tmp_path: Path, changes: dict[str, object], body: bytes, count: int, accepted: bool
) -> None:
    with (
        _compatible_server(lambda _: (200, {}, body)) as (url, _),
        _compatible_embedding(url, tmp_path, **changes) as embedding,
    ):
        if accepted:
            assert (
                run_embedding(embedding.query.create_batch(["query"] * count))
                == [_WIRE_VECTOR] * count
            )
        else:
            with pytest.raises(EmbeddingError, match="^embedding_invalid$"):
                run_embedding(embedding.query.create_batch(["query"] * count))


@pytest.mark.parametrize(
    ("status", "headers", "body", "code"),
    [
        (
            301,
            {"Location": "http://127.0.0.1:1/provider-canary"},
            b"",
            "embedding_unavailable",
        ),
        (403, {"x-request-id": CANARY}, CANARY.encode(), "embedding_key_refused"),
        (200, {}, b"x" * (CAP + 1), "embedding_invalid"),
        (
            200,
            {"Content-Encoding": "gzip"},
            gzip.compress(b"canary"),
            "embedding_invalid",
        ),
    ],
    ids=["redirect", "status", "success-cap", "encoding"],
)
def test_compatible_refuses_the_wire_without_log_or_error_leaks(
    tmp_path: Path, status: int, headers: dict[str, str], body: bytes, code: str
) -> None:
    text = "input-canary-ec44"
    with (
        _root_at_debug(configured=True) as (capture, safe),
        _compatible_server(lambda _: (status, headers, body)) as (url, requests),
        _compatible_embedding(url, tmp_path) as embedding,
        pytest.raises(EmbeddingError) as raised,
    ):
        run_embedding(embedding.query.create_batch([text]))
    assert _code(raised) == code
    assert len(requests) == 1
    assert not _leaks(capture, CANARY, text, url)
    assert all(secret not in safe.getvalue() for secret in (CANARY, text, url))


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "embedding_key_refused"),
        (403, "embedding_key_refused"),
        (503, "embedding_unavailable"),
    ],
)
def test_compatible_classifies_status_without_reading_error_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, code: str
) -> None:
    closed = False

    class ErrorBody(httpx2.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            pytest.fail("the provider's error body was read")

        def close(self) -> None:
            nonlocal closed
            closed = True

    def reply(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            status, headers={"Content-Encoding": "gzip"}, stream=ErrorBody()
        )

    monkeypatch.setattr(
        embedding_module,
        "_http_transport",
        lambda **_: httpx2.MockTransport(reply),
    )
    with (
        _compatible_embedding("http://127.0.0.1:1/v1", tmp_path) as embedding,
        pytest.raises(EmbeddingError, match=f"^{code}$"),
    ):
        run_embedding(embedding.query.create_batch(["query"]))
    assert closed


_UNSERVED = [
    (429, "unreachable"),
    (503, "unreachable"),
    (400, "content"),
    (413, "content"),
    (422, "content"),
    (402, None),
    (404, None),
    (408, None),
    (500, None),
    (502, None),
    (504, None),
    (httpx2.ConnectError("no route"), "unreachable"),
    (httpx2.ConnectTimeout("no answer"), "unreachable"),
    (httpx2.ReadTimeout("too slow"), None),
    (httpx2.RemoteProtocolError("cut off"), None),
]


@pytest.mark.parametrize("route", ["pinned", "compatible"])
@pytest.mark.parametrize(("answer", "fault"), _UNSERVED, ids=lambda value: str(value))
def test_an_unserved_request_says_what_it_means_for_the_next_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[..., OpenAIEmbedding],
    route: str,
    answer: int | Exception,
    fault: str | None,
) -> None:
    """Beside the code, which stays the one it was, as does the text."""

    def reply(_: httpx2.Request) -> httpx2.Response:
        if isinstance(answer, Exception):
            raise answer
        return httpx2.Response(answer, headers={"retry-after": "7"})

    with contextlib.ExitStack() as stack, pytest.raises(EmbeddingError) as error:
        if route == "pinned":
            embedder: Any = build(Stub(reply)).projection
        else:
            monkeypatch.setattr(
                embedding_module,
                "_http_transport",
                lambda **_: httpx2.MockTransport(reply),
            )
            embedder = stack.enter_context(
                _compatible_embedding("http://127.0.0.1:1/v1", tmp_path)
            ).projection
        run_embedding(embedder.create_batch(["fact"]))
    assert error.value.args == ("embedding_unavailable",)
    assert error.value.fault == fault


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_says_nothing_about_the_next_request(
    tmp_path: Path, build: Callable[..., OpenAIEmbedding], status: int
) -> None:
    with pytest.raises(EmbeddingError) as pinned:
        _query(build(Stub(lambda _: httpx2.Response(status))))
    assert (_code(pinned), pinned.value.fault) == ("embedding_unavailable", None)
    with (
        _compatible_server(lambda _: (status, {}, b"")) as (url, _requests),
        _compatible_embedding(url, tmp_path) as embedding,
        pytest.raises(EmbeddingError) as compatible,
    ):
        run_embedding(embedding.query.create_batch(["query"]))
    assert (_code(compatible), compatible.value.fault) == (
        "embedding_key_refused",
        None,
    )


@pytest.fixture
def compatible_tls(tmp_path: Path) -> tuple[ssl.SSLContext, Path]:
    ca, key = (tmp_path / name for name in ("root.pem", "key.pem"))
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=Cairn test",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(ca),
        ],
        check=True,
        capture_output=True,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(ca, key)
    return tls, ca


def test_untrusted_compatible_certificate_is_permanent(
    tmp_path: Path, compatible_tls: tuple[ssl.SSLContext, Path]
) -> None:
    tls, _ = compatible_tls
    with (
        _compatible_server(_compatible_reply, tls=tls) as (url, requests),
        _compatible_embedding(url, tmp_path) as embedding,
        pytest.raises(EmbeddingError, match="^embedding_tls_refused$"),
    ):
        run_embedding(embedding.query.create_batch(["query"]))
    assert not requests


def test_a_refused_certificate_means_no_connection_on_both_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[..., OpenAIEmbedding],
) -> None:
    """Each route keeps its code; delivery reads the same from either."""

    def reply(_: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("handshake") from ssl.SSLCertVerificationError()

    with pytest.raises(EmbeddingError) as pinned:
        _query(build(Stub(reply)))
    monkeypatch.setattr(
        embedding_module,
        "_http_transport",
        lambda **_: httpx2.MockTransport(reply),
    )
    with (
        _compatible_embedding("http://127.0.0.1:1/v1", tmp_path) as embedding,
        pytest.raises(EmbeddingError) as compatible,
    ):
        run_embedding(embedding.query.create_batch(["query"]))
    assert (_code(pinned), pinned.value.fault) == (
        "embedding_unavailable",
        "unreachable",
    )
    assert (_code(compatible), compatible.value.fault) == (
        "embedding_tls_refused",
        "unreachable",
    )


def test_compatible_peer_closing_during_handshake_is_retryable(tmp_path: Path) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)
        port = listener.getsockname()[1]

        def close_on_client_hello() -> None:
            peer, _ = listener.accept()
            with peer, peer.makefile("rb") as hello:
                peer.settimeout(5)
                header = hello.read(5)
                assert header[0] == 22  # TLS handshake record
                assert hello.read(int.from_bytes(header[3:5], "big"))
                peer.shutdown(socket.SHUT_WR)

        thread = threading.Thread(target=close_on_client_hello)
        thread.start()
        try:
            with (
                _compatible_embedding(
                    f"https://127.0.0.1:{port}/v1", tmp_path
                ) as embedding,
                pytest.raises(EmbeddingError, match="^embedding_unavailable$"),
            ):
                run_embedding(embedding.query.create_batch(["query"]))
        finally:
            thread.join()


def test_compatible_tls_and_token_rotation_per_outbound_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    compatible_tls: tuple[ssl.SSLContext, Path],
) -> None:
    tls, ca = compatible_tls
    token = tmp_path / "token"
    token.write_text(KEY + "\n")
    rotated = "synthetic-rotated-token-canary"

    def respond(inputs: list[str]) -> _Reply:
        replacement = token.with_suffix(".next")
        replacement.write_text(rotated)
        replacement.replace(token)
        return _compatible_reply(inputs)

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "disabled-keylog"))
    with (
        _root_at_debug(configured=True) as (capture, safe),
        _compatible_server(respond, tls=tls) as (url, requests),
    ):
        with _compatible_embedding(url, tmp_path) as untrusted:
            with pytest.raises(EmbeddingError, match="^embedding_tls_refused$"):
                run_embedding(untrusted.query.create_batch(["query"]))
        with _compatible_embedding(
            url.replace("127.0.0.1", "localhost"), tmp_path, tls_ca_file=ca.name
        ) as wrong_host:
            with pytest.raises(EmbeddingError, match="^embedding_tls_refused$"):
                run_embedding(wrong_host.query.create_batch(["query"]))
        with _compatible_embedding(
            url,
            tmp_path,
            tls_ca_file=ca.name,
            credential_file=token.name,
            max_batch_texts=1,
        ) as embedding:
            run_embedding(embedding.projection.create_batch(["first", "second"]))
            for invalid in ("", "bad token", "bad\nheader", "é", "x" * 4097):
                token.write_text(invalid)
                with pytest.raises(EmbeddingError, match="^embedding_key_refused$"):
                    run_embedding(embedding.query.create_batch(["query"]))
            token.unlink()
            with pytest.raises(EmbeddingError, match="^embedding_key_refused$"):
                run_embedding(embedding.query.create_batch(["query"]))
    assert [headers["authorization"] for _, headers, _ in requests] == [
        f"Bearer {KEY}",
        f"Bearer {rotated}",
    ]
    assert not _leaks(capture, KEY, rotated, url)
    assert all(value not in safe.getvalue() for value in (KEY, rotated, url))
    assert not (tmp_path / "disabled-keylog").exists()


def test_compatible_rejects_an_invalid_ca_without_echo(tmp_path: Path) -> None:
    (tmp_path / "canary-ca.pem").write_text(CANARY)
    with (
        pytest.raises(EmbeddingError) as raised,
        _compatible_embedding(
            "https://127.0.0.1:1/canary", tmp_path, tls_ca_file="canary-ca.pem"
        ),
    ):
        pytest.fail("invalid CA was accepted")
    assert _code(raised) == "embedding_tls_refused"


def test_compatible_token_follows_only_local_nonlegacy_targets(tmp_path: Path) -> None:
    directory = tmp_path / "credentials"
    directory.mkdir()
    generation = directory / "..rotation"
    generation.mkdir()
    current = directory / "..data"
    current.symlink_to(generation.name, target_is_directory=True)
    token_name = "compatible-token"
    token = directory / token_name
    contents = "synthetic-local-token"
    (generation / "token").write_text(contents + "\n")
    token.symlink_to("..data/token")
    assert provider_token(directory, token_name, Forbidden(directory)) == contents

    token.unlink()
    outside = tmp_path / "outside-token"
    outside.write_text(contents)
    token.symlink_to(outside)
    assert provider_token(directory, token_name, Forbidden(directory)) is None

    token.unlink()
    legacy = directory / "openai-api-key"
    legacy.symlink_to("..data/token")
    token.symlink_to("..data/token")
    assert provider_token(directory, token_name, Forbidden(directory)) is None

    token.unlink()
    token.hardlink_to(generation / "token")
    assert provider_token(directory, token_name, Forbidden(directory)) is None


def test_compatible_file_refusal_closes_a_non_regular_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "token").mkdir()
    real_open = embedding_module._open_resolved_file
    descriptors: list[int] = []

    def capture(directory: Path, relative: Path) -> int:
        descriptor = real_open(directory, relative)
        descriptors.append(descriptor)
        return descriptor

    monkeypatch.setattr(embedding_module, "_open_resolved_file", capture)
    assert provider_token(tmp_path, "token", Forbidden(tmp_path)) is None
    assert len(descriptors) == 1
    with pytest.raises(OSError):
        os.fstat(descriptors[0])


@contextlib.contextmanager
def _key_reader(
    directory: Path, name: str
) -> Iterator[Callable[[], tuple[str | None, int]]]:
    """One client with ``credential_file: name``; each call makes a request
    and gives its refusal and how many requests have arrived. The transport
    is in process, because plain http takes no credential."""
    sent: list[httpx2.Request] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        inputs = json.loads(request.content)["input"]
        return httpx2.Response(200, content=_compatible_reply(inputs)[2])

    with (
        pytest.MonkeyPatch.context() as patch,
        contextlib.ExitStack() as stack,
    ):
        patch.setattr(
            embedding_module,
            "_http_transport",
            lambda **_: httpx2.MockTransport(reply),
        )
        embedding = stack.enter_context(
            _compatible_embedding(
                "https://127.0.0.1:1/v1", directory, credential_file=name
            )
        )

        def read() -> tuple[str | None, int]:
            try:
                run_embedding(embedding.query.create_batch(["query"]))
            except EmbeddingError as error:
                return error.code, len(sent)
            return None, len(sent)

        yield read


@pytest.mark.parametrize("alias", ["named", "symlink", "hardlink", "copy"])
@pytest.mark.parametrize("target", ["admin.token", "bootstrap.json", "store"])
def test_compatible_never_sends_another_secret_as_its_key(
    tmp_path: Path, target: str, alias: str
) -> None:
    """The installer's files and the store password file, refused as the
    descriptor provider refuses them; a key of its own is then sent."""
    secret = tmp_path / target
    secret.write_text("synthetic-other-secret-0123456789\n")
    name = target if alias == "named" else "embedding-key"
    key = tmp_path / name
    if alias == "symlink":
        key.symlink_to(target)
    elif alias == "hardlink":
        os.link(secret, key)
    elif alias == "copy":
        key.write_bytes(secret.read_bytes())
    with _key_reader(tmp_path, name) as read:
        assert read() == ("embedding_key_refused", 0)
        if alias != "named":
            key.unlink()
            key.write_text(KEY + "\n")
            assert read() == (None, 1)


def test_compatible_refuses_the_loaded_password_and_a_cairn_token(
    tmp_path: Path,
) -> None:
    """The password the store login loaded, whatever its file holds now, and
    any Cairn bearer token. A copy of the legacy key stays accepted."""
    key = tmp_path / "embedding-key"
    with _key_reader(tmp_path, key.name) as read:
        key.write_bytes(LOADED_PASSWORD + b"\n")
        assert read() == ("embedding_key_refused", 0)
        key.write_text("cairn1.12345678-1234-4234-8234-123456789abc." + "A" * 43)
        assert read() == ("embedding_key_refused", 0)
        (tmp_path / "openai-api-key").write_text(KEY + "\n")
        key.write_text(KEY + "\n")
        assert read() == (None, 1)


@pytest.mark.parametrize("target", ["openai-api-key", "store", "admin.token"])
@pytest.mark.parametrize(
    "failure", [errno.ELOOP, errno.EACCES, errno.EIO], ids=errno.errorcode.get
)
def test_compatible_refuses_its_key_while_a_secret_cannot_be_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, failure: int
) -> None:
    """Only a path that does not exist holds no secret. A symlink to itself
    fails for any user; the other errors are simulated at ``stat``."""
    (tmp_path / "embedding-key").write_text(KEY + "\n")
    secret = tmp_path / target
    with _key_reader(tmp_path, "embedding-key") as read:
        assert read() == (None, 1)
        if failure == errno.ELOOP:
            secret.symlink_to(target)
        else:
            secret.write_text("synthetic-other-secret-0123456789\n")
            real = Path.stat

            def failing(path: Path, **options: Any) -> os.stat_result:
                if path == secret:
                    raise OSError(failure, os.strerror(failure))
                return real(path, **options)

            monkeypatch.setattr(Path, "stat", failing)
        assert read() == ("embedding_key_refused", 1)
        monkeypatch.undo()
        secret.unlink()
        assert read() == (None, 2)


@pytest.mark.parametrize("call", ["open", "listdir"])
def test_a_secret_that_cannot_be_read_or_listed_refuses_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """The contents are part of what a copy is recognised by, and the names
    in the directory of what is there at all."""
    (tmp_path / "embedding-key").write_text(KEY + "\n")
    secret = tmp_path / "store"
    secret.write_text("synthetic-other-secret-0123456789\n")
    real = getattr(os, call)

    def failing(path: Any, *rest: Any, **options: Any) -> Any:
        if path == (secret if call == "open" else tmp_path):
            raise PermissionError(errno.EACCES, "simulated")
        return real(path, *rest, **options)

    monkeypatch.setattr(os, call, failing)
    forbidden = Forbidden(tmp_path, (secret,))
    assert provider_token(tmp_path, "embedding-key", forbidden) is None
    monkeypatch.undo()
    # Held by one run: what the first look missed stays unknown.
    assert provider_token(tmp_path, "embedding-key", forbidden) is None
    assert provider_token(tmp_path, "embedding-key", Forbidden(tmp_path, (secret,)))


def test_compatible_accepts_a_new_key_on_the_inode_of_a_removed_secret(
    tmp_path: Path,
) -> None:
    """A server outlives a rotation: a file system may give the inode of a
    secret removed since the start to the new key. The rename stands for it."""
    secret, key = tmp_path / "store", tmp_path / "embedding-key"
    secret.write_text("synthetic-other-secret-0123456789\n")
    key.write_text(KEY + "\n")
    with _key_reader(tmp_path, key.name) as read:
        assert read() == (None, 1)
        secret.rename(key)
        key.write_text(KEY + "\n")
        assert read() == (None, 2)


@pytest.mark.parametrize("route", ["pinned", "compatible"])
@pytest.mark.parametrize("phase", ["resolution", "headers"])
def test_one_deadline_bounds_the_attempt_until_the_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[..., OpenAIEmbedding],
    route: str,
    phase: str,
) -> None:
    """A slow resolver, or headers that arrive a line at a time, each line
    within the read timeout: with a budget of 1 s the attempt ends at 1 s."""
    monkeypatch.setattr(embedding_module, "QUERY_SECONDS", 1.0)
    done = threading.Event()
    real = socket.getaddrinfo

    def resolve(host: Any, *rest: Any, **options: Any) -> Any:
        if phase == "resolution":
            done.wait(4.0)
        return real(host, *rest, **options)

    def drip(listener: socket.socket) -> None:
        with contextlib.suppress(OSError):
            connection, _ = listener.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(b"HTTP/1.1 200 OK\r\n")
                for _ in range(20):  # 4 s in all
                    if done.wait(0.2):
                        return
                    connection.sendall(b"X-Slow: 1\r\n")

    with contextlib.ExitStack() as stack:
        listener = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
        worker = threading.Thread(target=drip, args=(listener,), daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/v1"
        embedder = (
            build(None, base_url=url)
            if route == "pinned"
            else stack.enter_context(_compatible_embedding(url, tmp_path))
        ).query
        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        started = time.monotonic()
        try:
            with pytest.raises(EmbeddingError) as error:
                run_embedding(embedder.create_batch(["query"]))
            elapsed = time.monotonic() - started
        finally:
            done.set()
    assert _code(error) == "embedding_unavailable"
    assert error.value.fault == ("unreachable" if phase == "resolution" else None)
    assert 0.9 < elapsed < 1.8


def test_the_deadline_is_each_threads_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calls on one client from two threads, with a budget of 1 s. The slow
    one reuses the connection that the main thread opened, after that
    thread's deadline has passed, so the connection keeps no deadline of its
    opener. The main thread's next call starts 0.6 s into it, and does not
    extend it."""
    monkeypatch.setattr(embedding_module, "QUERY_SECONDS", 1.0)
    reached, done = threading.Event(), threading.Event()
    served: list[tuple[str, int]] = []  # each text and the client's port

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler contract
            size = int(self.headers["Content-Length"])
            inputs = json.loads(self.rfile.read(size))["input"]
            served.append((inputs[0], self.client_address[1]))
            body = _compatible_reply(inputs)[2]
            self.wfile.write(b"HTTP/1.1 200 OK\r\n")
            if inputs == ["slow"]:
                reached.set()
                with contextlib.suppress(OSError):
                    for _ in range(40):  # 4 s in all, each line in time
                        if done.wait(0.1):
                            break
                        self.wfile.write(b"X-Slow: 1\r\n")
                self.close_connection = True
                return
            head = f"Content-Length: {len(body)}\r\n\r\n".encode()
            self.wfile.write(head + body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    ended: list[tuple[str, float]] = []

    def ask_slowly(embedding: CompatibleEmbedding) -> None:
        started = time.monotonic()
        try:
            run_embedding(embedding.query.create_batch(["slow"]))
        except EmbeddingError as error:
            ended.append((error.code, time.monotonic() - started))

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/v1"
        try:
            with _compatible_embedding(url, tmp_path) as embedding:
                run_embedding(embedding.query.create_batch(["first"]))
                time.sleep(1.1)
                slow = threading.Thread(target=ask_slowly, args=(embedding,))
                slow.start()
                assert reached.wait(5)
                time.sleep(0.6)
                run_embedding(embedding.query.create_batch(["second"]))
                assert slow.is_alive()  # the calls did overlap
                slow.join(10)
        finally:
            done.set()
            server.shutdown()
    assert [text for text, _ in served] == ["first", "slow", "second"]
    assert served[0][1] == served[1][1] != served[2][1]
    ((code, elapsed),) = ended
    assert code == "embedding_unavailable"
    assert 0.9 < elapsed < 1.45


@pytest.mark.parametrize("phase", ["handshake", "headers", "body"])
def test_a_dripped_record_through_an_https_proxy_ends_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[..., OpenAIEmbedding],
    compatible_tls: tuple[ssl.SSLContext, Path],
    phase: str,
) -> None:
    """The proxy hands on one TLS record of the origin's a byte at a time,
    each byte well within every timeout: with a budget of 1 s the attempt
    ends at 1 s, wherever in the exchange that record is."""
    tls, ca = compatible_tls
    tls.num_tickets = 0  # the records after the request are the response's
    monkeypatch.setattr(embedding_module, "QUERY_SECONDS", 1.0)
    done, answering = threading.Event(), threading.Event()
    dripped: list[int] = []

    def reply(texts: list[str]) -> _Reply:
        answering.set()
        return 200, {}, json.dumps(_answer(texts)).encode()

    def drip(client: ssl.SSLSocket, data: bytes) -> None:
        for byte in data[:80]:  # 4 s in all
            if done.wait(0.05):
                return
            client.sendall(bytes([byte]))
            dripped.append(byte)

    def relay(listener: socket.socket, port: int) -> None:
        with contextlib.suppress(OSError):
            raw, _ = listener.accept()
            with (
                tls.wrap_socket(raw, server_side=True) as client,
                socket.create_connection(("127.0.0.1", port)) as origin,
            ):
                client.recv(65536)
                client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                client.settimeout(0.02)
                origin.settimeout(0.02)
                headed = False
                while not done.is_set():
                    with contextlib.suppress(TimeoutError):
                        origin.sendall(client.recv(65536))
                    data = b""
                    with contextlib.suppress(TimeoutError):
                        data = origin.recv(65536)
                    # Set before the first byte of the response was sent.
                    if phase == "body" and answering.is_set() and not headed:
                        # The first record holds the headers.
                        size = 5 + int.from_bytes(data[3:5], "big") if data else 0
                        client.sendall(data[:size])
                        headed, data = bool(data), data[size:]
                    if phase == "handshake" or headed:
                        drip(client, data)
                    elif phase == "headers" and answering.is_set():
                        drip(client, data)
                    elif data:
                        client.sendall(data)

    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    with (
        _compatible_server(reply, tls=tls) as (url, _),
        socket.create_server(("127.0.0.1", 0)) as listener,
    ):
        monkeypatch.setenv(
            "https_proxy", f"https://127.0.0.1:{listener.getsockname()[1]}"
        )
        port = int(url.split(":")[2].split("/")[0])
        worker = threading.Thread(target=relay, args=(listener, port), daemon=True)
        worker.start()
        embedding = build(None, base_url=url)
        started = time.monotonic()
        try:
            with pytest.raises(EmbeddingError, match="^embedding_unavailable$"):
                _query(embedding)
            elapsed = time.monotonic() - started
        finally:
            done.set()
            worker.join(5)
    assert answering.is_set() == (phase != "handshake")
    assert len(dripped) > 3
    assert elapsed < 1.5
    if phase != "handshake":  # which has the shorter connect timeout too
        assert elapsed > 0.9


def test_a_slowly_drained_write_to_an_https_proxy_ends_with_its_operation() -> None:
    class Slow:
        waits: list[float] = []

        def settimeout(self, seconds: float) -> None:
            self.waits.append(seconds)

        def send(self, _: object) -> int:
            time.sleep(0.02)
            return 1

        def fileno(self) -> int:
            return 7

    inner = Slow()
    connection = embedding_module._OperationSocket(cast(ssl.SSLSocket, inner))
    connection.settimeout(0.2)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        connection.sendall(b"x" * 1000)
    assert 0.15 < time.monotonic() - started < 1.0
    assert inner.waits == sorted(inner.waits, reverse=True) and inner.waits[-1] < 0.1
    assert connection.fileno() == 7  # the rest passes through


@pytest.mark.parametrize("failure", ["deadline spent", "refused handshake"])
def test_a_failed_handshake_closes_the_socket(failure: str) -> None:
    ours, theirs = socket.socketpair()
    with ours, theirs:
        deadline = embedding_module._Deadline()
        if failure == "deadline spent":
            deadline.at = time.monotonic() - 1
        else:
            theirs.sendall(b"not a TLS record, however one reads it")
        stream = embedding_module._DeadlineStream(SyncStream(ours), deadline)
        with pytest.raises((httpcore2.ConnectTimeout, httpcore2.ConnectError)):
            stream.start_tls(ssl.create_default_context(), "origin.test", 5.0)
        assert ours.fileno() == -1


def test_outstanding_lookups_are_capped_and_the_cap_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resolver that does not answer holds at most ``MAX_LOOKUPS`` threads.
    Past that a lookup fails at once, as an unresolved name does, and when
    the resolver answers again so do new lookups."""
    stuck = threading.Event()
    entered: list[str] = []
    found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 1))]

    def resolve(host: str, *_: object, **__: object) -> Any:
        entered.append(host)
        if host == "stuck.test":
            assert stuck.wait(30)
        return found

    def lookups() -> int:
        return sum(t.name == "cairn-resolve" for t in threading.enumerate())

    def settled() -> bool:
        deadline = time.monotonic() + 10
        while lookups() and time.monotonic() < deadline:
            time.sleep(0.01)
        return lookups() == 0

    assert settled()  # none abandoned by an earlier test is left
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    try:
        for _ in range(embedding_module.MAX_LOOKUPS):
            with pytest.raises(httpcore2.ConnectTimeout):
                embedding_module._resolve("stuck.test", 1, 0.01)
        started = time.monotonic()
        for _ in range(20):
            with pytest.raises(httpcore2.ConnectError):
                embedding_module._resolve("stuck.test", 1, 5.0)
        assert time.monotonic() - started < 1.0
        assert len(entered) == embedding_module.MAX_LOOKUPS
        assert lookups() == embedding_module.MAX_LOOKUPS
    finally:
        stuck.set()
    assert settled()
    # More in turn than the cap: each gives its place back.
    for _ in range(3 * embedding_module.MAX_LOOKUPS):
        assert embedding_module._resolve("ready.test", 1, 5.0) == found


def test_a_lookup_that_cannot_start_a_thread_keeps_no_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(_: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", refused)
        for _ in range(embedding_module.MAX_LOOKUPS + 1):
            with pytest.raises(httpcore2.ConnectError):
                embedding_module._resolve("origin.test", 1, 5.0)
    assert embedding_module._resolve("127.0.0.1", 1, 5.0)


def test_a_server_has_far_fewer_lookups_than_the_cap() -> None:
    """The query threads, the delivery pass and the drift check."""
    assert 2 * (QUERY_WORKERS + 2) <= embedding_module.MAX_LOOKUPS


def test_an_https_proxy_never_sees_the_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[..., OpenAIEmbedding],
    compatible_tls: tuple[ssl.SSLContext, Path],
) -> None:
    """TLS to the origin inside TLS to the proxy: the request arrives whole,
    and what the proxy relays is TLS records only."""
    tls, ca = compatible_tls
    relayed: list[bytes] = []

    def reply(texts: list[str]) -> _Reply:
        body = json.dumps(_answer(texts)).encode()
        return 200, {"Content-Type": "application/json"}, body

    def relay(listener: socket.socket, port: int) -> None:
        with contextlib.suppress(OSError):
            raw, _ = listener.accept()
            with (
                tls.wrap_socket(raw, server_side=True) as client,
                socket.create_connection(("127.0.0.1", port)) as origin,
            ):
                assert client.recv(65536).startswith(b"CONNECT ")
                client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                client.settimeout(0.05)
                origin.settimeout(0.05)
                while True:
                    for source, sink in ((client, origin), (origin, client)):
                        with contextlib.suppress(TimeoutError):
                            data = source.recv(65536)
                            if not data:
                                return
                            if source is client:
                                relayed.append(data)
                            sink.sendall(data)

    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    with (
        _compatible_server(reply, tls=tls) as (url, requests),
        socket.create_server(("127.0.0.1", 0)) as listener,
    ):
        monkeypatch.setenv(
            "https_proxy", f"https://127.0.0.1:{listener.getsockname()[1]}"
        )
        port = int(url.split(":")[2].split("/")[0])
        worker = threading.Thread(target=relay, args=(listener, port), daemon=True)
        worker.start()
        embedding = build(None, base_url=url)
        assert len(_query(embedding)) == 1
        embedding.close()
        worker.join(5)
    assert requests[0][1]["authorization"] == f"Bearer {KEY}"
    assert relayed and relayed[0].startswith(b"\x16\x03")  # a TLS handshake
    assert KEY.encode() not in b"".join(relayed)


def test_a_query_deadline_prevents_starting_another_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readings = iter([0.0, 3.0])
    monkeypatch.setattr(
        fact_vectors_module, "time", SimpleNamespace(monotonic=lambda: next(readings))
    )
    with (
        _compatible_server(_compatible_reply) as (url, requests),
        _compatible_embedding(
            url,
            tmp_path,
            query_prefix="q: ",
            max_input_bytes=520,
            max_batch_texts=1,
        ) as embedding,
    ):
        query = FactRepresentation(
            embedding.query,
            recipe=embedding.recipe,
            role="query",
            batch_limits=(1, 16384),
        )
        with pytest.raises(EmbeddingError, match="^embedding_unavailable$"):
            run_embedding(query.embed_text("é" * 700, deadline=3.0))
    assert [body["input"] for _, _, body in requests] == [["q: " + "é" * 258]]


@pytest.mark.parametrize("trust", ["SSL_CERT_FILE", "SSL_CERT_DIR", None])
@pytest.mark.parametrize("proxied", [False, True])
def test_the_openai_route_writes_no_key_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trust: str | None,
    proxied: bool,
) -> None:
    """To the origin or an https proxy, and each trust setting still chooses
    the roots."""
    keylog = tmp_path / "keys.log"
    for name in list(os.environ):
        if name.lower() in {"https_proxy", "all_proxy"}:
            monkeypatch.delenv(name)
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog))
    with tls_server(tmp_path) as server:
        roots = tmp_path / "roots"
        roots.mkdir()
        shutil.copy(server.cafile, roots / "root.pem")
        subprocess.run(["openssl", "rehash", str(roots)], check=True)
        if trust is not None:
            value = server.cafile if trust == "SSL_CERT_FILE" else roots
            monkeypatch.setenv(trust, str(value))
        url = server.url
        if proxied:
            monkeypatch.setenv("HTTPS_PROXY", server.url)
            url = "https://embedding.example.test"
        transport = embedding_module._CappedTransport(
            embedding_module._transport(), 10.0
        )
        with httpx2.Client(transport=transport) as client:
            if trust is None:
                with pytest.raises(httpx2.ConnectError, match="CERTIFICATE_VERIFY"):
                    client.get(url)
            elif proxied:
                with pytest.raises(httpx2.ProxyError):
                    client.get(url)
            else:
                assert client.get(url).status_code == 500
        assert server.handshakes == ([] if trust is None else ["http/1.1"])
    assert not keylog.exists()
