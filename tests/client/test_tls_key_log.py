"""No memory client writes its TLS session secrets to the SSLKEYLOGFILE file."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import certifi
import httpx
import pytest
from support.tls_server import TlsServer, assert_as_strict, tls_server

from cairn import tls
from cairn.client import chat_connection, chat_host, cli, conversation_mcp
from cairn.client.memory import MemoryClient
from cairn.client.profiles import load_profile

PRINCIPAL = UUID("22222222-2222-4222-8222-222222222222")


def _profile(directory: Path, endpoint: str) -> Path:
    credential = directory / "credential"
    credential.touch(mode=0o600)
    credential.write_text(f"cairn1.{PRINCIPAL}.{'A' * 43}\n")
    path = directory / "profile.json"
    path.write_text(
        json.dumps(
            {
                "schema": "cairn.memory-profile/v1",
                "endpoint": endpoint,
                "expected_instance_id": "11111111-1111-4111-8111-111111111111",
                "scope": {"realm": "test", "segments": []},
                "classification": "internal",
                "credential_file": str(credential),
                "session_id": "33333333-3333-4333-8333-333333333333",
            }
        )
    )
    return path


def _chat_connection(path: Path, _: pytest.MonkeyPatch) -> None:
    asyncio.run(chat_connection._diagnose(load_profile(path), "token", PRINCIPAL))


def _chat_host(path: Path, _: pytest.MonkeyPatch) -> None:
    actor: Any = None  # Only read once the connection is ready.
    with contextlib.suppress(chat_host.ChatHostError):
        asyncio.run(
            chat_host._load_assessment_context(actor, load_profile(path), "query")
        )


def _cli(path: Path, _: pytest.MonkeyPatch) -> None:
    out, err = io.BytesIO(), io.BytesIO()
    argv = ["--profile", str(path), "check"]
    asyncio.run(cli.execute(argv, stdin=io.BytesIO(), stdout=out, stderr=err))


def _conversation_mcp(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The adapter's own client, asked for one diagnosis in place of a host."""

    class Server:
        def __init__(self, client: MemoryClient) -> None:
            self.client = client

        def create_initialization_options(self) -> None:
            return None

        async def run(self, *_: object) -> None:
            await self.client.diagnose()

    @contextlib.asynccontextmanager
    async def stdio() -> AsyncIterator[tuple[None, None]]:
        yield None, None

    monkeypatch.setattr(conversation_mcp, "load_sources", lambda *_, **__: None)
    monkeypatch.setattr(
        conversation_mcp, "ConversationAdapter", lambda client, **_: client
    )
    monkeypatch.setattr(conversation_mcp, "build_server", Server)
    monkeypatch.setattr(conversation_mcp, "stdio_server", stdio)
    asyncio.run(conversation_mcp.serve(path, PRINCIPAL, path))


CLIENTS = [_chat_connection, _chat_host, _cli, _conversation_mcp]


@pytest.fixture
def server(tmp_path: Path) -> Any:
    with tls_server(tmp_path) as running:
        yield running


@pytest.mark.parametrize("connect", CLIENTS)
def test_a_connection_writes_no_key_log(
    connect: Callable[[Path, pytest.MonkeyPatch], None],
    server: TlsServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keylog = tmp_path / "keys.log"
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog))
    monkeypatch.setattr(certifi, "where", lambda: str(server.cafile))
    connect(_profile(tmp_path, server.url), monkeypatch)
    assert server.handshakes == ["http/1.1"]
    assert not keylog.exists()


@pytest.mark.parametrize("connect", CLIENTS)
def test_a_certificate_outside_certifi_is_refused_whatever_the_environment(
    connect: Callable[[Path, pytest.MonkeyPatch], None],
    server: TlsServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(server.cafile))
    connect(_profile(tmp_path, server.url), monkeypatch)
    assert server.handshakes == []


def test_a_context_is_at_least_as_strict_as_httpx_makes_it(
    server: TlsServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    assert tls.environment_context() is None
    assert_as_strict(tls.client_context(), httpx.create_ssl_context())
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    from_directory = tls.environment_context()
    assert from_directory is not None
    assert_as_strict(from_directory, httpx.create_ssl_context())
    # The file wins when both are set.
    monkeypatch.setenv("SSL_CERT_FILE", str(server.cafile))
    from_file = tls.environment_context()
    assert from_file is not None
    assert len(from_file.get_ca_certs()) == 1
    assert_as_strict(from_file, httpx.create_ssl_context())
