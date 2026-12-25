"""Recall's fused pipeline over both memory transports and the client:
near duplicates are folded and named in ``omitted.folded``, ``history``
intent shows a hit's predecessors flagged ``superseded_by``, ``lookup``
puts an identifier match first, and the client still accepts a packet
from a server older than these fields."""

import copy
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from memory_support import SCOPE, Api, Instance, serve
from pydantic import ValidationError

from cairn.authority.memory_types import RELEVANT_POLICY
from cairn.authority.recall_pipeline import fused_policies
from cairn.catalogue.audit import Classification, Scope, ScopeSegment
from cairn.client import MemoryClient, RecallFailure
from cairn.client.validation import _canonical_size, validate_recall
from cairn.transports.memory.models import (
    MemoryFactBody,
    OmittedBody,
    RecallExcerptHitBody,
    RecallFactBody,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _query(query: str, **extra: Any) -> dict[str, Any]:
    return {"scope": SCOPE, "query": query, **extra}


async def _one(api: Api, body: str, **extra: Any) -> str:
    saved = await api.remember(body, **extra)
    assert saved["outcome"] == "committed", saved
    (identity,) = saved["result"]["fact_ids"]
    assert isinstance(identity, str)
    return identity


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_a_near_duplicate_by_the_same_writer_is_folded_and_named(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        first = await _one(api, "The harbour crane lifts forty tonnes.")
        second = await _one(api, "The harbour crane lifts forty tonnes.")
        other = await _one(api, "The harbour office opens at eight.")
        recalled = await api.call("recall", _query("harbour crane"))
    (kept,) = [hit["fact_id"] for hit in recalled["hits"] if hit["fact_id"] != other]
    assert {kept, *recalled["omitted"]["folded"]} == {first, second}
    assert recalled["omitted"] == {
        "not_returned": 1,
        "budget_skipped": 0,
        "skipped_higher_ranked": False,
        "folded": [({first, second} - {kept}).pop()],
        "subject_capped": 0,
        # A folded fact is not a budget skip, so it gives no score.
        "best_skipped_score": None,
    }
    assert recalled["policy"].startswith("fused/v1: ")
    validate_recall(recalled, budget=16384)


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_history_intent_shows_the_predecessor_after_its_successor(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        rest = Api(http, token, "rest")
        old = await _one(api, "The harbour crane lifts forty tonnes.")
        facts = [{"body": "The harbour crane lifts fifty tonnes.", "supersedes": [old]}]
        saved = await api.call(
            "remember",
            {"scope": SCOPE, "classification": "internal", "facts": facts},
            key=str(uuid4()),
        )
        assert saved["outcome"] == "committed", saved
        (new,) = saved["result"]["fact_ids"]
        history = await api.call("recall", _query("harbour crane", intent="history"))
        current = await api.call("recall", _query("harbour crane"))
        worded = await api.call("recall", _query("previous harbour crane"))
        assert history == await rest.call(
            "recall", _query("harbour crane", intent="history")
        )
    successor, predecessor = history["hits"]
    assert (successor["fact_id"], predecessor["fact_id"]) == (new, old)
    assert successor["supersedes"] == [old] and "superseded_by" not in successor
    assert predecessor["superseded_by"] == new
    assert predecessor["invalidated_at"] is not None
    assert predecessor["relevance_score"] == successor["relevance_score"]
    # A predecessor is not an eligible fact: nothing is reported omitted.
    assert history["omitted"]["not_returned"] == 0
    validate_recall(history, budget=16384)
    # Without the hint the query reads as current; a history word reads it
    # as history.
    assert [hit["fact_id"] for hit in current["hits"]] == [new]
    assert [hit.get("superseded_by") for hit in worded["hits"]] == [None, new]


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["rest", "mcp"])
async def test_lookup_puts_the_identifier_match_first(
    tmp_path: Path, transport: str
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token, transport)
        release = await _one(api, "Release 4.2.1 shipped on Monday.")
        crane = await _one(api, "The harbour crane release lifts the harbour gate.")
        query = "harbour crane release 4.2.1"
        hinted = await api.call("recall", _query(query, intent="lookup"))
        unhinted = await api.call("recall", _query(query))
        paged = await api.call("recall-page", _query(query))
        expected = {"expected_instance_id": str(instance.config.instance_id)}
        suggested = await api.call(
            "suggest", {"scope": SCOPE, "observation": query, **expected}
        )
    # One identifier and four content tokens: read as lookup without a hint.
    assert unhinted == hinted
    assert [hit["fact_id"] for hit in hinted["hits"]] == [release, crane]
    first, second = (hit["relevance_score"] for hit in hinted["hits"])
    assert first >= 0.5 >= second
    # An answer names the lists alone; suggest's clients check the full string.
    assert hinted["policy"] == paged["policy"] == "fused/v1: identifiers, body words"
    assert suggested["policy"] in fused_policies()
    validate_recall(hinted, budget=16384)


def _recount(packet: dict[str, Any]) -> dict[str, Any]:
    """``budget_consumed`` recomputed, so only the check under test refuses."""
    packet["budget_consumed"] = sum(
        _canonical_size(item)
        for field in ("hits", "disagreements", "resolutions")
        for item in packet[field]
    )
    return packet


def _older(packet: dict[str, Any]) -> dict[str, Any]:
    """``packet`` as an older server sent it: a legacy policy, ``omitted``
    with its three keys, and no predecessor."""
    older = copy.deepcopy(packet)
    older["policy"] = RELEVANT_POLICY
    older["hits"] = [hit for hit in older["hits"] if "superseded_by" not in hit]
    for key in ("folded", "subject_capped", "best_skipped_score"):
        del older["omitted"][key]
    return _recount(older)


@pytest.mark.anyio
async def test_the_client_accepts_an_older_packet_and_refuses_impossible_ones(
    tmp_path: Path,
) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token)
        old = await _one(api, "The harbour crane lifts forty tonnes.")
        facts = [{"body": "The harbour crane lifts fifty tonnes.", "supersedes": [old]}]
        await api.call(
            "remember",
            {"scope": SCOPE, "classification": "internal", "facts": facts},
            key=str(uuid4()),
        )
        await _one(api, "The harbour office opens at eight.")
        await _one(api, "The harbour office opens at eight.")
        packet = await api.call("recall", _query("harbour office", intent="history"))
    hits = packet["hits"]
    # The office fact (two shared words), the crane successor (one), then
    # its predecessor.
    office, successor, predecessor = range(3)
    assert "superseded_by" in hits[predecessor]
    assert hits[predecessor]["superseded_by"] == hits[successor]["fact_id"]
    assert hits[predecessor]["fact_id"] == old
    assert len(packet["omitted"]["folded"]) == 1
    assert packet["policy"].startswith("fused/v1")
    validate_recall(packet, budget=16384)
    validate_recall(packet, budget=16384, intent="history")
    # An older server: legacy policy, three-key omitted, no superseded_by;
    # an older one still sends no omitted.
    older = _older(packet)
    validate_recall(older, budget=16384)
    no_omitted = copy.deepcopy(older)
    del no_omitted["omitted"]
    validate_recall(no_omitted, budget=16384)

    unflagged = [hit["fact_id"] for hit in hits if "superseded_by" not in hit]
    folded = packet["omitted"]["folded"]
    top = hits[office]["relevance_score"]
    below = hits[successor]["relevance_score"]
    assert top > below

    def changed(edit: Any, base: dict[str, Any] = packet) -> dict[str, Any]:
        broken = copy.deepcopy(base)
        edit(broken)
        return _recount(broken)

    def omitted(**values: Any) -> Any:
        return lambda p: p["omitted"].update(values)

    def flag(value: Any) -> Any:
        return lambda p: p["hits"][predecessor].update(superseded_by=value)

    def score(index: int, value: Any) -> Any:
        return lambda p: p["hits"][index].update(relevance_score=value)

    def separated(p: dict[str, Any]) -> None:
        # Another unflagged hit, at an equal score, between the predecessor
        # and its successor.
        p["hits"][office]["relevance_score"] = below
        p["hits"][office], p["hits"][successor] = (
            p["hits"][successor],
            p["hits"][office],
        )

    def fourth(p: dict[str, Any]) -> None:
        # Its successor is the fourth unflagged hit.
        extra = [{**p["hits"][office], "fact_id": str(uuid4())} for _ in range(2)]
        p["hits"][1:1] = extra

    # Accepted: the packet unchanged; one omission counted once as folded and
    # once as a budget skip is accepted only when not_returned covers both.
    validate_recall(changed(lambda p: None), budget=16384)
    # At 16 ids a successor's supersedes may be truncated: not naming the
    # predecessor proves nothing, so it is accepted.
    sixteen = sorted(str(uuid4()) for _ in range(16))
    validate_recall(
        changed(lambda p: p["hits"][successor].update(supersedes=sixteen)),
        budget=16384,
    )

    def group(ids: list[str], times: list[str]) -> Any:
        # The predecessor replaced by one per id, behind a successor whose
        # supersedes holds 16 other ids, so none need be named there.
        def edit(p: dict[str, Any]) -> None:
            template = p["hits"][predecessor]
            p["hits"][predecessor : predecessor + 1] = [
                {**template, "fact_id": i, "recorded_at": t}
                for i, t in zip(ids, times, strict=True)
            ]
            p["hits"][successor]["supersedes"] = sixteen

        return edit

    def second(n: int) -> str:
        return f"2000-01-01T00:00:{n:02d}.000000Z"

    def lower(n: int) -> str:
        # The same instant with the lowercase separator the parser accepts.
        return second(n).replace("T", "t")

    ascending = sorted(str(uuid4()) for _ in range(17))
    # Sixteen at one time in id order, and two newest first whatever their
    # ids or separator case, are accepted.
    validate_recall(changed(group(ascending[:16], [second(1)] * 16)), budget=16384)
    validate_recall(
        changed(group(ascending[1::-1], [second(2), second(1)])), budget=16384
    )
    validate_recall(changed(group(ascending[:2], [second(2), lower(1)])), budget=16384)
    # The lowest returned score: the predecessor's, which is its successor's.
    lowest = hits[predecessor]["relevance_score"]
    assert lowest == below

    def skipped(best: Any, *, higher: bool = False) -> Any:
        def edit(p: dict[str, Any]) -> None:
            p["omitted"].update(
                budget_skipped=1,
                not_returned=2,
                skipped_higher_ranked=higher,
                best_skipped_score=best,
            )
            p["budget_exhausted"] = True

        return edit

    # A skip below every hit may score as much as the lowest of them, and
    # one ranked above a hit (skipped_higher_ranked) as much as any.
    for best, higher in ((lowest, False), (0, False), (0.0, False), (top, True)):
        validate_recall(changed(skipped(best, higher=higher)), budget=16384)

    def counted_twice(p: dict[str, Any]) -> None:
        p["omitted"].update(budget_skipped=1, not_returned=1, best_skipped_score=lowest)
        p["budget_exhausted"] = True

    for edit, code in (
        (
            omitted(folded=[str(uuid4()) for _ in range(17)], not_returned=17),
            "invalid_omitted",
        ),
        (omitted(folded=[*folded, *folded], not_returned=2), "invalid_omitted"),
        (omitted(folded=[unflagged[0]]), "invalid_omitted"),
        (omitted(folded=[*folded, str(uuid4())]), "invalid_omitted"),
        (omitted(subject_capped=-1), "invalid_omitted"),
        (omitted(subject_capped=True), "invalid_omitted"),
        # This server assigns no subjects, so its subject cap moves nothing.
        (omitted(subject_capped=1), "invalid_omitted"),
        (counted_twice, "invalid_omitted"),
        # best_skipped_score: null exactly when nothing was skipped, else a
        # number in [0, 1], and with no higher-ranked skip at most the
        # lowest returned score.
        (omitted(best_skipped_score=below), "invalid_omitted"),
        (omitted(best_skipped_score=0), "invalid_omitted"),
        (skipped(None), "invalid_omitted"),
        (skipped(top), "invalid_omitted"),
        (skipped(1.5, higher=True), "invalid_omitted"),
        (skipped(-0.1, higher=True), "invalid_omitted"),
        (skipped(float("nan"), higher=True), "invalid_omitted"),
        (skipped(True, higher=True), "invalid_omitted"),
        # An integer too large for a float is refused, not raised.
        (skipped(10**400, higher=True), "invalid_omitted"),
        (skipped(str(below)), "invalid_omitted"),
        # Folded ids name facts folded into a returned hit: none without one.
        (
            lambda p: (p.update(hits=[]), p["omitted"].update(not_returned=2)),
            "invalid_omitted",
        ),
        # The successor's supersedes, under 16 ids, must name its predecessor.
        (
            lambda p: p["hits"][successor].update(supersedes=[str(uuid4())]),
            "invalid_superseded_by",
        ),
        (lambda p: p["hits"][successor].pop("supersedes"), "invalid_superseded_by"),
        # A fused packet needs omitted with all six keys.
        (lambda p: p.pop("omitted"), "invalid_omitted"),
        (lambda p: p["omitted"].pop("subject_capped"), "object_fields"),
        (lambda p: p["omitted"].pop("folded"), "object_fields"),
        (lambda p: p["omitted"].pop("best_skipped_score"), "object_fields"),
        # Scores in [0, 1], never rising down the hits.
        (score(office, 1.5), "invalid_relevance_score"),
        (score(office, below / 2), "invalid_relevance_score"),
        # superseded_by naming an unknown fact, the hit itself, or a hit
        # after it; separated from its successor; with another score; after
        # the fourth unflagged hit; on a fact not invalidated; null.
        (flag(str(uuid4())), "invalid_superseded_by"),
        (flag(hits[predecessor]["fact_id"]), "invalid_superseded_by"),
        (
            lambda p: p["hits"].insert(0, p["hits"].pop(predecessor)),
            "invalid_superseded_by",
        ),
        (separated, "invalid_superseded_by"),
        (score(predecessor, below / 2), "invalid_superseded_by"),
        (fourth, "invalid_superseded_by"),
        (
            lambda p: p["hits"][predecessor].update(invalidated_at=None),
            "invalid_superseded_by",
        ),
        (lambda p: p["hits"][0].update(superseded_by=None), "not_text"),
        # At most 16 behind one successor; newest first, then by id.
        (group(ascending, [second(1)] * 17), "invalid_superseded_by"),
        (group(ascending[:2], [second(1), second(2)]), "invalid_superseded_by"),
        (group(ascending[1::-1], [second(1)] * 2), "invalid_superseded_by"),
        # Ordered by instant, not text: an older lowercase time first, or a
        # higher id with lowercase at the same instant first.
        (group(ascending[:2], [lower(1), second(2)]), "invalid_superseded_by"),
        (group(ascending[1::-1], [lower(1), second(1)]), "invalid_superseded_by"),
    ):
        with pytest.raises(ValueError, match=f"^{code}$"):
            validate_recall(changed(edit), budget=16384)
    # The request's explicit current or lookup intent admits no predecessor.
    for intent in ("current", "lookup"):
        with pytest.raises(ValueError, match="^invalid_superseded_by$"):
            validate_recall({**packet, "intent": intent}, budget=16384, intent=intent)
        # And a packet cannot name another reading than the one asked for.
        if "intent" in packet:
            with pytest.raises(ValueError, match="^invalid_intent$"):
                validate_recall(packet, budget=16384, intent=intent)
    # A legacy packet carries none of the new fields.
    for edit in (
        lambda p: p["hits"][0].update(superseded_by=p["hits"][1]["fact_id"]),
        lambda p: p["omitted"].update(folded=[], subject_capped=0),
        lambda p: p["omitted"].update(best_skipped_score=None),
        lambda p: p["omitted"].update(excerpt_skipped=1),
    ):
        with pytest.raises(ValueError, match="^object_fields$"):
            validate_recall(changed(edit, older), budget=16384)


@pytest.mark.anyio
async def test_the_client_passes_its_intent_to_the_validator(tmp_path: Path) -> None:
    instance = Instance(tmp_path)
    _, token = instance.add_actor()
    async with serve(instance) as http:
        api = Api(http, token)
        old = await _one(api, "The harbour crane lifts forty tonnes.")
        facts = [{"body": "The harbour crane lifts fifty tonnes.", "supersedes": [old]}]
        await api.call(
            "remember",
            {"scope": SCOPE, "classification": "internal", "facts": facts},
            key=str(uuid4()),
        )
        packet = await api.call("recall", _query("harbour crane", intent="history"))
    assert any("superseded_by" in hit for hit in packet["hits"])

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=packet)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://cairn.invalid"
    ) as client_http:
        client = MemoryClient(
            client_http,
            scope=Scope("cairn", (ScopeSegment("project", "synthetic"),)),
            classification=Classification.INTERNAL,
        )
        await client.recall("harbour crane", intent="history")
        await client.recall("harbour crane")
        for intent in ("current", "lookup"):
            with pytest.raises(RecallFailure) as caught:
                await client.recall("harbour crane", intent=intent)
            assert caught.value.failure.code == "invalid_response"


