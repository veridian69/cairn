"""The production embedder for the PostgreSQL index (design note 2, Part I).

It guards against accidents and ordinary faults, not an adversary: the
provider is trusted at a pinned address over verified TLS, and the
environment may be misconfigured but is not hostile. Fact text, vectors and
the key never reach a log or an error.

The SDK's synchronous client does the work, so no event loop is owned here,
and no thread but the one that resolves a host name (``_resolve``).
``create_batch`` is ``async`` only because ``FactRepresentation`` awaits it;
its body blocks for one provider call. ``run_embedding`` is the only supported
way to drive these coroutines: one at a time, on the caller's
own thread, with asyncio's debug mode off, whose slow-step warning would log a
finished task's vectors. Never await them on a shared server loop.

Each call gets one attempt, no SDK retries, with per-operation timeouts sized
from a budget: about 3 s for a query, 10 s for a background batch, set with margin
above the slowest calls seen against the real provider. The
budget is also the whole attempt's deadline, from name resolution to the last
body byte (``_Deadline``). Nothing is cached.
"""

import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import socket
import ssl
import stat
import threading
import time
from collections.abc import Callable, Coroutine, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, Protocol, cast

import httpcore2
import httpx2
from httpcore2._backends.sync import SyncStream, TLSinTLSStream
from openai import (
    APIConnectionError,
    APIStatusError,
    DefaultHttpxClient,
    OpenAI,
    OpenAIError,
)

from cairn.authority.credentials import TOKEN_PATTERN
from cairn.projection.adapter import ProviderFault
from cairn.projection.models import (
    EMBEDDING_DIMENSION,
    EMBEDDING_ENDPOINT,
    EMBEDDING_MODEL,
    EmbeddingRecipe,
)
from cairn.runtime.config import OPENAI_API_KEY_FILE, SemanticConfig
from cairn.runtime.logging import contain_dependency_loggers
from cairn.tls import environment_context

# Well above the slowest query seen against the real provider.
QUERY_SECONDS = 3.0
# Well above the slowest full batch seen against the real provider. A shorter
# per-call limit also shortens shutdown.
BATCH_SECONDS = 10.0
# A full batch is 32 vectors of the model's native 1,536 float32 dimensions.
# As the base64 the SDK requests, that is 32 x 8,192 = 262,144 bytes; served
# as pretty-printed float lists, at most 32 x 1,536 x 30 = 1,474,560 bytes.
# 4 MiB leaves room over both, for success and error bodies alike.
_RESPONSE_CAP_BYTES = 4 * 1024 * 1024
_RESPONSE_OVERHEAD_BYTES = 64 * 1024
_FLOAT32_MAX = 3.4028234663852886e38
_KEY_CAP_BYTES = 4096
_CA_CAP_BYTES = 1024 * 1024
# Arguments cannot unset these (organisation, project, admin key, custom
# headers), and OPENAI_BASE_URL can only mean "send bodies elsewhere".
EMBEDDING_ENVIRONMENT_VARIABLES = (
    "OPENAI_BASE_URL",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT_ID",
    "OPENAI_ADMIN_KEY",
    "OPENAI_CUSTOM_HEADERS",
)
_ABSENT = object()


def is_valid_embedding_key(key: str) -> bool:
    """Accept only non-empty printable ASCII without spaces for the header."""
    return bool(key) and " " not in key and key.isascii() and key.isprintable()


EmbeddingCode = Literal[
    "embedding_unavailable",
    "embedding_invalid",
    "embedding_environment_refused",
    "embedding_sdk_incompatible",
    "embedding_key_refused",
    "embedding_tls_refused",
    "embedding_input_refused",
]


class EmbeddingError(Exception):
    """A closed code, and for a refused environment the variable's name only.
    ``fault`` says what the failure means for the next request, where known.

    Raised outside the ``except`` block that handled the SDK's or the
    transport's exception, so that exception is never its cause or context.
    A caller's own exception, active where it calls, can still become
    ``__context__``.
    """

    def __init__(
        self,
        code: EmbeddingCode,
        variable: str | None = None,
        *,
        fault: ProviderFault | None = None,
    ) -> None:
        self.code: EmbeddingCode = code
        self.variable = variable
        self.fault: ProviderFault | None = fault
        super().__init__(code if variable is None else f"{code}: {variable}")


def _status_fault(status: int) -> ProviderFault | None:
    """``None`` for what can be either, or is about the key, the account or
    the endpoint, as 401, 402 and 404 are."""
    if status in (429, 503):
        return "unreachable"
    if status in (400, 413, 422):
        return "content"
    return None


def _transport_fault(error: BaseException | None) -> ProviderFault | None:
    """A connection that was never made cannot be about the content."""
    if isinstance(error, (httpx2.ConnectError, httpx2.ConnectTimeout)):
        return "unreachable"
    return None


class EmbedderIdentity(Protocol):
    @property
    def embedding_model(self) -> str: ...

    @property
    def embedding_dim(self) -> int: ...


class BatchEmbedder(Protocol):
    """Exactly what ``FactRepresentation`` uses."""

    @property
    def config(self) -> EmbedderIdentity: ...

    async def create_batch(
        self, input_data_list: list[str], /
    ) -> list[list[float]]: ...


