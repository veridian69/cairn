"""What a remember returns: the short receipt, the full one, and which
submitted fact each returned ID belongs to."""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from memory_support import REALM, SCOPE, Api, Instance, serve

from cairn.transports.memory.contracts import manifest_document

SHORT = {"outcome", "result", "audit_sequence"}
FULL = {"outcome", "result", "mutation_receipt", "audit_receipt"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _request(*facts: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "scope": SCOPE,
        "classification": "internal",
        "facts": list(facts),
        **extra,
    }


def _bodies(instance: Instance) -> dict[str, str]:
    return dict(instance.rows("SELECT fact_id, body FROM facts"))


def _published(document: dict[str, Any]) -> None:
    (tool,) = [t for t in manifest_document()["tools"] if t["name"] == "remember"]
    Draft202012Validator(tool["outputSchema"]).validate(document)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_the_receipt_is_short_unless_full_receipts_are_asked_for(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    plain = _request({"body": "The quartz oven runs at 450 degrees."})
    key = str(uuid4())
    async with serve(instance) as http:
        api = Api(http, token, transport)
        short = await api.call("remember", plain, key=key)
        # full_receipts is outside the idempotency digest: the retry that asks
        # for them is a replay, neither a conflict nor a second write.
        full = await api.call("remember", {**plain, "full_receipts": True}, key=key)
        evidenced = await api.call(
            "remember",
            _request(
                {"body": "The oven has two doors."}, evidence_payload="Two doors."
            ),
            key=str(uuid4()),
        )
    for document in (short, full, evidenced):
        _published(document)

    assert short["outcome"] == "committed" and set(short) == SHORT
    assert set(short["result"]) == {"fact_ids", "fact_indexes"}
    # The point of the short form is an agent's context on every write.
    assert len(json.dumps(short, separators=(",", ":"))) < 160

    assert full["outcome"] == "replayed" and set(full) == FULL
    assert set(full["result"]) == {
        "assertion_id",
        "fact_ids",
        "fact_indexes",
        "evidence_id",
    }
    assert full["result"]["fact_ids"] == short["result"]["fact_ids"]
    # An evidence ID is not found through the fact, so the short form keeps it.
    ((evidence_id,),) = instance.rows("SELECT evidence_id FROM evidence_records")
    assert evidenced["result"]["evidence_id"] == evidence_id
    assert instance.rows("SELECT count(*) FROM facts") == [(2,)]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_audit_sequence_finds_the_event_of_the_write(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    _, auditor = instance.add_actor(operations=["audit-read"], segments=[])
    body = _request({"body": "The quartz oven runs at 450 degrees."})
    key = str(uuid4())
    async with serve(instance) as http:
        api = Api(http, token, transport)
        saved = await api.call("remember", body, key=key)
        again = await api.call("remember", {**body, "full_receipts": True}, key=key)
        response = await http.post(
            "/v1/read-audit-events",
            json={
                "realm_id": REALM,
                "scope_prefix": [],
                "after_sequence": saved["audit_sequence"] - 1,
                "limit": 1,
            },
            headers={"Authorization": f"Bearer {auditor}"},
        )
    (event,) = response.json()["events"]
    assert event["sequence"] == saved["audit_sequence"]
    assert event["affected_fact_ids"] == saved["result"]["fact_ids"]
    assert event["mutation_id"] == again["mutation_receipt"]["mutation_id"]
    assert event["command_digest"] == again["mutation_receipt"]["command_digest"]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_each_id_names_its_submitted_fact_on_commit_and_on_replay(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    bodies = [f"Kiln {n} is in hall {n}." for n in range(12)]
    request = _request(*({"body": body} for body in bodies))
    key = str(uuid4())
    async with serve(instance) as http:
        api = Api(http, token, transport)
        first = await api.call("remember", request, key=key)
        again = await api.call("remember", request, key=key)
        full = await api.call("remember", {**request, "full_receipts": True}, key=key)
    # What is stored, now as by every earlier release: the IDs sorted, with
    # nothing about their order. The replay has to get it from elsewhere.
    ((raw,),) = instance.rows("SELECT result_bytes FROM idempotency_records")
    stored = json.loads(bytes(raw))["result"]
    assert set(stored) == {"assertion_id", "fact_ids", "evidence_id"}
    assert stored["fact_ids"] == sorted(stored["fact_ids"])

    saved = _bodies(instance)
    assert [first["outcome"], again["outcome"]] == ["committed", "replayed"]
    for result in (first["result"], again["result"], full["result"]):
        assert sorted(result["fact_ids"]) == stored["fact_ids"]
        assert result["fact_indexes"] == list(range(12))
        for fact_id, index in zip(
            result["fact_ids"], result["fact_indexes"], strict=True
        ):
            assert saved[fact_id] == bodies[index]


@pytest.mark.anyio
async def test_identical_facts_get_no_index_and_any_difference_gives_one(
    tmp_path: Path,
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    key = str(uuid4())
    async with serve(instance) as http:
        api = Api(http, token)
        (old,) = (await api.remember("Hall B is shut."))["result"]["fact_ids"]
        same = {"body": "Hall B is open."}
        request = _request(
            same,
            {**same, "identifiers": ["hall-b"]},
            {**same, "supersedes": [old]},
            same,
            {**same, "valid_to": "2027-01-01T00:00:00.000000Z"},
            {**same, "subject": "hall B"},
            full_receipts=True,
        )
        first = await api.call("remember", request, key=key)
        again = await api.call("remember", request, key=key)
    _published(first)
    result = first["result"]
    assert result["fact_indexes"] == [1, 2, 4, 5, None, None]
    by_index = dict(zip(result["fact_indexes"], result["fact_ids"], strict=True))
    assert result["supersessions"] == [{"fact_id": by_index[2], "supersedes": [old]}]
    assert instance.rows("SELECT fact_id FROM facts WHERE valid_to IS NOT NULL") == [
        (by_index[4],)
    ]
    described = dict(instance.rows("SELECT fact_id, descriptor FROM fact_descriptors"))
    assert json.loads(bytes(described[by_index[1]]))["identifiers"] == ["hall-b"]
    assert json.loads(bytes(described[by_index[5]]))["subject"] == "hall B"
    assert again["outcome"] == "replayed"
    assert again["result"] == result


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_refusal_is_the_same_with_and_without_full_receipts(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    key = str(uuid4())
    async with serve(instance) as http:
        api = Api(http, token, transport)
        await api.remember("The quartz oven runs at 450 degrees.", key=key)
        refusals = [
            (await api.remember("Another fact.", key=key, **extra))["failure"]
            for extra in ({}, {"full_receipts": True})
        ]
        mistyped = await api.remember("Another fact.", full_receipts="yes")
    for refusal in refusals:
        assert refusal.pop("correlation_id")
        assert refusal["code"] == "idempotency_conflict"
    assert refusals[0] == refusals[1]
    assert mistyped["failure"]["detail"]["field_path"] == "full_receipts"
