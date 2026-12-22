"""Recall's ``detail`` option: a brief hit is its whole hit with only the ID,
the text, the trust and the markers that apply, and nothing else of the
answer goes missing. Without the option the answer is unchanged."""

import copy
import json
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from memory_support import SCOPE, Api, Instance, serve

from cairn.catalogue.audit import Classification, Scope, ScopeSegment
from cairn.client.cli_input import parse
from cairn.client.command_io import CommandInputError
from cairn.client.errors import RecallFailure
from cairn.client.memory import MemoryClient
from cairn.client.validation import _canonical_size, validate_recall

_QUERY = "harbour crane ledger originally kept in room"
_LONG = "The harbour crane ledger lists every lift. " + "Filler words pad it. " * 60
_ALWAYS = {"fact_id", "trust", "body", "excerpt", "body_bytes"}
_WHEN_SET = {"valid_from", "valid_to", "invalidated_at", "superseded_by"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _briefed(hit: dict[str, Any]) -> dict[str, Any]:
    brief = {name: hit[name] for name in _ALWAYS if name in hit}
    brief |= {name: hit[name] for name in _WHEN_SET if hit.get(name) is not None}
    if hit["has_disagreement"]:
        brief["has_disagreement"] = True
    if hit["classification"] == "restricted":
        brief["classification"] = "restricted"
    return brief


async def _seed(api: Api) -> dict[str, str]:
    """A replaced fact, a time-limited one, a disputed pair, a long one."""

    async def save(body: str, **fact: Any) -> str:
        done = await api.remember(body, facts=[{"body": body, **fact}])
        assert done.get("outcome") == "committed", done
        identity = done["result"]["fact_ids"][0]
        assert isinstance(identity, str)
        return identity

    ids = {"old": await save("Harbour crane ledger is kept in room 4.")}
    ids["new"] = await save(
        "Harbour crane ledger is kept in room 9.", supersedes=[ids["old"]]
    )
    ids["limited"] = await save(
        "Harbour crane ledger clerk is on duty until Friday.",
        valid_from="2026-09-01T00:00:00.000000Z",
        valid_to="2039-09-11T00:00:00.000000Z",
    )
    ids["left"] = await save("Harbour crane ledger closes at noon.")
    ids["right"] = await save("Harbour crane ledger closes at dusk today.")
    ids["long"] = await save(_LONG)
    linked = await api.call(
        "disagree",
        {
            "scope": SCOPE,
            "left_fact_id": ids["left"],
            "right_fact_id": ids["right"],
            "classification": "internal",
            "reason": "Two closing times.",
        },
        key=str(uuid4()),
    )
    assert linked["outcome"] == "committed", linked
    return ids


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_brief_answer_is_the_whole_one_with_short_hits(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        ids = await _seed(api)
        extras: list[dict[str, Any]] = [
            {},
            {"intent": "history"},
            {"max_hit_bytes": 256},
        ]
        for extra in extras:
            body: dict[str, Any] = {"scope": SCOPE, "query": _QUERY, **extra}
            whole = await api.call("recall", body)
            brief = await api.call("recall", {**body, "detail": "brief"})
            assert brief["hits"] == [_briefed(hit) for hit in whole["hits"]]
            assert len(whole["disagreements"]) == 1
            consumed = sum(_canonical_size(hit) for hit in brief["hits"])
            assert brief == {
                **whole,
                "hits": brief["hits"],
                "disagreements": [],
                "resolutions": [],
                "budget_consumed": consumed,
            }
            validate_recall(
                brief,
                budget=16384,
                max_hit_bytes=extra.get("max_hit_bytes"),
                intent=extra.get("intent"),
                detail="brief",
            )
            hits = {hit["fact_id"]: hit for hit in brief["hits"]}
            assert hits[ids["old"]]["superseded_by"] == ids["new"]
            assert "invalidated_at" in hits[ids["old"]]
            assert set(hits[ids["new"]]) == {"fact_id", "trust", "body"}
            assert hits[ids["limited"]]["valid_to"] == "2039-09-11T00:00:00.000000Z"
            assert hits[ids["left"]]["has_disagreement"] is True
            assert hits[ids["right"]]["has_disagreement"] is True
            assert ("excerpt" in hits[ids["long"]]) == ("max_hit_bytes" in extra)
        # The audit names what was disclosed: the replaced fact's ID as a hit,
        # and none that only a whole record lists.
        current = {"scope": SCOPE, "query": _QUERY, "intent": "current"}
        await api.call("recall", {**current, "detail": "brief"})
        named = [
            json.loads(event if isinstance(event, str) else bytes(event))
            for (event,) in instance.rows(
                "SELECT canonical_event FROM audit_events "
                "WHERE action_code='memory-recall'"
            )
        ]
        assert sum(ids["old"] in json.dumps(event) for event in named) == 6


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_brief_hit_says_when_its_fact_is_restricted(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        for level in ("public", "internal", "restricted"):
            body = f"Harbour crane ledger, {level} copy."
            done = await api.remember(
                body, facts=[{"body": body}], classification=level
            )
            assert done.get("outcome") == "committed", done
        request = {"scope": SCOPE, "query": _QUERY}
        whole = await api.call("recall", request)
        brief = await api.call("recall", {**request, "detail": "brief"})
    assert brief["hits"] == [_briefed(hit) for hit in whole["hits"]]
    validate_recall(brief, budget=16384, detail="brief")
    shown = {hit["body"]: hit.get("classification") for hit in brief["hits"]}
    assert shown == {
        "Harbour crane ledger, public copy.": None,
        "Harbour crane ledger, internal copy.": None,
        "Harbour crane ledger, restricted copy.": "restricted",
    }


@pytest.mark.anyio
async def test_the_budget_counts_what_a_brief_answer_sends(tmp_path: Path) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token)
        await _seed(api)
        body = {"scope": SCOPE, "query": _QUERY, "detail": "brief"}
        everything = await api.call("recall", body)
        returned = []
        for budget in range(100, everything["budget_consumed"], 40):
            tight = await api.call("recall", {**body, "budget": budget})
            validate_recall(tight, budget=budget, detail="brief")
            returned.append(len(tight["hits"]))
            eligible = sum("superseded_by" not in hit for hit in tight["hits"])
            omitted = tight["omitted"]
            assert eligible + omitted["not_returned"] == 5, budget
            assert tight["budget_exhausted"] is (len(tight["hits"]) < 6), budget
        assert returned[0] == 0 and returned[-1] < 6
        exact = {**body, "budget": everything["budget_consumed"]}
        assert (await api.call("recall", exact))["hits"] == everything["hits"]
        whole = await api.call("recall", {**body, "budget": 1200} | {"detail": "brief"})
        plain = await api.call(
            "recall", {"scope": SCOPE, "query": _QUERY, "budget": 1200}
        )
        assert len(whole["hits"]) > len(plain["hits"])


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_detail_is_refused_where_it_means_nothing(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        body = {"scope": SCOPE, "query": _QUERY}
        for name, value in (
            ("recall", None),
            ("recall", "full"),
            ("recall", True),
            ("recall-page", "brief"),
        ):
            refused = await api.call(name, {**body, "detail": value})
            assert refused["failure"]["code"] == "invalid_request", (name, value)


@pytest.mark.anyio
async def test_client_asks_for_and_checks_a_brief_answer(tmp_path: Path) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        ids = await _seed(Api(http, token))
        sent: list[dict[str, Any]] = []

        async def forward(request: httpx.Request) -> httpx.Response:
            sent.append(json.loads(request.content))
            reply = await http.post(
                request.url.path, content=request.content, headers=request.headers
            )
            return httpx.Response(reply.status_code, content=reply.content)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(forward),
            base_url="http://127.0.0.1",
            headers={"Authorization": f"Bearer {token}"},
        ) as wire:
            client = MemoryClient(
                wire,
                scope=Scope("acme", (ScopeSegment("repository", "cairn"),)),
                classification=Classification.INTERNAL,
            )
            packet = await client.recall(_QUERY, detail="brief")
            await client.recall(_QUERY)
            with pytest.raises(RecallFailure) as refused:
                await client.recall(_QUERY, detail="full")
        assert refused.value.failure.code == "invalid_detail"
        assert [body.get("detail") for body in sent] == ["brief", None]
        assert "detail" not in sent[1]
        assert len(packet.data["hits"]) == 6  # type: ignore[arg-type]

        good = await Api(http, token).call(
            "recall", {"scope": SCOPE, "query": _QUERY, "detail": "brief"}
        )
    validate_recall(good, budget=16384, detail="brief")
    with pytest.raises(ValueError):
        validate_recall(good, budget=16384)
    old = next(i for i, h in enumerate(good["hits"]) if h["fact_id"] == ids["old"])

    def broken(index: int, **change: Any) -> dict[str, Any]:
        packet = copy.deepcopy(good)
        hit = packet["hits"][index]
        for name, value in change.items():
            hit.pop(name, None)
            if value is not None:
                hit[name] = value
        packet["budget_consumed"] = sum(_canonical_size(h) for h in packet["hits"])
        return packet

    validate_recall(broken(old), budget=16384, detail="brief")
    for bad in (
        broken(old, superseded_by=None),
        broken(old, invalidated_at=None),
        broken(old, superseded_by=ids["left"]),
        broken(0, has_disagreement=False),
        broken(0, classification="internal"),
        broken(0, trust=None),
        broken(0, trust="certain"),
        broken(0, relevance_score=0.5),
        broken(0, valid_to="Friday"),
        {**good, "budget_consumed": good["budget_consumed"] + 1},
        {k: v for k, v in good.items() if k != "omitted"},
    ):
        with pytest.raises(ValueError):
            validate_recall(bad, budget=16384, detail="brief")


def test_cli_takes_detail_on_recall_only() -> None:
    assert parse("recall", BytesIO(b'{"query":"x","detail":"brief"}')).detail == "brief"
    assert parse("recall", BytesIO(b'{"query":"x"}')).detail is None
    for command, raw in (
        ("recall", b'{"query":"x","detail":"full"}'),
        ("recall", b'{"query":"x","detail":null}'),
        ("recall-page", b'{"query":"x","detail":"brief"}'),
        ("arrive", b'{"query":"x","detail":"brief"}'),
    ):
        with pytest.raises(CommandInputError):
            parse(command, BytesIO(raw))
