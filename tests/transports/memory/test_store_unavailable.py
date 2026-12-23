"""A store that cannot be reached, or that this process no longer owns,
answers the retryable ``dependency_unavailable`` on every transport.

Found on a v2.0.1 rehearsal on PostgreSQL: in the second between the
server going away and the lease watcher noticing, a recall answered
``internal_error`` with the ``never`` retry class, and an agent that obeys
it gave up on a condition that heals. The store's typed ``StoreUnavailable``
and ``StoreFenced`` are rendered as contention is: no ``Rejected``, no
denial audit event (the store is gone), 503 with ``Retry-After`` on REST
and the same failure as a tool result on MCP. A damaged store or a
constraint violation stays ``internal_error``/``never``.
"""

import itertools
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from memory_support import REPO, SCOPE, Api, Instance, serve

from cairn.authority import retrieval
from cairn.authority.memory import CairnMemory
from cairn.authority.mutations import CairnAuthority
from cairn.catalogue import postgres_store
from cairn.catalogue.store import (
    StoreConstraintViolation,
    StoreContention,
    StoreError,
    StoreFenced,
    StoreUnavailable,
)
from cairn.catalogue.transactions import CatalogueTransactions

DRIVER_TEXT = "FATAL: terminating connection 10.0.0.7 /secret/scope body"

RETRYABLE: list[Callable[[], Exception]] = [
    lambda: StoreUnavailable("store_connection_lost"),
    lambda: StoreUnavailable("57P01 store_statement_failed"),
    lambda: StoreUnavailable("store_no_connection"),
    lambda: StoreFenced("store_fenced"),
]
NOT_RETRYABLE: list[Callable[[], Exception]] = [
    lambda: StoreError(DRIVER_TEXT),
    lambda: StoreConstraintViolation(DRIVER_TEXT),
]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _audit_count(instance: Instance) -> int:
    ((count,),) = instance.rows("SELECT count(*) FROM audit_events")
    return int(count)


def _assert_unavailable(result: dict[str, Any]) -> None:
    failure = result["failure"]
    assert failure["code"] == "dependency_unavailable", result
    assert failure["retry"] == "after-delay", result
    assert "detail" not in failure
    assert "terminating" not in str(result)
    assert "store_" not in str(result)


