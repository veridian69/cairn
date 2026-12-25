"""Data refusals are named to the caller on the memory surface (v2.0.2).

The v2.0.1 rehearsal returned a bare ``invalid_request`` for a second
``correct`` of one fact and for a ``propose`` towards a child scope, which
gave an agent nothing to act on. Each is now a failure packet of its own,
the same on REST and MCP; every other refusal keeps the shared envelope.
"""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from memory_support import REPO, SCOPE, Api, Instance, serve


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _named(result: dict[str, object], reason: str) -> None:
    failure = result["failure"]
    assert isinstance(failure, dict)
    assert set(failure) == {"code", "message", "retry", "correlation_id", "detail"}
    assert (failure["code"], failure["retry"]) == ("invalid_request", "never")
    assert failure["detail"] == {"reason": reason}


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_second_correct_says_the_fact_is_already_withdrawn(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        fact = (await api.remember("The projector bulb is spare."))["result"][
            "fact_ids"
        ][0]
        body = {"fact_ids": [fact], "reason": "Withdrawn."}
        assert (await api.call("correct", body, key=str(uuid4())))[
            "outcome"
        ] == "committed"

        _named(
            await api.call("correct", body, key=str(uuid4())),
            "fact_already_invalidated",
        )

        # remember with supersedes reaches the same refusal, and stores nothing.
        again = await api.call(
            "remember",
            {
                "scope": SCOPE,
                "classification": "internal",
                "facts": [
                    {"body": "The projector bulb is fitted.", "supersedes": [fact]}
                ],
            },
            key=str(uuid4()),
        )
        _named(again, "fact_already_invalidated")


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_fact_cannot_replace_itself_and_the_refusal_stays_unnamed(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        fact = (await api.remember("The door is green."))["result"]["fact_ids"][0]
        refused = await api.call(
            "correct",
            {"fact_ids": [fact], "superseded_by": fact, "reason": "Mixed up."},
            key=str(uuid4()),
        )
        assert refused["failure"]["code"] == "invalid_request"
        assert "detail" not in refused["failure"]
        # Nothing was withdrawn: the fact is still corrected once, by a real one.
        other = (await api.remember("The door is blue."))["result"]["fact_ids"][0]
        assert (
            await api.call(
                "correct",
                {"fact_ids": [fact], "superseded_by": other, "reason": "Repainted."},
                key=str(uuid4()),
            )
        )["outcome"] == "committed"
        # And the ring is refused: the withdrawn fact is no replacement.
        ring = await api.call(
            "correct",
            {"fact_ids": [other], "superseded_by": fact, "reason": "Back again."},
            key=str(uuid4()),
        )
        assert ring["failure"]["code"] == "invalid_request"
        assert "detail" not in ring["failure"]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_proposal_towards_a_child_scope_says_the_target_is_invalid(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor(segments=[])
    async with serve(instance) as http:
        api = Api(http, token, transport)
        source = (await api.remember("Synthetic source", evidence_payload="Measured"))[
            "result"
        ]
        child = {
            "realm": "acme",
            "segments": [REPO, {"kind": "job", "identifier": "nightly"}],
        }
        refused = await api.call(
            "propose",
            {
                "scope": SCOPE,
                "expected_instance_id": str(instance.config.instance_id),
                "proposal_id": str(uuid4()),
                "source_fact_id": source["fact_ids"][0],
                "target_scope": child,
                "reason": "Reuse",
            },
            key=str(uuid4()),
        )
        _named(refused, "invalid_target")


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize(
    ("body", "observed_at", "reason"),
    [
        pytest.param(" \t\n ", None, "invalid_body", id="whitespace"),
        pytest.param("\u200b\u2060", None, "invalid_body", id="format-only"),
        pytest.param("Clear \x1b[2J the screen.", None, "invalid_body", id="escape"),
        pytest.param(
            "The audit is booked.",
            "9999-12-31T23:59:59Z",
            "invalid_validity",
            id="far-future",
        ),
    ],
)
async def test_a_refused_write_says_whether_the_body_or_the_date_was_at_fault(
    tmp_path: Path, transport: str, body: str, observed_at: str | None, reason: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    request: dict[str, object] = {
        "scope": SCOPE,
        "classification": "internal",
        "facts": [{"body": body}],
    }
    if observed_at is not None:
        request["observed_at"] = observed_at
    async with serve(instance) as http:
        api = Api(http, token, transport)
        _named(await api.call("remember", request, key=str(uuid4())), reason)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize(
    "descriptor",
    [
        pytest.param({"subject": "the \x1b[2J screen"}, id="subject"),
        pytest.param({"questions": ["Where is the \u202ekiln?"]}, id="question"),
        pytest.param({"identifiers": ["invoice \u202egnp.exe"]}, id="identifier"),
    ],
)
async def test_descriptor_text_a_body_may_not_hold_is_named_after_the_write_grant(
    tmp_path: Path, transport: str, descriptor: dict[str, object]
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    _, reader = instance.add_actor(operations=["retrieve"])
    request = {
        "scope": SCOPE,
        "classification": "internal",
        "facts": [{"body": "The kiln is in hall B.", **descriptor}],
    }
    async with serve(instance) as http:
        _named(
            await Api(http, token, transport).call(
                "remember", request, key=str(uuid4())
            ),
            "invalid_descriptor_text",
        )
        denied = await Api(http, reader, transport).call(
            "remember", request, key=str(uuid4())
        )
        assert denied["failure"]["code"] == "authorisation_denied"
        assert "detail" not in denied["failure"]
    assert instance.rows("SELECT COUNT(*) FROM facts") == [(0,)]


@pytest.mark.anyio
async def test_a_body_of_one_private_use_glyph_is_text_and_an_empty_one_is_the_wire(
    tmp_path: Path,
) -> None:
    """The blank rule is separators, controls and format characters only;
    an empty string never reaches it, being refused by the request schema."""
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, "rest")
        glyph = await api.call(
            "remember",
            {
                "scope": SCOPE,
                "classification": "internal",
                "facts": [{"body": "\ue0b0"}],
            },
            key=str(uuid4()),
        )
        assert glyph["outcome"] == "committed"
        empty = await api.call(
            "remember",
            {"scope": SCOPE, "classification": "internal", "facts": [{"body": ""}]},
            key=str(uuid4()),
        )
        assert empty["failure"]["code"] == "invalid_request"
        assert empty["failure"].get("detail", {}).get("reason") is None


BEYOND_UTC = [
    pytest.param("0001-01-01T00:30:00+01:00", id="before"),
    pytest.param("9999-12-31T23:30:00-01:00", id="after"),
]
TIMES = ["observed_at", "valid_from", "valid_to"]


def _write_with(field: str, value: str) -> dict[str, Any]:
    fact: dict[str, Any] = {"body": "The audit is booked."}
    request: dict[str, Any] = {
        "scope": SCOPE,
        "classification": "internal",
        "facts": [{"body": "The hall is free."}, fact],
    }
    (request if field == "observed_at" else fact)[field] = value
    return request


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("field", TIMES)
@pytest.mark.parametrize("value", BEYOND_UTC)
async def test_a_time_utc_cannot_represent_is_invalid_validity(
    tmp_path: Path, transport: str, field: str, value: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    _, reader = instance.add_actor(operations=["retrieve"])
    async with serve(instance) as http:
        request = _write_with(field, value)
        _named(
            await Api(http, token, transport).call(
                "remember", request, key=str(uuid4())
            ),
            "invalid_validity",
        )
        # Named only once the write grant is proven, as every data refusal is.
        denied = await Api(http, reader, transport).call(
            "remember", request, key=str(uuid4())
        )
        assert denied["failure"]["code"] == "authorisation_denied"
    assert instance.rows("SELECT COUNT(*) FROM facts") == [(0,)]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("field", TIMES)
@pytest.mark.parametrize("value", BEYOND_UTC)
async def test_v1_ingest_answers_such_a_time_with_the_bare_refusal(
    tmp_path: Path, transport: str, field: str, value: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    body = {**_write_with(field, value), "source_type": "agent-claim"}
    key = str(uuid4())
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    async with serve(instance) as http:
        if transport == "rest":
            response = await http.post(
                "/v1/ingest", json=body, headers={**headers, "Idempotency-Key": key}
            )
            assert response.status_code == 400
            failure = response.json()["failure"]
        else:
            response = await http.post(
                "/v1/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "ingest",
                        "arguments": {**body, "idempotency_key": key},
                    },
                },
            )
            text = response.json()["result"]["content"][0]["text"]
            failure = json.loads(text)["failure"]
    assert (failure["code"], failure["retry"]) == ("invalid_request", "never")
    assert "detail" not in failure


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("field", TIMES)
@pytest.mark.parametrize("value", BEYOND_UTC)
async def test_a_prepared_turn_refuses_such_a_time_too(
    tmp_path: Path, transport: str, field: str, value: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    turn = {"turn_id": str(uuid4()), "attempt_id": str(uuid4())}
    context = {
        "scope": SCOPE,
        "session_id": str(uuid4()),
        "expected_instance_id": str(instance.config.instance_id),
    }
    async with serve(instance) as http:
        api = Api(http, token, transport)
        await api.call(
            "session-open", {**context, "classification": "internal"}, key=str(uuid4())
        )
        begun = await api.call("turn-begin", {**context, **turn}, key=str(uuid4()))
        assert begun["outcome"] == "committed"
        refused = await api.call(
            "turn-prepare",
            {
                **context,
                **turn,
                "response": "Booked.",
                "observations": [{"body": "The audit is booked.", field: value}],
            },
            key=str(uuid4()),
        )
        assert refused["failure"]["code"] == "invalid_request"