@dataclass(frozen=True, slots=True)
class _Identity:
    embedding_model: str
    embedding_dim: int


class _Refused(OpenAIError):
    """Raised by the transport; an ``OpenAIError``, so the SDK passes it on
    as is, without retrying or wrapping it. ``fault`` is what the status said
    before the body was refused."""

    def __init__(self, code: EmbeddingCode, fault: ProviderFault | None = None) -> None:
        self.code: EmbeddingCode = code
        self.fault: ProviderFault | None = fault
        super().__init__(code)


class _Deadline(threading.local):
    """One request's wall-clock deadline (monotonic seconds), shared by the
    backend and every stream it opens; ``math.inf`` before a first request.
    ``wrote`` records whether any byte of the request reached a socket. Each
    thread has its own values: a request runs on one thread, and threads
    that share a client may take over each other's pooled connections."""

    def __init__(self) -> None:
        self.at = math.inf
        self.wrote = False

    def left(self, timeout: float | None, refused: type[Exception]) -> float:
        remaining = self.at - time.monotonic()
        if remaining <= 0:
            raise refused("deadline")
        return remaining if timeout is None else min(timeout, remaining)


class _OperationSocket:
    """The TLS socket to an https proxy, as ``TLSinTLSStream`` uses it for the
    TLS inside. That stream sets a timeout once for each operation, then
    receives and sends as often as the operation needs. Here the timeout is
    the operation's whole time: each ``recv`` and ``send`` is given what is
    left of it. ``_DeadlineStream`` sets it to no more than what is left of
    the request."""

    def __init__(self, inner: ssl.SSLSocket) -> None:
        self._inner = inner
        self._until: float | None = None

    def settimeout(self, seconds: float | None) -> None:
        self._until = None if seconds is None else time.monotonic() + seconds

    def _wait(self) -> None:
        left = None if self._until is None else self._until - time.monotonic()
        if left is not None and left <= 0:
            raise TimeoutError("deadline")
        self._inner.settimeout(left)

    def recv(self, size: int) -> bytes:
        self._wait()
        return self._inner.recv(size)

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            self._wait()
            view = view[self._inner.send(view) :]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _DeadlineStream(httpcore2.NetworkStream):
    """A socket stream whose every TLS handshake, read and write waits at
    most until the request's deadline: slowly arriving headers, a dripping
    body or a peer that drains the request slowly cannot hold a request
    past it. A read is one ``recv`` and the handshake's socket timeout is
    its total duration, so each is given what is left; a write is sent
    one ``send`` at a time, each given what is left then. TLS inside an
    https proxy's TLS takes several socket calls for each of these;
    ``_OperationSocket`` holds them together to what was left."""

    def __init__(self, inner: httpcore2.NetworkStream, deadline: _Deadline) -> None:
        self._inner, self._deadline = inner, deadline

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        left = self._deadline.left(timeout, httpcore2.ReadTimeout)
        return self._inner.read(max_bytes, left)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not isinstance(self._inner, SyncStream):
            # TLS inside TLS: its socket is the proxy's, so bytes sent on
            # that directly would reach the proxy unencrypted.
            self._inner.write(
                buffer, self._deadline.left(timeout, httpcore2.WriteTimeout)
            )
            self._deadline.wrote = True
            return
        connection = cast(socket.socket, self._inner.get_extra_info("socket"))
        view = memoryview(buffer)
        try:
            while view:
                connection.settimeout(
                    self._deadline.left(timeout, httpcore2.WriteTimeout)
                )
                written = connection.send(view)
                self._deadline.wrote = self._deadline.wrote or written > 0
                view = view[written:]
        except TimeoutError as error:
            raise httpcore2.WriteTimeout("write") from error
        except OSError as error:
            raise httpcore2.WriteError("write") from error

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore2.NetworkStream:
        try:
            left = self._deadline.left(timeout, httpcore2.ConnectTimeout)
            connection = self._inner.get_extra_info("socket")
            if isinstance(connection, ssl.SSLSocket):
                secured: httpcore2.NetworkStream = TLSinTLSStream(
                    cast(socket.socket, _OperationSocket(connection)),
                    ssl_context,
                    server_hostname,
                    left,
                )
            else:
                secured = self._inner.start_tls(ssl_context, server_hostname, left)
        except BaseException as error:
            # The caller holds no stream yet that it could close.
            self.close()
            if isinstance(error, TimeoutError):
                raise httpcore2.ConnectTimeout("handshake") from error
            if isinstance(error, OSError):
                raise httpcore2.ConnectError("handshake") from error
            raise
        return _DeadlineStream(secured, self._deadline)

    def get_extra_info(self, info: str) -> object:
        return self._inner.get_extra_info(info)


# The most name lookups running in the process, abandoned ones included. A
# caller waits for its own lookup, so a resolver that answers in time never
# has more running than there are callers: at most six in a server (four
# query threads, ``pg_index.QUERY_WORKERS``, the delivery pass and the drift
# check) and one in ``cairn derive-descriptors``. Only lookups that outlived
# their request can use up the rest.
MAX_LOOKUPS = 16
_lookups = threading.BoundedSemaphore(MAX_LOOKUPS)