async def _mcp_tool(
    http: AsyncClient, token: str, path: str, name: str, arguments: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    response = await http.post(
        path,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    return response.status_code, response.json()


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("make", RETRYABLE)
@pytest.mark.parametrize("operation", ["recall", "remember"])
async def test_memory_read_and_mutation_answer_retryable(
    tmp_path: Path,
    transport: str,
    make: Callable[[], Exception],
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise make()

    # remember is the authority's ingest under the memory surface.
    if operation == "recall":
        monkeypatch.setattr(CairnMemory, "recall", fail)
    else:
        monkeypatch.setattr(CairnAuthority, "ingest", fail)
    async with serve(instance) as http:
        before = _audit_count(instance)
        if transport == "rest":
            body: dict[str, Any] = {"scope": SCOPE, "query": "safe"}
            headers = {"Authorization": f"Bearer {token}"}
            if operation == "remember":
                body = {
                    "scope": SCOPE,
                    "classification": "internal",
                    "facts": [{"body": "safe"}],
                }
                headers["Idempotency-Key"] = str(uuid4())
            response = await http.post(
                f"/memory/v2/{operation}", json=body, headers=headers
            )
            assert response.status_code == 503
            assert response.headers["Retry-After"] == "1"
            _assert_unavailable(response.json())
        else:
            api = Api(http, token, transport)
            if operation == "recall":
                result = await api.call("recall", {"scope": SCOPE, "query": "safe"})
            else:
                result = await api.remember("safe")
            _assert_unavailable(result)
        # No denial event: the store is gone, as for contention.
        assert _audit_count(instance) == before
        metrics = (await http.get("/metrics")).text
        assert f'operation="memory_{operation}"' in metrics
        assert 'outcome_code="unavailable"' in metrics


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("make", NOT_RETRYABLE)
async def test_a_damaged_store_stays_internal_and_never(
    tmp_path: Path,
    transport: str,
    make: Callable[[], Exception],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise make()

    monkeypatch.setattr(CairnMemory, "recall", fail)
    monkeypatch.setattr(CairnAuthority, "ingest", fail)
    async with serve(instance) as http:
        api = Api(http, token, transport)
        for result in (
            await api.call("recall", {"scope": SCOPE, "query": "safe"}),
            await api.remember("safe"),
        ):
            assert result["failure"]["code"] == "internal_error", result
            assert result["failure"]["retry"] == "never", result
            assert "terminating" not in str(result)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("make", RETRYABLE)
async def test_a_mutation_lost_before_commit_is_retryable_and_left_nothing(
    tmp_path: Path,
    transport: str,
    make: Callable[[], Exception],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store fails inside the real write transaction, after the
    domain rows and the audit event were written and before COMMIT: the
    transaction is rolled back, nothing is kept, and the caller is told to
    retry, which the idempotency key makes safe."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    real = postgres_store._WriteConnection.execute

    def failing(self: Any, sql: str, parameters: Any = (), /) -> Any:
        if sql.startswith("INSERT INTO idempotency_records"):
            raise make()
        return real(self, sql, parameters)

    async with serve(instance) as http:
        api = Api(http, token, transport)
        before = _audit_count(instance)
        monkeypatch.setattr(postgres_store._WriteConnection, "execute", failing)
        key = str(uuid4())
        _assert_unavailable(await api.remember("Kept only once.", key=key))
        assert _audit_count(instance) == before
        monkeypatch.setattr(postgres_store._WriteConnection, "execute", real)
        retried = await api.remember("Kept only once.", key=key)
        assert retried["outcome"] == "committed", retried
        recalled = await api.call("recall", {"scope": SCOPE, "query": "Kept"})
        assert len(recalled["hits"]) == 1, recalled


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path", ["/memory/v2/recall", "/memory/v2/mcp", "/v1/retrieve", "/v1/mcp"]
)
@pytest.mark.parametrize("make", RETRYABLE)
async def test_authentication_against_a_lost_store_is_retryable(
    tmp_path: Path,
    path: str,
    make: Callable[[], Exception],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authentication is the first read of every request, so in the
    outage it is where most requests fail: before any tool is reached,
    on both MCP mounts too, where the answer stays at the HTTP layer."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise make()

    async with serve(instance) as http:
        monkeypatch.setattr(postgres_store.PostgresStore, "read", fail)
        response = await http.post(
            path,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            if path.endswith("/mcp")
            else {"scope": SCOPE, "query": "safe"},
        )
        assert response.status_code == 503, response.text
        assert response.headers["Retry-After"] == "1"
        _assert_unavailable(response.json())


V1_INGEST: dict[str, Any] = {
    "scope": {"realm": SCOPE["realm"], "segments": [REPO]},
    "classification": "internal",
    "source_type": "agent-claim",
    "facts": [{"body": "The deploy pipeline uses kaniko."}],
}


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("make", RETRYABLE)
@pytest.mark.parametrize("operation", ["retrieve", "ingest"])
async def test_v1_read_and_mutation_answer_retryable(
    tmp_path: Path,
    transport: str,
    make: Callable[[], Exception],
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise make()

    monkeypatch.setattr(CairnAuthority, operation, fail)
    body: dict[str, Any] = (
        dict(V1_INGEST)
        if operation == "ingest"
        else {"scope": V1_INGEST["scope"], "query": "kaniko", "budget": 4096}
    )
    key = str(uuid4())
    async with serve(instance) as http:
        before = _audit_count(instance)
        if transport == "rest":
            headers = {"Authorization": f"Bearer {token}"}
            if operation == "ingest":
                headers["Idempotency-Key"] = key
            response = await http.post(f"/v1/{operation}", json=body, headers=headers)
            assert response.status_code == 503, response.text
            assert response.headers["Retry-After"] == "1"
            _assert_unavailable(response.json())
        else:
            if operation == "ingest":
                body["idempotency_key"] = key
            status, frame = await _mcp_tool(http, token, "/v1/mcp", operation, body)
            assert status == 200, frame
            result = frame["result"]
            assert result["isError"] is True, frame
            assert result.get("structuredContent") is None, frame
            _assert_unavailable(json.loads(result["content"][0]["text"]))
        assert _audit_count(instance) == before


class _NoCandidates:
    def search(
        self, query: str, limit: int, partition_keys: tuple[str, ...], **_: object
    ) -> tuple[()]:
        return ()


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("outage", [True, False], ids=["outage", "damage"])
async def test_a_retrieve_failing_in_its_disclosure_read_answers_that_failure(
    tmp_path: Path, transport: str, outage: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outage is retryable and attempts no denial. Damage stays internal
    and never retried, although the denial it attempts meets contention,
    which alone would be retryable."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    retrieve, sorted_grants = CairnAuthority.retrieve, retrieval._sorted_grants  # type: ignore[attr-defined]
    reads, attempted = itertools.count(1), []

    def indexed(self: Any, *args: Any, **kwargs: Any) -> Any:
        self._index = _NoCandidates()
        return retrieve(self, *args, **kwargs)

    def failing(*args: Any) -> Any:
        if next(reads) == 2:
            raise StoreUnavailable("store_lost") if outage else StoreError(DRIVER_TEXT)
        return sorted_grants(*args)

    def contended(self: Any, draft: Any) -> Any:
        attempted.append(draft.reason_code)
        raise StoreContention("store_busy")

    monkeypatch.setattr(CairnAuthority, "retrieve", indexed)
    monkeypatch.setattr(retrieval, "_sorted_grants", failing)
    monkeypatch.setattr(CatalogueTransactions, "append_audit", contended)
    body = {"scope": V1_INGEST["scope"], "query": "kaniko", "budget": 4096}
    async with serve(instance) as http:
        if transport == "rest":
            response = await http.post(
                "/v1/retrieve", json=body, headers={"Authorization": f"Bearer {token}"}
            )
            assert response.status_code == (503 if outage else 500), response.text
            result = response.json()
        else:
            _, frame = await _mcp_tool(http, token, "/v1/mcp", "retrieve", body)
            assert frame["result"]["isError"] is True, frame
            result = json.loads(frame["result"]["content"][0]["text"])
    if outage:
        _assert_unavailable(result)
        assert attempted == []
    else:
        failure = result["failure"]
        assert (failure["code"], failure["retry"]) == ("internal_error", "never")
        assert "terminating" not in str(result) and "store_" not in str(result)
        assert attempted == ["catalogue_unavailable"]
