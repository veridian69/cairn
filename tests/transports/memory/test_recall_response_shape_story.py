"""Recall's response shape over both memory transports and the client:
``max_hit_bytes`` returns excerpts only when sent, ``omitted`` is always
present, ``intent`` is validated (with no identifier in the query, lookup
reads like current). Its effects, folding and predecessors are in
``test_recall_pipeline_story``."""

import copy
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from memory_support import SCOPE, Api, Instance, serve
from pydantic import ValidationError

from cairn.authority import memory
from cairn.catalogue.audit import Classification, Scope, ScopeSegment
from cairn.client.errors import RecallFailure
from cairn.client.memory import MemoryClient
from cairn.client.validation import _canonical_size, validate_recall
from cairn.transports.memory.models import RecallBody

_LONG = "The harbour crane ledger lists every lift. " + "Filler words pad it. " * 120
_SHORT = "Harbour note alpha."
_HIT_KEYS = {
    "fact_id",
    "body",
    "scope",
    "classification",
    "trust",
    "valid_from",
    "valid_to",
    "recorded_at",
    "invalidated_at",
    "assertion_id",
    "derived_from",
    "promoted_by",
    "evidence_id",
    "source_principal_id",
    "source_type",
    "relevance_score",
    "has_disagreement",
    "disagreement_context_incomplete",
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _query(**extra: Any) -> dict[str, Any]:
    return {"scope": SCOPE, "query": "harbour crane ledger", **extra}


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_recall_excerpts_only_when_asked_and_always_reports_omitted(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        rest = Api(http, token, "rest")
        for body in (_LONG, _SHORT):
            assert (await api.remember(body))["outcome"] == "committed"

        plain = await api.call("recall", _query())
        assert {hit["body"] for hit in plain["hits"]} == {_LONG, _SHORT}
        assert all(set(hit) == _HIT_KEYS for hit in plain["hits"])
        assert plain["omitted"] == {
            "not_returned": 0,
            "budget_skipped": 0,
            "skipped_higher_ranked": False,
            "folded": [],
            "subject_capped": 0,
            "best_skipped_score": None,
        }
        # The long fact ranks first.
        assert plain["hits"][0]["body"] == _LONG
        long_score = plain["hits"][0]["relevance_score"]

        cut = await api.call("recall", _query(max_hit_bytes=256, intent="lookup"))
        # The hint changes only the reading the result names (v2.0.2).
        assert cut == {
            **await rest.call("recall", _query(max_hit_bytes=256)),
            "intent": "lookup",
        }
        long_hit, short_hit = cut["hits"]
        assert set(short_hit) == _HIT_KEYS
        assert set(long_hit) == (_HIT_KEYS - {"body"}) | {"excerpt", "body_bytes"}
        excerpt = long_hit["excerpt"]
        encoded = _LONG.encode()
        assert long_hit["body_bytes"] == len(encoded)
        assert encoded[excerpt["start"] : excerpt["end"]] == excerpt["text"].encode()
        assert excerpt["text"].startswith("The harbour crane ledger")
        assert excerpt["end"] - excerpt["start"] <= 256
        validate_recall(cut, budget=16384, max_hit_bytes=256)

        # Too small for the long fact whole, enough for its excerpt.
        tight = await api.call("recall", _query(budget=2000))
        assert [hit["body"] for hit in tight["hits"]] == [_SHORT]
        # The skipped long fact's score is the one it shows when returned.
        assert tight["omitted"] == {
            "not_returned": 1,
            "budget_skipped": 1,
            "skipped_higher_ranked": True,
            "folded": [],
            "subject_capped": 0,
            "best_skipped_score": long_score,
        }
        tight_cut = await api.call("recall", _query(budget=2000, max_hit_bytes=256))
        assert len(tight_cut["hits"]) == 2
        assert tight_cut["omitted"]["not_returned"] == 0

        for bad in (
            {"max_hit_bytes": 255},
            {"max_hit_bytes": 65537},
            {"max_hit_bytes": None},
            {"intent": "past"},
            {"intent": None},
        ):
            refused = await api.call("recall", _query(**bad))
            assert refused["failure"]["code"] == "invalid_request", bad


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
@pytest.mark.parametrize("operation", ["recall", "recall-page"])
async def test_the_author_filter_takes_distinct_canonical_ids_and_no_names(
    tmp_path: Path, transport: str, operation: str
) -> None:
    instance = Instance(tmp_path)
    mine, token = instance.add_actor(label="lamplighter")
    theirs, other_token = instance.add_actor(label="harbourmaster")
    async with serve(instance) as http:
        api = Api(http, token, transport)
        assert (await api.remember("Harbour note alpha."))["outcome"] == "committed"
        other = Api(http, other_token, transport)
        assert (await other.remember("Harbour note bravo."))["outcome"] == "committed"

        async def ask(*sent: Any) -> dict[str, Any]:
            extra = {"source_principal_ids": sent[0]} if sent else {}
            return await api.call(operation, _query(**extra))

        async def bodies(*sent: Any) -> set[str]:
            return {hit["body"] for hit in (await ask(*sent))["hits"]}

        # The author's id finds the fact, though its body names no author.
        assert await bodies([str(theirs)]) == {"Harbour note bravo."}
        assert await bodies([str(mine)]) == {"Harbour note alpha."}
        # An empty list, like an empty trust_filters, allows every author.
        both = {"Harbour note alpha.", "Harbour note bravo."}
        assert await bodies() == await bodies([]) == both
        assert await bodies([str(mine), str(theirs)]) == both
        # The field changes no response field.
        assert (await ask([str(theirs)])).keys() == (await ask()).keys()
        assert await bodies([str(uuid4()) for _ in range(16)]) == set()

        for bad in (
            None,
            str(theirs),
            ["harbourmaster"],
            [str(theirs).upper()],
            [theirs.hex],
            [str(theirs), str(theirs)],
            [None],
            [str(uuid4()) for _ in range(17)],
        ):
            refused = await ask(bad)
            assert refused["failure"]["code"] == "invalid_request", bad

        # suggest compares a new observation with every author's facts.
        suggested = await api.call(
            "suggest",
            {
                "scope": SCOPE,
                "observation": "Harbour note alpha.",
                "source_principal_ids": [str(theirs)],
            },
        )
        assert suggested["failure"]["code"] == "invalid_request"


def _client(http: httpx.AsyncClient, instance: Instance) -> MemoryClient:
    return MemoryClient(
        http,
        scope=Scope("acme", (ScopeSegment("repository", "cairn"),)),
        classification=Classification.INTERNAL,
        expected_instance_id=instance.config.instance_id,
    )


@pytest.mark.anyio
async def test_client_round_trip_sends_both_fields_and_exposes_the_answer(
    tmp_path: Path,
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    sent: list[dict[str, Any]] = []

    async def record(request: httpx.Request) -> None:
        if request.url.path == "/memory/v2/recall":
            sent.append(json.loads(request.content))

    async with serve(instance) as http:
        api = Api(http, token)
        for body in (_LONG, _SHORT):
            await api.remember(body)
        http.headers["Authorization"] = f"Bearer {token}"
        http.event_hooks["request"].append(record)
        client = _client(http, instance)
        plain = await client.recall("harbour crane ledger")
        cut = await client.recall(
            "harbour crane ledger", max_hit_bytes=256, intent="current"
        )
        assert len(sent) == 2
        assert "max_hit_bytes" not in sent[0] and "intent" not in sent[0]
        assert sent[1]["max_hit_bytes"] == 256 and sent[1]["intent"] == "current"
        # A local refusal sends nothing.
        for bad in (
            {"max_hit_bytes": 255},
            {"max_hit_bytes": 65537},
            {"max_hit_bytes": True},
            {"intent": "past"},
            {"intent": 1},
        ):
            with pytest.raises(RecallFailure):
                await client.recall("harbour crane ledger", **bad)
        assert len(sent) == 2
    plain_data: Any = plain.data
    cut_data: Any = cut.data
    assert all("body" in hit for hit in plain_data["hits"])
    assert plain_data["omitted"]["not_returned"] == 0
    excerpted = [hit for hit in cut_data["hits"] if "excerpt" in hit]
    assert len(excerpted) == 1 and "body" not in excerpted[0]
    assert excerpted[0]["body_bytes"] == len(_LONG.encode())


def _packet() -> dict[str, Any]:
    return {
        "hits": [],
        "disagreements": [],
        "resolutions": [],
        "budget_consumed": 0,
        "budget_exhausted": False,
        "policy": "lexical-graded/v4",
        "semantic_degraded": False,
    }


def _omitted(not_returned: int, skipped: int, higher: bool) -> dict[str, Any]:
    return {
        "not_returned": not_returned,
        "budget_skipped": skipped,
        "skipped_higher_ranked": higher,
    }


@pytest.mark.anyio
async def test_client_checks_omitted_against_the_packet(tmp_path: Path) -> None:
    # An older server sends no omitted; the client still accepts it.
    assert "omitted" not in validate_recall(_packet(), budget=16384)
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token)
        for body in (_LONG, _SHORT):
            await api.remember(body)
        tight = await api.call("recall", _query(budget=2000))
    best = tight["omitted"]["best_skipped_score"]
    assert tight["omitted"] == {
        **_omitted(1, 1, True),
        "folded": [],
        "subject_capped": 0,
        "best_skipped_score": best,
    }
    # Skipped above the returned hit, so it scores above it.
    assert best > tight["hits"][0]["relevance_score"]
    assert tight["budget_exhausted"]
    assert len(tight["hits"]) == 1
    assert validate_recall(tight, budget=2000) is tight
    empty = _packet()
    # Possible with no hit: nothing skipped and not exhausted; skips and
    # exhausted; eligible facts not returned for a reason other than the
    # budget (a later server's folding), not exhausted.
    for omitted, exhausted in (
        (_omitted(0, 0, False), False),
        (_omitted(2, 2, False), True),
        (_omitted(2, 0, False), False),
    ):
        validate_recall(
            {**empty, "omitted": omitted, "budget_exhausted": exhausted},
            budget=16384,
        )

    # Possible with a hit: relationship context cut alone exhausts the
    # budget with no skip; more facts not returned than skipped. ``tight``
    # is a fused/v1 packet, so its omitted keeps all six keys.
    def selection(omitted: dict[str, Any]) -> dict[str, Any]:
        return {
            **omitted,
            "folded": [],
            "subject_capped": 0,
            "best_skipped_score": best if omitted["budget_skipped"] else None,
        }

    for omitted in (_omitted(0, 0, False), _omitted(3, 1, True)):
        validate_recall({**tight, "omitted": selection(omitted)}, budget=2000)
    # Impossible with no hit: exhausted with nothing skipped (public recall
    # has no other cause without a returned hit); a higher-ranked skip with
    # no hit below it; a skip without exhaustion; more skips than facts not
    # returned; a malformed report.
    for omitted, exhausted in (
        (_omitted(0, 0, False), True),
        (_omitted(2, 0, False), True),
        (_omitted(2, 2, True), True),
        (_omitted(2, 2, True), False),
        (_omitted(1, 1, False), False),
        (_omitted(1, 2, False), True),
        (_omitted(-1, 0, False), False),
        ({"not_returned": 0, "budget_skipped": 0}, False),
    ):
        with pytest.raises(ValueError, match="^(invalid_omitted|object_fields)$"):
            validate_recall(
                {**empty, "omitted": omitted, "budget_exhausted": exhausted},
                budget=16384,
            )
    # Impossible with a hit: a higher-ranked skip with nothing skipped, or a
    # skip while not exhausted.
    for omitted, exhausted in (
        (_omitted(1, 0, True), True),
        (_omitted(1, 1, True), False),
    ):
        with pytest.raises(ValueError, match="^invalid_omitted$"):
            validate_recall(
                {
                    **tight,
                    "omitted": selection(omitted),
                    "budget_exhausted": exhausted,
                },
                budget=2000,
            )


@pytest.mark.anyio
async def test_client_checks_excerpt_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Facts left out at the server's bound on excerpt searching pass the
    client's checks, and a report the server cannot send does not."""
    monkeypatch.setattr(memory, "MAX_EXCERPT_SEARCH_BYTES", 0)
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token)
        for body in (_LONG, _SHORT):
            await api.remember(body)
        packet = await api.call("recall", _query(max_hit_bytes=256))
        http.headers["Authorization"] = f"Bearer {token}"
        client = _client(http, instance)
        data: Any = (
            await client.recall("harbour crane ledger", max_hit_bytes=256)
        ).data
    assert [hit["body"] for hit in packet["hits"]] == [_SHORT]
    best = packet["omitted"]["best_skipped_score"]
    assert data["omitted"]["excerpt_skipped"] == 1
    assert packet["omitted"] == {
        **_omitted(1, 0, True),
        "folded": [],
        "subject_capped": 0,
        "best_skipped_score": best,
        "excerpt_skipped": 1,
    }
    assert best > packet["hits"][0]["relevance_score"]
    assert packet["budget_exhausted"] is False

    def check(cap: int | None = 256, **changes: Any) -> None:
        validate_recall(
            {**packet, "omitted": {**packet["omitted"], **changes}},
            budget=16384,
            max_hit_bytes=cap,
        )

    check()
    for changes in (
        {"excerpt_skipped": 2},  # More than were not returned.
        {"excerpt_skipped": -1},
        {"excerpt_skipped": True},
        {"excerpt_skipped": None},
        {"excerpt_skipped": 0},  # A best score and a rank gap with no skip.
        {"best_skipped_score": None},
    ):
        with pytest.raises(ValueError, match="^invalid_omitted$"):
            check(**changes)
    # Facts with a damaged body are tied to no other count.
    check(unreadable=1)
    for wrong in (-1, True, None, "1"):
        with pytest.raises(ValueError, match="^invalid_omitted$"):
            check(unreadable=wrong)
    # Only a request with max_hit_bytes can have any.
    with pytest.raises(ValueError, match="^invalid_omitted$"):
        check(cap=None)


def _accounted(packet: dict[str, Any]) -> dict[str, Any]:
    """``packet`` with budget_consumed recomputed for its edited hits, so only
    the check under test can refuse it."""
    return {
        **packet,
        "budget_consumed": sum(_canonical_size(hit) for hit in packet["hits"]),
    }


@pytest.mark.anyio
async def test_client_enforces_the_cap_on_both_hit_forms(tmp_path: Path) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    medium = "Quay bollard note. " + "x" * 283
    assert len(medium.encode()) == 302
    async with serve(instance) as http:
        api = Api(http, token)
        await api.remember(_LONG)
        await api.remember(medium)
        # Each packet holds one hit of one form.
        cut = await api.call(
            "recall", {"scope": SCOPE, "query": "filler", "max_hit_bytes": 256}
        )
        whole = await api.call(
            "recall", {"scope": SCOPE, "query": "bollard", "max_hit_bytes": 512}
        )
    (excerpted,) = cut["hits"]
    (body,) = whole["hits"]
    assert "excerpt" in excerpted and body["body"] == medium
    validate_recall(cut, budget=16384, max_hit_bytes=256)
    validate_recall(whole, budget=16384, max_hit_bytes=512)
    # The excerpt form when no cap was sent.
    with pytest.raises(ValueError, match="^object_fields$"):
        validate_recall(cut, budget=16384)
    # The excerpt form longer than the cap that was sent.
    with pytest.raises(ValueError, match="^invalid_excerpt$"):
        validate_recall(cut, budget=16384, max_hit_bytes=200)
    # The body form longer than the cap that was sent.
    with pytest.raises(ValueError, match="^body_over_cap$"):
        validate_recall(whole, budget=16384, max_hit_bytes=256)
    shortened = {**excerpted["excerpt"], "end": excerpted["excerpt"]["end"] - 1}
    for change in (
        {"body_bytes": 65537},
        {"body_bytes": 256},
        {"excerpt": shortened},
    ):
        broken = copy.deepcopy(cut)
        broken["hits"][0].update(change)
        with pytest.raises(ValueError, match="^invalid_excerpt$"):
            validate_recall(_accounted(broken), budget=16384, max_hit_bytes=256)


def test_the_published_hit_forms_are_closed_and_exclusive() -> None:
    fact = {
        "fact_id": "f",
        "scope": SCOPE,
        "classification": "internal",
        "trust": "candidate",
        "assertion_id": None,
        "derived_from": None,
        "promoted_by": None,
        "evidence_id": None,
        "valid_from": None,
        "valid_to": None,
        "recorded_at": "t",
        "invalidated_at": None,
        "source_principal_id": None,
        "source_type": None,
        "relevance_score": 0.5,
        "has_disagreement": False,
        "disagreement_context_incomplete": False,
    }
    excerpt = {"text": "crane", "start": 0, "end": 5}
    packet = {
        "disagreements": [],
        "resolutions": [],
        "budget_consumed": 0,
        "budget_exhausted": False,
        "policy": "p",
        "semantic_degraded": False,
        "omitted": {
            **_omitted(0, 0, False),
            "folded": [],
            "subject_capped": 0,
            "best_skipped_score": None,
        },
        "intent": "current",
    }
    for hit in (
        {**fact, "body": "crane"},
        {**fact, "excerpt": excerpt, "body_bytes": 300},
    ):
        RecallBody.model_validate({**packet, "hits": [hit]})
    for hit in (
        fact,
        {**fact, "body": "crane", "excerpt": excerpt, "body_bytes": 300},
        {**fact, "body": "crane", "body_bytes": 300},
        {**fact, "excerpt": excerpt},
        {**fact, "body_bytes": 300},
        {**fact, "body": None},
        {**fact, "excerpt": excerpt, "body_bytes": None},
        {**fact, "excerpt": excerpt, "body_bytes": 256},
        {**fact, "excerpt": excerpt, "body_bytes": 65537},
        {**fact, "excerpt": {**excerpt, "start": -1}, "body_bytes": 300},
        {**fact, "excerpt": {**excerpt, "text": ""}, "body_bytes": 300},
        {**fact, "excerpt": {"text": "crane", "start": 0}, "body_bytes": 300},
    ):
        with pytest.raises(ValidationError):
            RecallBody.model_validate({**packet, "hits": [hit]})
    # Always sent, so required: a nullable key cannot be left out of either
    # hit form, nor semantic_degraded out of the packet.
    for form in ({"body": "crane"}, {"excerpt": excerpt, "body_bytes": 300}):
        bare = {k: v for k, v in fact.items() if k != "invalidated_at"} | form
        with pytest.raises(ValidationError):
            RecallBody.model_validate({**packet, "hits": [bare]})
    without = {k: v for k, v in packet.items() if k != "semantic_degraded"}
    with pytest.raises(ValidationError):
        RecallBody.model_validate({**without, "hits": [{**fact, "body": "crane"}]})