def _resolve(host: str, port: int, seconds: float) -> list[Any]:
    """``getaddrinfo`` for a stream socket, given up after ``seconds``. A
    blocking resolution cannot be interrupted, so it runs in a daemon
    thread that is abandoned, not waited for, once the time is spent. While
    ``MAX_LOOKUPS`` have not returned, a further one fails at once, as a
    name that does not resolve."""
    if not _lookups.acquire(blocking=False):
        raise httpcore2.ConnectError("name resolution")
    found: list[object] = []

    def resolve() -> None:
        try:
            found.append(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except (OSError, UnicodeError) as error:
            found.append(error)
        finally:
            _lookups.release()  # before the caller's join returns

    worker = threading.Thread(target=resolve, name="cairn-resolve", daemon=True)
    try:
        worker.start()
    except RuntimeError as error:  # the process can start no thread
        _lookups.release()
        raise httpcore2.ConnectError("name resolution") from error
    worker.join(seconds)
    if not found:
        raise httpcore2.ConnectTimeout("name resolution")
    if not isinstance(found[0], list) or not found[0]:
        raise httpcore2.ConnectError("name resolution")
    return found[0]


class _DeadlineBackend(httpcore2.NetworkBackend):
    """Synchronous sockets under ``_Deadline``. The name is resolved here,
    bounded by the deadline (``_resolve``); then each socket address is
    connected to directly, in ``getaddrinfo``'s order, each attempt given
    what is left of the deadline (and at most the connect timeout).
    httpcore's own backend is not used to connect: it would look the numeric
    address up again, outside any timeout. The TLS handshake that follows
    names the configured host (httpcore passes the origin's host as
    ``server_hostname``), not the address. The pool sets no local address
    and no socket options, so neither is applied."""

    def __init__(self, deadline: _Deadline) -> None:
        self._deadline = deadline

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore2.NetworkStream:
        addresses = _resolve(
            host, port, self._deadline.left(None, httpcore2.ConnectTimeout)
        )
        failure: Exception = httpcore2.ConnectError("no address")
        for family, kind, protocol, _, address in addresses:
            left = self._deadline.left(timeout, httpcore2.ConnectTimeout)
            try:
                connection = socket.socket(family, kind, protocol)
            except OSError:
                failure = httpcore2.ConnectError("socket")
                continue
            try:
                connection.settimeout(left)
                connection.connect(address)
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError as error:
                connection.close()
                failure = (
                    httpcore2.ConnectTimeout("connect")
                    if isinstance(error, TimeoutError)
                    else httpcore2.ConnectError("connect")
                )
                continue
            return _DeadlineStream(SyncStream(connection), self._deadline)
        raise failure

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: object = None
    ) -> httpcore2.NetworkStream:
        raise httpcore2.ConnectError("unix sockets are not used")


# The deadline of this module's own clients; ``_CappedTransport`` sets it.
_attempt = _Deadline()


def _http_transport(**options: Any) -> httpx2.HTTPTransport:
    """``httpx2.HTTPTransport`` on ``_DeadlineBackend``. The backend is set
    on the pool after construction: the pinned httpx2 has no way to pass one,
    and the pool, a proxy's too, hands it to each connection it opens."""
    transport = httpx2.HTTPTransport(**options)
    transport._pool._network_backend = _DeadlineBackend(_attempt)
    return transport


class _CappedStream(httpx2.SyncByteStream):
    """The body as one block, refused past the cap or the deadline. httpx2
    keeps every yielded fragment until it joins them, so fragments are joined
    here: peak memory is about twice the cap."""

    def __init__(
        self,
        inner: httpx2.SyncByteStream,
        deadline: float,
        fault: ProviderFault | None = None,
    ) -> None:
        self._inner, self._deadline, self._fault = inner, deadline, fault

    def __iter__(self) -> Iterator[bytes]:
        body = bytearray()
        for chunk in self._inner:
            if len(body) + len(chunk) > _RESPONSE_CAP_BYTES:
                raise _Refused("embedding_invalid", self._fault)
            body += chunk
            if time.monotonic() > self._deadline:
                raise _Refused("embedding_unavailable", self._fault)
        if time.monotonic() > self._deadline:  # the end itself came late
            raise _Refused("embedding_unavailable", self._fault)
        block = bytes(body)
        body.clear()
        yield block

    def close(self) -> None:
        self._inner.close()


class _CappedTransport(httpx2.BaseTransport):
    def __init__(
        self, inner: httpx2.BaseTransport, seconds: float, *, success_only: bool = False
    ) -> None:
        self._inner, self._seconds = inner, seconds
        self._success_only = success_only

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        deadline = _attempt.at = time.monotonic() + self._seconds
        request.headers["Accept-Encoding"] = "identity"
        response = self._inner.handle_request(request)
        if self._success_only and not response.is_success:
            # The caller classifies the status and closes the unread response.
            return response
        stream, fault = response.stream, _status_fault(response.status_code)
        encoding = response.headers.get("Content-Encoding", "identity").lower()
        if not isinstance(stream, httpx2.SyncByteStream) or encoding != "identity":
            response.close()
            raise _Refused("embedding_invalid", fault)
        if time.monotonic() > deadline:
            response.close()
            raise _Refused("embedding_unavailable", fault)
        response.stream = _CappedStream(stream, deadline, fault)
        return response

    def close(self) -> None:
        self._inner.close()


