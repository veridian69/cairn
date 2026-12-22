"""No stored event, log line or failure holds a digest of unscreened text.

A short text can be confirmed by hashing guesses, so a digest of a text the
secret screen refused, or has not read yet, discloses it (I-31, I-53).
"""

import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from memory_support import REALM, SCOPE, Api, Instance, serve
from support import catalogue_scan

from cairn.catalogue.transactions import CatalogueTransactions
from cairn.transports.memory.operations import (
    AUDITED_READ_TOOL_NAMES,
    BY_TOOL,
    PROPOSAL_TOOL_NAMES,
    SESSION_TOOL_NAMES,
)

SECRET = "AKIA" + "IOSFODNN7EXAMPLQ"
GUESSABLE = "The gate code is 4921."


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def digests(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[bytes]]:
    """The digest of every command that reaches the idempotent path."""
    seen: list[bytes] = []
    original = CatalogueTransactions.mutate_idempotent

    def spy(self: CatalogueTransactions, *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["command_digest"])
        return original(self, *args, **kwargs)

    monkeypatch.setattr(CatalogueTransactions, "mutate_idempotent", spy)
    yield seen


def assert_absent(
    instance: Instance,
    capsys: pytest.CaptureFixture[str],
    public: object,
    *found: bytes,
) -> None:
    stored = catalogue_scan.scan(instance.data_path)
    captured = capsys.readouterr()
    assert "correlation_id" in captured.out + captured.err, "no log was captured"
    for digest in found:
        assert stored.find(digest, digest.hex()) == []
        for text in (captured.out, captured.err, json.dumps(public)):
            assert digest.hex() not in text


def last_event(instance: Instance, reason: str) -> dict[str, Any]:
    ((canonical,),) = instance.rows(
        "SELECT canonical_event FROM audit_events WHERE reason_code = ?", (reason,)
    )
    event = json.loads(canonical)
    assert isinstance(event, dict)
    return event


def assert_holds_no_digest(event: dict[str, Any]) -> None:
    """Whatever a digest would cover: no value of the event but the chain's
    own link looks like one."""
    held = {
        name
        for name, value in event.items()
        if re.search("[0-9a-f]{64}", json.dumps(value))
    }
    assert held == {"previous_hash"}


def assert_verifies(instance: Instance) -> None:
    instance.catalogue.hand_over(instance.name)
    instance.catalogue.verify(instance.name, instance.config.instance_id)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("operation", ["remember", "recall"])