def test_folded_ids_are_distinct_in_the_schema() -> None:
    first = str(uuid4())
    with pytest.raises(ValidationError):
        OmittedBody(
            not_returned=2,
            budget_skipped=0,
            skipped_higher_ranked=False,
            folded=[first, first],
            subject_capped=0,
            best_skipped_score=None,
        )
    assert OmittedBody.model_json_schema()["properties"]["folded"]["uniqueItems"]


def test_recall_hits_publish_bounded_scores_and_uuid_ids() -> None:
    for model in (RecallFactBody, RecallExcerptHitBody):
        properties = model.model_json_schema(mode="serialization")["properties"]
        assert properties["relevance_score"]["minimum"] == 0
        assert properties["relevance_score"]["maximum"] == 1
        assert properties["superseded_by"] == {
            **properties["superseded_by"],
            "type": "string",
            "format": "uuid",
        }
    folded = OmittedBody.model_json_schema()["properties"]["folded"]
    assert folded["items"] == {"type": "string", "format": "uuid"}
    # Always sent; a number in [0, 1], or null when nothing was skipped.
    omitted = OmittedBody.model_json_schema()
    assert "best_skipped_score" in omitted["required"]
    assert omitted["properties"]["best_skipped_score"]["anyOf"] == [
        {"type": "number", "minimum": 0, "maximum": 1},
        {"type": "null"},
    ]
    # The shared model, which history, recall-page and suggest publish, is
    # unchanged.
    shared = MemoryFactBody.model_json_schema(mode="serialization")["properties"]
    assert shared["relevance_score"] == {"title": "Relevance Score", "type": "number"}