def _transport() -> httpx2.BaseTransport:
    """Through the first non-empty ``https_proxy`` variable, else the first
    non-empty ``all_proxy`` one, the names matched without regard to case as
    the standard library matches them, the lowercase spelling first when
    several are set; no bypass variable can remove it. Directly when none
    is set. ``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` still choose the trust
    roots, of the origin and of an https proxy; given either, httpx2's own
    context would also honour ``SSLKEYLOGFILE``."""
    context = environment_context() or httpx2.create_ssl_context(trust_env=False)
    proxy = next(
        (
            value
            for wanted in ("https_proxy", "all_proxy")
            for name, value in sorted(
                os.environ.items(), key=lambda item: (item[0] != wanted, item[0])
            )
            if name.lower() == wanted and value
        ),
        None,
    )
    if proxy is None:
        return _http_transport(verify=context)
    route = httpx2.Proxy(proxy if "://" in proxy else f"http://{proxy}")
    if route.url.scheme == "https":
        route.ssl_context = context
    return _http_transport(verify=context, proxy=route)


def _timeout(seconds: float) -> httpx2.Timeout:
    # Each wait for a pooled connection, each connect (to the proxy and to the
    # origin) and each socket write is limited to a third of the budget, at
    # most 5 s; each socket read, including the proxy's CONNECT reply and the
    # origin's headers, to the whole budget. They are separate timers; the
    # deadline (``_Deadline``) bounds the attempt. The query side's connect limit
    # must stay above ``pg_index.PROVIDER_HANG_SECONDS``.
    return httpx2.Timeout(min(5.0, seconds / 3), read=seconds)


class OpenAIBatchEmbedder:
    """One batch call on one pinned client, with the response checked."""

    def __init__(self, client: OpenAI) -> None:
        self._client = client
        self._config = _Identity(EMBEDDING_MODEL, EMBEDDING_DIMENSION)

    @property
    def config(self) -> EmbedderIdentity:
        return self._config

    async def create_batch(self, input_data_list: list[str], /) -> list[list[float]]:
        code: EmbeddingCode = "embedding_invalid"
        fault: ProviderFault | None = None
        try:
            # No dimensions and no encoding_format: the SDK requests base64
            # and decodes float32, and the leading dimensions are kept.
            response = self._client.embeddings.create(
                input=input_data_list, model=EMBEDDING_MODEL
            )
            vectors = _checked_vectors(response, len(input_data_list))
        except _Refused as refused:
            code, fault = refused.code, refused.fault
        except APIStatusError as error:
            code, fault = "embedding_unavailable", _status_fault(error.status_code)
        except APIConnectionError as error:
            code, fault = "embedding_unavailable", _transport_fault(error.__cause__)
        except Exception:
            pass
        else:
            if vectors is not None:
                return vectors
        raise EmbeddingError(code, fault=fault)


def _checked_vectors(response: object, count: int) -> list[list[float]] | None:
    """The leading dimensions in input order, or ``None`` for any defect."""
    # Every real provider call seen so far named the pinned model.
    model = getattr(response, "model", None)
    if type(model) is not str or model != EMBEDDING_MODEL:
        return None
    data = getattr(response, "data", None)
    if type(data) is not list or len(data) != count:
        return None
    vectors: list[list[float]] = []
    for position, item in enumerate(data):
        index = getattr(item, "index", None)
        embedding = getattr(item, "embedding", None)
        # type() rather than isinstance(): the SDK leaves a boolean index as is.
        if type(index) is not int or index != position:
            return None
        if type(embedding) is not list or len(embedding) < EMBEDDING_DIMENSION:
            return None
        if not all(
            type(value) in (int, float) and math.isfinite(value) for value in embedding
        ):
            return None
        vectors.append([float(value) for value in embedding[:EMBEDDING_DIMENSION]])
    return vectors


def _pinned_client(api_key: str, base_url: str, seconds: float) -> OpenAI:
    http_client = DefaultHttpxClient(
        transport=_CappedTransport(_transport(), seconds),
        follow_redirects=False,
        timeout=_timeout(seconds),
    )
    client = OpenAI(
        api_key=api_key,
        base_url=base_url,
        http_client=http_client,
        max_retries=0,
        timeout=_timeout(seconds),
    )
    for variable, present in (
        ("OPENAI_BASE_URL", str(client.base_url) != base_url.rstrip("/") + "/"),
        ("OPENAI_ORG_ID", client.organization is not None),
        ("OPENAI_PROJECT_ID", client.project is not None),
        ("OPENAI_ADMIN_KEY", client.admin_api_key is not None),
        ("OPENAI_CUSTOM_HEADERS", bool(client._custom_headers)),
    ):
        if present:
            client.close()
            raise EmbeddingError("embedding_environment_refused", variable)
    # The SDK's platform header otherwise calls platform.platform() on the
    # first request, which runs uname -p with no timeout. A missing or already
    # set attribute means the SDK changed under us.
    if getattr(client, "_platform", _ABSENT) is not None:
        client.close()
        raise EmbeddingError("embedding_sdk_incompatible")
    client._platform = "Unknown"
    return client


