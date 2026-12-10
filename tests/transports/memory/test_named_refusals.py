"""Data refusals are named to the caller on the memory surface (v2.0.2).

The v2.0.1 rehearsal returned a bare ``invalid_request`` for a second
``correct`` of one fact and for a ``propose`` towards a child scope, which
gave an agent nothing to act on. Each is now a failure packet of its own,
the same on REST and MCP; every other refusal keeps the shared envelope.
"""

from pathlib import Path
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
