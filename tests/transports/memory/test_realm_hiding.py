"""I-105: no memory-surface operation tells a caller whether a realm exists.

The walk follows ``OPERATIONS`` and every scope field of each request model,
so a new operation, or a new scope on an old one, fails here until it has a
request below. Answers are compared, and the statements sent to the database
before each; response times are not.
"""

import json
from pathlib import Path
from typing import Any, get_args
from uuid import uuid4

import pytest
from httpx import AsyncClient, Response
from memory_support import REPO, SCOPE, Api, Instance, serve
from support import served

from cairn.catalogue import postgres_store
from cairn.catalogue.timestamps import canonical_timestamp
from cairn.transports.memory.operations import OPERATIONS
from cairn.transports.v1.operations import OperationEntry
from cairn.transports.v1.requests import ScopeBody

# Of one length, so that a response header cannot differ by the name alone.
ABSENT, UNGRANTED = "absent-realm", "hidden-realm"
SCOPE_INDEX = "INSERT INTO audit_scope_index"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def add_realm(instance: Instance, realm: str) -> None:
    with instance.write() as con:
        con.execute(
            "INSERT INTO realms (realm_id, created_at) VALUES (?, ?)",
            (realm, canonical_timestamp(instance.clock())),
        )
        con.execute(
            "INSERT INTO audit_heads (chain_kind, chain_identity, last_sequence, "
            "last_hash) VALUES ('realm', ?, 0, ?)",
            (realm, bytes(32)),
        )


def scope_fields(entry: OperationEntry) -> list[str]:
    assert entry.request is not None
    fields = [
        name
        for name, field in entry.request.model_fields.items()
        if ScopeBody in (field.annotation, *get_args(field.annotation))
    ]
    # A realm the walk would not reach (nested, or outside a scope) fails here.
    schema = json.dumps(entry.request.model_json_schema())
    assert schema.count('"#/$defs/ScopeBody"') == len(fields), entry.tool
    assert schema.count('"realm": {') == 1, entry.tool
    return fields


async def requests(api: Api) -> dict[str, dict[str, Any]]:
    """One request per operation, naming the caller's own real objects, so
    that only the realm under test can refuse it."""

    async def committed(name: str, body: dict[str, Any]) -> dict[str, Any]:
        value = await api.call(name, body, key=str(uuid4()))
        assert value.get("outcome") == "committed", (name, value)
        result = value["result"]
        assert isinstance(result, dict)
        return result

    saved = await api.remember("The first synthetic fact", evidence_payload="Source")
    left = saved["result"]["fact_ids"][0]
    evidence = saved["result"]["evidence_id"]
    right = (await api.remember("The second synthetic fact"))["result"]["fact_ids"][0]
    identity = {"scope": SCOPE, "classification": "internal"}
    instance_id = (await api.call("diagnose", identity))["instance_id"]
    here = {"scope": SCOPE, "expected_instance_id": instance_id}
    session = {**here, "session_id": str(uuid4())}
    turn = {**session, "turn_id": str(uuid4())}
    attempt = {**turn, "attempt_id": str(uuid4())}
    proposal = {**here, "proposal_id": str(uuid4())}
    disagree = {
        "scope": SCOPE,
        "left_fact_id": left,
        "right_fact_id": right,
        "classification": "internal",
        "reason": "Synthetic disagreement",
    }
    propose = {
        **proposal,
        "source_fact_id": left,
        "target_scope": {**SCOPE, "segments": []},
        "reason": "Synthetic proposal",
    }
    disagreement = (await committed("disagree", disagree))["relationship_id"]
    await committed("propose", propose)
    await committed("session-open", {**session, "classification": "internal"})
    await committed("turn-begin", attempt)
    visit = (await committed("visit-issue", session))["visit_id"]
    return {
        "suggest": {**here, "observation": "The first synthetic fact"},
        "diagnose": identity,
        "remember": {
            "scope": SCOPE,
            "classification": "internal",
            "facts": [{"body": "A synthetic replacement", "supersedes": [left]}],
        },
        "recall": {"scope": SCOPE, "query": "synthetic fact"},
        "recall-page": {"scope": SCOPE, "query": "synthetic fact"},
        "evidence-window": {"scope": SCOPE, "evidence_id": evidence, "query": "Source"},
        "history": {"scope": SCOPE, "fact_id": left},
        "disagree": disagree,
        "resolve": {
            "scope": SCOPE,
            "disagreement_id": disagreement,
            "evidence_id": evidence,
            "selected_fact_id": left,
            "reason": "Synthetic judgement",
        },
        "correct": {
            "scope": SCOPE,
            "fact_ids": [left],
            "reason": "Synthetic correction",
        },
        "session-open": {**session, "classification": "internal"},
        "turn-begin": attempt,
        "turn-prepare": {**attempt, "response": "Synthetic", "observations": []},
        "turn-commit": turn,
        "turn-abandon": {**turn, "reason": "Synthetic interruption"},
        "session-read": session,
        "visit-issue": session,
        "visit-acknowledge": {**session, "visit_id": visit},
        "propose": propose,
        "proposal-list": here,
        "proposal-read": proposal,
        "proposal-accept": {
            **proposal,
            "evidence_id": evidence,
            "target_classification": "internal",
        },
        "proposal-reject": {**proposal, "reason": "Synthetic rejection"},
    }