class OpenAIEmbedding:
    """The query and projection clients, each built once and safe to share
    between threads; the factory's body. ``base_url`` exists for tests;
    ``open_openai_embedding`` exposes none. Nothing calls ``with_options()``
    or ``copy()`` later, because those read the environment again."""

    def __init__(self, api_key: str, *, base_url: str) -> None:
        contain_dependency_loggers()  # whether or not configure_logging ran
        # A key file's trailing newline would make an invalid header, which
        # httpcore2 logs in full: refuse it rather than guess, and never echo it.
        # Printable ASCII excludes every control character; space is the
        # only whitespace left in it.
        if not is_valid_embedding_key(api_key):
            raise EmbeddingError("embedding_key_refused")
        for variable in EMBEDDING_ENVIRONMENT_VARIABLES:
            if os.environ.get(variable):
                raise EmbeddingError("embedding_environment_refused", variable)
        clients: list[OpenAI] = []
        refusal: EmbeddingError | None = None
        try:
            for seconds in (QUERY_SECONDS, BATCH_SECONDS):
                clients.append(_pinned_client(api_key, base_url, seconds))
        except EmbeddingError as error:
            refusal = error
        except Exception:  # a malformed proxy URL, an unreadable SSL_CERT_FILE
            refusal = EmbeddingError("embedding_environment_refused")
        if refusal is not None:
            for client in clients:
                client.close()
            raise refusal
        self.query = OpenAIBatchEmbedder(clients[0])
        self.projection = OpenAIBatchEmbedder(clients[1])

    def close(self) -> None:
        self.query._client.close()
        self.projection._client.close()


def _open_resolved_file(directory: Path, relative: Path) -> int:
    # Pin each parent while traversing the resolved path. A concurrent
    # symlink replacement must fail rather than send another file's value.
    # A terminal must not become the process's controlling one.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    parent = os.open(directory, flags | os.O_DIRECTORY)
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(relative.name, flags, dir_fd=parent)
    finally:
        os.close(parent)


def _bounded_file(directory: Path, name: str, limit: int) -> bytes | None:
    try:
        directory = directory.resolve(strict=True)
        path = (directory / name).resolve(strict=True)
        if not path.is_relative_to(directory) or path.name == OPENAI_API_KEY_FILE:
            return None
        descriptor = _open_resolved_file(directory, path.relative_to(directory))
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                return None
            # An alias or hard link must never repurpose the legacy key,
            # even when the key itself is a projected-secret symlink.
            try:
                legacy = (directory / OPENAI_API_KEY_FILE).stat()
            except FileNotFoundError:
                pass
            else:
                if os.path.samestat(opened, legacy):
                    return None
            with os.fdopen(descriptor, "rb", closefd=False) as source:
                data = source.read(limit + 1)
        finally:
            os.close(descriptor)
    except (OSError, RuntimeError, ValueError):
        return None
    return data if len(data) <= limit else None


# The guided installer's files in the credentials directory: the local
# administrator's bearer token, the curl configuration that carries it, and
# the captures of the operations that mint one (``bootstrap.json``,
# ``recover.json``, ``recover-2.json``; cairn_install.bootstrap).
INSTALLER_FILES: Final = frozenset({"admin.token", "curl.conf"})
INSTALLER_CAPTURE: Final = re.compile(r"(?:bootstrap|recover)(?:-[0-9]+)?\.json")


def _installer_file(name: str) -> bool:
    return name in INSTALLER_FILES or INSTALLER_CAPTURE.fullmatch(name) is not None


def _identity(path: Path) -> tuple[int, int] | None:
    """The device and inode at ``path``, or None when nothing is there. Any
    other failure is raised: it does not say that there is no secret."""
    try:
        found = path.stat()
    except FileNotFoundError:
        return None
    return (found.st_dev, found.st_ino)