async def test_a_refused_addressing_field_leaves_no_digest(
    tmp_path: Path,
    transport: str,
    operation: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    scope = {
        "realm": REALM,
        "segments": [{"kind": "repository", "identifier": SECRET}],
    }
    async with serve(instance) as http:
        api = Api(http, token, transport)
        if operation == "remember":
            refused = await api.remember("An ordinary fact.", scope=scope)
        else:
            refused = await api.call(
                "recall", {"scope": scope, "query": "The port is 8123."}
            )

    assert refused["failure"]["code"] == "secret_rejected", refused
    event = last_event(instance, "secret_provider_token")
    assert event["chain_kind"] == "instance"
    assert event["safe_request_fingerprint"] is None
    assert_absent(instance, capsys, refused, hashlib.sha256(SECRET.encode()).digest())
    assert_verifies(instance)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("text", [SECRET, GUESSABLE], ids=["secret", "guessable"])
async def test_a_key_conflict_on_remember_leaves_no_digest(
    tmp_path: Path,
    transport: str,
    text: str,
    capsys: pytest.CaptureFixture[str],
    digests: list[bytes],
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    key = str(uuid4())
    async with serve(instance) as http:
        api = Api(http, token, transport)
        first = await api.remember("The port is 8123.", key=key)
        assert first["outcome"] == "committed", first
        refused = await api.remember(text, key=key)

    assert refused["failure"]["code"] == "idempotency_conflict", refused
    event = last_event(instance, "idempotency_conflict")
    assert (event["action_code"], event["outcome"]) == ("ingest", "deny")
    assert event["idempotency_key"] == key
    assert event["command_digest"] is None
    committed, conflicting = digests
    assert committed != conflicting
    # The control: the scan does find a digest that is stored.
    assert catalogue_scan.scan(instance.data_path).find(committed.hex())
    assert_absent(
        instance,
        capsys,
        refused,
        conflicting,
        hashlib.sha256(text.encode()).digest(),
    )
    assert_verifies(instance)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_key_conflict_on_a_turn_leaves_no_digest(
    tmp_path: Path,
    transport: str,
    capsys: pytest.CaptureFixture[str],
    digests: list[bytes],
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    context = {
        "scope": SCOPE,
        "session_id": str(uuid4()),
        "expected_instance_id": str(instance.config.instance_id),
    }
    turn = {**context, "turn_id": str(uuid4()), "attempt_id": str(uuid4())}
    key = str(uuid4())
    async with serve(instance) as http:
        api = Api(http, token, transport)
        for name, body in (
            ("session-open", {**context, "classification": "internal"}),
            ("turn-begin", turn),
        ):
            done = await api.call(name, body, key=str(uuid4()))
            assert done["outcome"] == "committed", done
        prepared = await api.call(
            "turn-prepare", {**turn, "response": "First.", "observations": []}, key=key
        )
        assert prepared["outcome"] == "committed", prepared
        refused = await api.call(
            "turn-prepare", {**turn, "response": GUESSABLE, "observations": []}, key=key
        )

    assert refused["failure"]["code"] == "idempotency_conflict", refused
    event = last_event(instance, "idempotency_conflict")
    assert event["action_code"] == "session-prepare"
    assert event["command_digest"] is None
    assert_absent(instance, capsys, refused, digests[-1])
    assert_verifies(instance)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize(
    "operation",
    sorted(
        {"diagnose", "suggest"}
        | AUDITED_READ_TOOL_NAMES
        | PROPOSAL_TOOL_NAMES
        | SESSION_TOOL_NAMES
    ),
)
async def test_a_malformed_request_leaves_no_digest(
    tmp_path: Path,
    transport: str,
    operation: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    key = str(uuid4()) if BY_TOOL[operation].mutation else None
    body = {"scope": SCOPE, "query": GUESSABLE, "unknown": SECRET}
    async with serve(instance) as http:
        refused = await Api(http, token, transport).call(operation, body, key=key)

    assert refused["failure"]["code"] == "invalid_request", refused
    event = last_event(instance, "invalid_request")
    assert event["action_code"] == f"memory-{operation}"
    assert_holds_no_digest(event)
    assert_absent(
        instance,
        capsys,
        refused,
        *(hashlib.sha256(text.encode()).digest() for text in (GUESSABLE, SECRET)),
    )
    assert_verifies(instance)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("operation", ["recall", "recall-page"])
async def test_a_question_shaped_recall_leaves_no_digest(
    tmp_path: Path,
    transport: str,
    operation: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    query = "Is the gate code 4921?"
    async with serve(instance) as http:
        refused = await Api(http, token, transport).call(
            operation, {"scope": SCOPE, "query": query}
        )

    assert refused["failure"]["detail"]["reason"] == "question_shaped_query", refused
    event = last_event(instance, "invalid_request")
    assert event["action_code"] == f"memory-{operation}"
    assert_holds_no_digest(event)
    assert_absent(instance, capsys, refused, hashlib.sha256(query.encode()).digest())
    assert_verifies(instance)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("scheme", ["Basic", "bearer", "Bearer"])
async def test_a_failed_login_that_presents_no_token_leaves_no_digest(
    tmp_path: Path,
    transport: str,
    scheme: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance = Instance(tmp_path)
    header = f"{scheme} am9uOmh1bnRlcjI="
    path = "recall" if transport == "rest" else "mcp"
    async with serve(instance) as http:
        response = await http.post(
            f"/memory/v2/{path}", json={}, headers={"Authorization": header}
        )

    assert response.status_code == 401
    digest = hashlib.sha256(header.encode())
    ((canonical,),) = instance.rows("SELECT canonical_event FROM audit_events")
    assert_holds_no_digest(json.loads(canonical))
    assert_absent(instance, capsys, response.json(), digest.digest())
    assert_verifies(instance)