async def send(
    http: AsyncClient,
    token: str,
    transport: str,
    entry: OperationEntry,
    body: dict[str, Any],
    key: str,
) -> Response:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if transport == "rest":
        if entry.mutation:
            headers["Idempotency-Key"] = key
        return await http.post(entry.path, json=body, headers=headers)
    return await http.post(
        "/memory/v2/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": entry.tool,
                "arguments": {**body, "idempotency_key": key}
                if entry.mutation
                else body,
            },
        },
    )


def public(response: Response, transport: str, realm: str) -> dict[str, Any]:
    """Everything the caller sees, less this request's own correlation ID
    and the realm name it sent."""
    correlation = response.headers["x-correlation-id"]

    def neutral(text: str) -> str:
        return text.replace(correlation, "<correlation>").replace(realm, "<realm>")

    document = json.loads(neutral(response.text))
    if transport == "mcp":
        (item,) = document["result"]["content"]
        document["body"] = json.loads(item["text"])
    else:
        document = {"body": document}
    return {
        "status": response.status_code,
        "headers": {k: neutral(v) for k, v in response.headers.items() if k != "date"},
        **document,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_no_operation_says_whether_a_realm_exists(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    add_realm(instance, UNGRANTED)
    _, token = instance.add_actor(segments=[])
    async with serve(instance) as http:
        api = Api(http, token)
        bodies = await requests(api)
        assert set(bodies) == {entry.tool for entry in OPERATIONS}
        used = str(uuid4())
        assert (await api.remember("A saved fact", key=used))["outcome"] == "committed"
        leaks = []
        for entry in OPERATIONS:
            fields = scope_fields(entry)
            assert "scope" in fields, entry.tool
            for field in fields:
                # A fresh key, the same key again, and one a write already holds.
                fresh = {ABSENT: str(uuid4()), UNGRANTED: str(uuid4())}
                for attempt in ("first", "again", "used"):
                    seen = {}
                    for realm in (ABSENT, UNGRANTED):
                        response = await send(
                            http,
                            token,
                            transport,
                            entry,
                            {
                                **bodies[entry.tool],
                                field: {"realm": realm, "segments": [REPO]},
                            },
                            used if attempt == "used" else fresh[realm],
                        )
                        seen[realm] = public(response, transport, realm)
                    case = (entry.tool, field, attempt)
                    if seen[ABSENT] != seen[UNGRANTED]:
                        leaks.append((case, seen[ABSENT], seen[UNGRANTED]))
                        continue
                    # The realm decided it, not a malformed request.
                    body = seen[ABSENT]["body"]
                    if entry.tool == "diagnose":
                        assert not any(body["permissions"].values()), body
                    else:
                        assert body["failure"]["code"] == (
                            "authorisation_denied"
                            if field == "scope"
                            else "invalid_request"
                        ), (case, body)
        assert [case for case, _, _ in leaks] == [], leaks
    reasons = {
        json.loads(event)["reason_code"]
        for (event,) in instance.rows(
            "SELECT canonical_event FROM audit_events WHERE chain_kind = 'instance'"
        )
        if json.loads(event)["action_code"] == "ingest"
    }
    assert reasons == {"realm_not_found", "ingest_grant_not_held"}


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_no_operation_does_more_work_for_a_realm_that_exists(
    tmp_path: Path, transport: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = Instance(tmp_path)
    add_realm(instance, UNGRANTED)
    _, token = instance.add_actor(segments=[])
    statements: list[str] = []
    transmit = postgres_store._send

    def recorded(pgconn: Any, text: bytes, *args: Any) -> Any:
        # The request's own statements, not those of the server's workers.
        if served._DRIVING.get() is instance.handle:
            statements.append(bytes(text).decode())
        return transmit(pgconn, text, *args)

    async with serve(instance) as http:
        bodies = await requests(Api(http, token))
        assert set(bodies) == {entry.tool for entry in OPERATIONS}
        monkeypatch.setattr(postgres_store, "_send", recorded)
        counts, uneven = {}, []
        for entry in OPERATIONS:
            body = bodies[entry.tool]
            variants = {"known": body}
            if "session_id" in body:
                # A session nobody opened is refused at another check.
                variants["unknown"] = {**body, "session_id": str(uuid4())}
            for field in scope_fields(entry):
                for variant, request in variants.items():
                    seen = {}
                    for realm in (ABSENT, UNGRANTED):
                        statements.clear()
                        await send(
                            http,
                            token,
                            transport,
                            entry,
                            {**request, field: {"realm": realm, "segments": [REPO]}},
                            str(uuid4()),
                        )
                        seen[realm] = list(statements)
                    case = (entry.tool, field, variant)
                    counts[case] = (len(seen[ABSENT]), len(seen[UNGRANTED]))
                    assert all(counts[case]), case
                    if entry.tool == "diagnose":
                        # The one known difference: its event goes to the chain
                        # of a realm that exists, which indexes the scope. The
                        # instance chain may hold no scope.
                        index = [s for s in seen[UNGRANTED] if SCOPE_INDEX in s]
                        assert len(index) == 1, index
                        seen[UNGRANTED].remove(index[0])
                    if seen[ABSENT] != seen[UNGRANTED]:
                        uneven.append((case, *counts[case]))
    print(*counts.items(), sep="\n")
    assert uneven == []