def _small_file(path: Path) -> bytes | None:
    """A regular file's bytes when no longer than a provider key can be;
    None for anything else there (a longer file can never equal one) and
    when nothing is; any other failure is raised. Opened without
    blocking, so a FIFO at the path cannot hold the caller, and never as the
    process's controlling terminal, should the path lead to one."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as source:
            raw = source.read(_KEY_CAP_BYTES + 2)
    finally:
        os.close(descriptor)
    return raw if len(raw) <= _KEY_CAP_BYTES + 1 else None


class Forbidden:
    """What a provider credential must never be, held as long as this is:
    the files' device and inode and their contents, and the secrets the store
    already loaded. ``cairn derive-descriptors`` holds one for its run. The
    embedding client, which lives as long as the server, makes one for each
    read: an identity held from the start would refuse a new key given the
    inode of a secret since removed.

    ``paths`` (the store password file and, for another host, the
    embedding credential) and the installer's files present in the
    credentials directory are each held by identity and by content (a
    keyed SHA-256 of the bytes, one trailing newline removed); ``loaded``
    (the store login's password, as the store read it at start-up) by
    content. The legacy OpenAI key is held by identity only: a copy of it
    is not refused. The paths and the directory are looked at when this is
    built and again at each read, and the contents each look finds are added
    to what is held. So neither replacing or removing a path after it was read, nor
    a symlink, a hard link or a copy of the secret in a file of its own gets
    a secret sent. A value no look found at its path (an earlier version of
    a rotated key, or one replaced again between two looks) is not known
    here, so a copy of it is not refused. A value with a Cairn bearer token
    in it is refused wherever it was copied from. A look that fails for any
    reason but a path that does not exist cannot say what is forbidden, so
    every credential is refused: at a read whose own look failed, and always
    when the first one did. No secret is kept, only digests under a key of
    this run."""

    def __init__(
        self, directory: Path, paths: Iterable[Path] = (), loaded: Iterable[bytes] = ()
    ) -> None:
        self._key = os.urandom(32)
        self._directory = directory
        self._paths = tuple(paths)
        self._digests = {self._digest(value) for value in loaded}
        self._identities = self._look()

    def _look(self) -> set[tuple[int, int]] | None:
        """The identities at the forbidden paths now, or None when a look
        failed. Their contents are
        added to what is held; later identities are not, because the inode
        of a file that is gone can be given to the provider's own new key."""
        try:
            present = self._present()
            self._digests.update(
                self._digest(content.removesuffix(b"\n"))
                for content in map(_small_file, present[1:])
                if content is not None
            )
            return {found for found in map(_identity, present) if found is not None}
        except (OSError, ValueError):
            return None

    def _present(self) -> tuple[Path, ...]:
        """The legacy key first, then ``paths`` and the installer's files
        the credentials directory holds now."""
        try:
            names = sorted(
                name for name in os.listdir(self._directory) if _installer_file(name)
            )
        except FileNotFoundError:
            names = []
        return (
            self._directory / OPENAI_API_KEY_FILE,
            *self._paths,
            *(self._directory / name for name in names),
        )

    def _digest(self, value: bytes) -> bytes:
        return hmac.new(self._key, value, hashlib.sha256).digest()

    def refuses(self, opened: os.stat_result, value: bytes) -> bool:
        """Whether a credential file, opened as ``opened`` and holding
        ``value`` (one trailing newline removed), is a forbidden one."""
        now = self._look()
        if now is None or self._identities is None:
            return True
        if (opened.st_dev, opened.st_ino) in now | self._identities:
            return True
        candidate = self._digest(value)
        # Every digest is compared, without stopping at a match.
        matched = [hmac.compare_digest(candidate, d) for d in self._digests]
        return any(matched) or TOKEN_PATTERN.search(value.decode("ascii")) is not None


def provider_token(directory: Path, name: str, forbidden: Forbidden) -> str | None:
    """A provider's credential, the embedding client's and the descriptor
    provider's alike (inside the credentials directory, no symlink out of
    it, a regular file of at most 4 KiB, never the legacy OpenAI key), never
    a file the installer names (``INSTALLER_FILES``, ``INSTALLER_CAPTURE``) by its own
    name or the name a symlink resolves to, and refused when ``forbidden``
    refuses it (``Forbidden``)."""
    try:
        directory = directory.resolve(strict=True)
        path = (directory / name).resolve(strict=True)
        if (
            not path.is_relative_to(directory)
            or path.name == OPENAI_API_KEY_FILE
            or _installer_file(name)
            or _installer_file(path.name)
        ):
            return None
        descriptor = _open_resolved_file(directory, path.relative_to(directory))
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                return None
            with os.fdopen(descriptor, "rb", closefd=False) as source:
                raw = source.read(_KEY_CAP_BYTES + 1)
        finally:
            os.close(descriptor)
    except (OSError, RuntimeError, ValueError):
        return None
    if len(raw) > _KEY_CAP_BYTES or not raw.isascii():
        return None
    value = raw.removesuffix(b"\n")
    if forbidden.refuses(opened, value):
        return None
    token = value.decode("ascii")
    return token if is_valid_embedding_key(token) else None


def _compatible_trust(directory: Path, name: str | None) -> ssl.SSLContext | None:
    try:
        # Construct the context directly. create_default_context also reads
        # SSLKEYLOGFILE, including when HTTP environment trust is disabled.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        if name is None:
            defaults = ssl.get_default_verify_paths()
            cafile = Path(defaults.openssl_cafile)
            capath = Path(defaults.openssl_capath)
            context.load_verify_locations(
                cafile=cafile if cafile.is_file() else None,
                capath=capath if capath.is_dir() else None,
            )
        else:
            raw = _bounded_file(directory, name, _CA_CAP_BYTES)
            if raw is None:
                return None
            context.load_verify_locations(cadata=raw.decode("ascii"))
    except (OSError, ValueError, TypeError):
        return None
    return context


def _json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_json_constant(_: str) -> None:
    raise ValueError


def _checked_compatible_vectors(
    raw: bytes, recipe: EmbeddingRecipe, count: int
) -> list[list[float]] | None:
    response = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_json_object,
        parse_constant=_invalid_json_constant,
    )
    if type(response) is not dict or response.get("model") != recipe.response_model:
        return None
    data = response.get("data")
    if type(data) is not list or len(data) != count:
        return None
    vectors: dict[int, list[float]] = {}
    for item in data:
        if type(item) is not dict:
            return None
        index, vector = item.get("index"), item.get("embedding")
        if type(index) is not int or not 0 <= index < count or index in vectors:
            return None
        if type(vector) is not list or len(vector) != recipe.native_dimension:
            return None
        if any(
            type(value) not in (int, float) or not abs(value) <= _FLOAT32_MAX
            for value in vector
        ):
            return None
        retained = vector[: recipe.dimension]
        norm = math.hypot(*retained)
        if norm == 0:
            return None
        vectors[index] = [value / norm for value in retained]
    return [vectors[index] for index in range(count)]


class CompatibleBatchEmbedder:
    """One role's bounded requests. Call through run_embedding."""

    def __init__(
        self,
        recipe: EmbeddingRecipe,
        semantic: SemanticConfig,
        credentials: Path,
        forbidden: Callable[[], Forbidden],
        transport: httpx2.BaseTransport,
        seconds: float,
        *,
        role: Literal["query", "document"],
    ) -> None:
        self.recipe = recipe
        self._config = _Identity(recipe.model, recipe.dimension)
        self._transport = transport
        self._timeout = _timeout(seconds).as_dict()
        self._prefix = (
            recipe.query_prefix if role == "query" else recipe.document_prefix
        )
        self._credentials = credentials
        self._forbidden = forbidden
        self._token_file = semantic.credential_file
        self.batch_bytes = semantic.max_batch_bytes
        self.batch_texts = min(
            semantic.max_batch_texts,
            (_RESPONSE_CAP_BYTES - _RESPONSE_OVERHEAD_BYTES)
            // (32 * recipe.native_dimension),
        )

    @property
    def config(self) -> EmbedderIdentity:
        return self._config

    def _request(
        self, batch: list[str]
    ) -> tuple[EmbeddingError | None, list[list[float]]]:
        headers = {}
        if self._token_file is not None:
            token = provider_token(
                self._credentials, self._token_file, self._forbidden()
            )
            if token is None:
                return EmbeddingError("embedding_key_refused"), []
            headers["Authorization"] = f"Bearer {token}"
        assert self.recipe.endpoint is not None
        try:
            request = httpx2.Request(
                "POST",
                self.recipe.endpoint,
                json={"model": self.recipe.model, "input": batch},
                headers=headers,
                extensions={"timeout": self._timeout},
            )
            # Use the transport directly so a provider cannot leave cookies
            # or induce any redirect handling between batches.
            with closing(self._transport.handle_request(request)) as response:
                if response.status_code in (401, 403):
                    return EmbeddingError("embedding_key_refused"), []
                if not response.is_success:
                    fault = _status_fault(response.status_code)
                    return EmbeddingError("embedding_unavailable", fault=fault), []
                vectors = _checked_compatible_vectors(
                    response.read(), self.recipe, len(batch)
                )
        except _Refused as refusal:
            return EmbeddingError(refusal.code), []
        except httpx2.ConnectError as error:
            # httpcore2 can leave the handshake failure as implicit context.
            cause: BaseException | None = error
            seen: set[BaseException] = set()
            while cause is not None and cause not in seen:
                seen.add(cause)
                if isinstance(cause, ssl.SSLError) and not isinstance(
                    cause, (ssl.SSLEOFError, ssl.SSLZeroReturnError)
                ):
                    refused = EmbeddingError(
                        "embedding_tls_refused", fault="unreachable"
                    )
                    return refused, []
                cause = cause.__cause__ or cause.__context__
            fault = _transport_fault(error)
            return EmbeddingError("embedding_unavailable", fault=fault), []
        except httpx2.HTTPError as error:
            fault = _transport_fault(error)
            return EmbeddingError("embedding_unavailable", fault=fault), []
        except (ValueError, RecursionError):
            return EmbeddingError("embedding_invalid"), []
        if vectors is None:
            return EmbeddingError("embedding_invalid"), []
        return None, vectors

    def _embed(
        self, inputs: list[str]
    ) -> tuple[EmbeddingError | None, list[list[float]]]:
        prepared: list[tuple[str, int]] = []
        try:
            for text in inputs:
                if (
                    type(text) is not str
                    or not 1 <= len(text) <= self.recipe.max_input_bytes
                ):
                    return EmbeddingError("embedding_input_refused"), []
                prefixed = self._prefix + text
                size = len(prefixed.encode("utf-8"))
                if size > self.recipe.max_input_bytes:
                    return EmbeddingError("embedding_input_refused"), []
                prepared.append((prefixed, size))
        except UnicodeError:
            return EmbeddingError("embedding_input_refused"), []
        if not prepared:
            return EmbeddingError("embedding_input_refused"), []
        batch: list[str] = []
        vectors: list[list[float]] = []
        size = 0
        for text, length in prepared:
            if batch and (
                len(batch) == self.batch_texts or size + length > self.batch_bytes
            ):
                failure, result = self._request(batch)
                if failure is not None:
                    return failure, []
                vectors.extend(result)
                batch, size = [], 0
            batch.append(text)
            size += length
        failure, result = self._request(batch)
        if failure is not None:
            return failure, []
        vectors.extend(result)
        return None, vectors

    async def create_batch(self, input_data_list: list[str], /) -> list[list[float]]:
        failure, vectors = self._embed(input_data_list)
        del input_data_list
        if failure is not None:
            raise failure
        return vectors


# The drift check's fixed texts: public, about nothing in particular and the
# same everywhere, so a vector of one reveals nothing. Each is at most 256
# UTF-8 bytes, so that with the longest prefix the configuration accepts
# (256 bytes) it fits the smallest ``max_input_bytes`` (512). Their lengths,
# languages and characters differ, so that a changed tokenizer, truncation
# or model shows in at least one. The first is the former start-up probe.
EMBEDDING_CANARIES = (
    "Cairn embedding probe.",
    "The library opens at nine on Monday and closes early before public holidays.",
    "Die Bibliothek öffnet am Montag um neun Uhr und schliesst vor Feiertagen früher.",
    "Error E1042: connection to port 5432 refused after 3 retries (timeout 2.5 s).",
)


@dataclass(frozen=True, slots=True)
class CanaryVectors:
    """One vector per canary, in ``EMBEDDING_CANARIES`` order, per side."""

    query: tuple[list[float], ...]
    document: tuple[list[float], ...]


class CompatibleEmbedding:
    """The compatible route's query and projection sides. ``forbidden``
    gives, at each read of the credential, what it must not be."""

    def __init__(
        self,
        recipe: EmbeddingRecipe,
        semantic: SemanticConfig,
        credentials: Path,
        *,
        forbidden: Callable[[], Forbidden],
    ) -> None:
        contain_dependency_loggers()
        if recipe.route != "compatible" or recipe.endpoint is None:
            raise EmbeddingError("embedding_invalid")
        context = (
            _compatible_trust(credentials, semantic.tls_ca_file)
            if recipe.endpoint.startswith("https://")
            else ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        )
        if context is None:
            del credentials, semantic, recipe
            raise EmbeddingError("embedding_tls_refused")
        self.recipe = recipe

        def transport(seconds: float) -> httpx2.BaseTransport:
            return _CappedTransport(
                _http_transport(trust_env=False, verify=context),
                seconds,
                success_only=True,
            )

        self.query = CompatibleBatchEmbedder(
            recipe,
            semantic,
            credentials,
            forbidden,
            transport(QUERY_SECONDS),
            QUERY_SECONDS,
            role="query",
        )
        self.projection = CompatibleBatchEmbedder(
            recipe,
            semantic,
            credentials,
            forbidden,
            transport(BATCH_SECONDS),
            BATCH_SECONDS,
            role="document",
        )
        # Rounds of canary requests so far: each starts one request later.
        self._canary_rounds = 0

    def canary_vectors(
        self,
        *,
        pause: Callable[[], bool] = lambda: False,
        finished: Callable[[], None] = lambda: None,
    ) -> CanaryVectors | None:
        """Every canary through the query side and the document side, one
        text per request whatever the batch limits, so that a check never
        depends on how a provider batches. ``pause()`` runs before each
        request, to pace them and to stop: ``None`` once it returns true;
        ``finished()`` runs as each request ends, answered or failed. A
        provider failure raises ``EmbeddingError`` with its closed code.

        Each round starts one request further along the same cycle, so that
        a provider whose requests alternate between differing replicas
        cannot answer every canary from the same replica in two consecutive
        rounds. The vectors are returned by canary, not by request order.
        With equal prefixes the two sides' requests are identical, and the
        query side's vectors serve for both."""
        shared = self.recipe.query_prefix == self.recipe.document_prefix
        sides = ("query",) if shared else ("query", "document")
        requests = [(side, i) for side in sides for i in range(len(EMBEDDING_CANARIES))]
        turn = self._canary_rounds % len(requests)
        self._canary_rounds += 1
        found: dict[tuple[str, int], list[float]] = {}
        for side, position in requests[turn:] + requests[:turn]:
            if pause():
                return None
            embedder = self.query if side == "query" else self.projection
            text = EMBEDDING_CANARIES[position]
            try:
                (found[side, position],) = run_embedding(embedder.create_batch([text]))
            finally:
                finished()
        query = tuple(found["query", i] for i in range(len(EMBEDDING_CANARIES)))
        if shared:
            return CanaryVectors(query, query)
        document = tuple(found["document", i] for i in range(len(EMBEDDING_CANARIES)))
        return CanaryVectors(query, document)

    def close(self) -> None:
        self.query._transport.close()
        self.projection._transport.close()


def run_embedding[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Drives one of this module's coroutines on the caller's own thread."""
    return asyncio.run(coroutine, debug=False)


def open_openai_embedding(api_key: str) -> OpenAIEmbedding:
    """The production embedder: the pinned endpoint and the key as given."""
    return OpenAIEmbedding(api_key, base_url=EMBEDDING_ENDPOINT)
