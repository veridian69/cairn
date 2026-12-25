"""Recall's fused additions on the authority result, both catalogue
backends: history intent's predecessors and ``omitted``'s ``folded`` and
``subject_capped``."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from support.catalogue_fixture import Catalogue
from test_memory import _memory
from test_retrieval import (
    _CORRELATION_ID,
    _NOW,
    _SCOPE,
    _SIBLING_JOB,
    _agent_actor,
    _authority,
    _ingest_facts,
    _rows,
    _seed_agent,
    _seed_catalogue,
)

from cairn.authority import memory, recall_pipeline
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_types import MAX_OMITTED_FOLDED, RecallOmitted
from cairn.authority.mutations import InvalidateFacts
from cairn.catalogue.audit import Classification, Scope, TrustClass
from cairn.catalogue.transactions import Committed
from cairn.client.validation import validate_recall

_LATER = _NOW + timedelta(seconds=1)
_CANDIDATE = frozenset({TrustClass.CANDIDATE})


def _seed(path: Path) -> None:
    _seed_catalogue(path)
    _seed_agent(path, segments=(), read_clearance=Classification.INTERNAL)


def _supersede(path: Path, old: UUID, new: UUID) -> None:
    result = _authority(path).invalidate(
        _agent_actor(),
        InvalidateFacts((old,), "superseded", new),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, Committed)


def _recall(
    path: Path,
    query: str,
    *,
    intent: str | None = "history",
    predecessors: bool = True,
    budget: int = 16384,
    trust: frozenset[TrustClass] = _CANDIDATE,
    fold: bool = True,
) -> memory.RecallResult:
    result = _memory(path, now=_LATER).recall(
        _agent_actor(),
        memory.Recall(_SCOPE, query, budget, trust_filters=trust, intent=intent),
        correlation_id=_CORRELATION_ID,
        _predecessors=predecessors,
        _fold=fold,
    )
    assert isinstance(result, memory.RecallResult)
    return result


def _ids(result: memory.RecallResult) -> list[tuple[UUID, UUID | None]]:
    return [(hit.fact.fact_id, hit.superseded_by) for hit in result.hits]


def _one(
    path: Path,
    body: str,
    *,
    trust: TrustClass = TrustClass.CANDIDATE,
    classification: Classification = Classification.INTERNAL,
    scope: Scope = _SCOPE,
    now: datetime = _NOW,
) -> UUID:
    (identity,) = _ingest_facts(
        path,
        bodies=(body,),
        requested_trust=trust,
        classification=classification,
        scope=scope,
        now=now,
    )
    return identity


def _recall_events(path: Path) -> list[dict[str, object]]:
    events = [
        cast(dict[str, object], json.loads(cast(bytes, row[0])))
        for row in _rows(
            path,
            "SELECT canonical_event FROM audit_events ORDER BY chain_kind, sequence",
        )
    ]
    return [
        e
        for e in events
        if e["action_code"] == "memory-recall" and e["outcome"] == "allow"
    ]


# --- history intent's predecessors -----------------------------------------


def test_a_predecessor_follows_its_successor_only_in_history(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    new = _one(tmp_path, "the quartz oven runs at 450 degrees")
    old = _one(tmp_path, "the quartz oven ran at 400 degrees")
    _supersede(tmp_path, old, new)

    hinted = _recall(tmp_path, "quartz oven")
    assert _ids(hinted) == [(new, None), (old, new)]
    successor, predecessor = hinted.hits
    # The successor's displayed score, so scores never rise down the list.
    assert predecessor.relevance_score == successor.relevance_score
    assert predecessor.fact.invalidated_at is not None
    assert successor.supersedes == (old,)
    # The history rule word reads the query as history without a hint.
    assert recall_pipeline.read_query("previous quartz oven") == "history"
    assert _ids(_recall(tmp_path, "previous quartz oven", intent=None)) == [
        (new, None),
        (old, new),
    ]
    # Any other reading, or the switch off (the wire's default), shows none.
    assert _ids(_recall(tmp_path, "quartz oven", intent="current")) == [(new, None)]
    assert _ids(_recall(tmp_path, "quartz oven", intent=None)) == [(new, None)]
    assert _ids(_recall(tmp_path, "quartz oven", predecessors=False)) == [(new, None)]
    # The flag is disclosed, and counted, only on the predecessor.
    shown = cast(dict[str, object], memory_value(predecessor))
    assert shown["superseded_by"] == str(new)
    assert "superseded_by" not in cast(dict[str, object], memory_value(successor))


def test_only_the_first_three_hits_take_predecessors(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    # Distinct overlaps fix the order: each body shares one fewer query word.
    successors = [
        _one(tmp_path, "quartz oven dial lamp alpha"),
        _one(tmp_path, "quartz oven dial bravo"),
        _one(tmp_path, "quartz oven charlie"),
        _one(tmp_path, "quartz delta"),
    ]
    olds = [_one(tmp_path, f"retired note {n}") for n in range(4)]
    for old, new in zip(olds, successors, strict=True):
        _supersede(tmp_path, old, new)
    result = _recall(tmp_path, "quartz oven dial lamp")
    assert _ids(result) == [
        (successors[0], None),
        (olds[0], successors[0]),
        (successors[1], None),
        (olds[1], successors[1]),
        (successors[2], None),
        (olds[2], successors[2]),
        (successors[3], None),
    ]


def test_predecessors_come_newest_first_then_by_id(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    new = _one(tmp_path, "quartz current")
    oldest = _one(tmp_path, "first note", now=_NOW - timedelta(seconds=2))
    middle = _ingest_facts(
        tmp_path,
        bodies=("second note", "third note"),
        now=_NOW - timedelta(seconds=1),
        requested_trust=TrustClass.CANDIDATE,
    )
    for old in (oldest, *middle):
        _supersede(tmp_path, old, new)
    result = _recall(tmp_path, "quartz")
    assert _ids(result) == [
        (new, None),
        *((identity, new) for identity in sorted(middle, key=lambda i: i.int)),
        (oldest, new),
    ]


def test_of_seventeen_predecessors_the_newest_sixteen_are_shown(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The cap of sixteen applies after visibility and trust, by recorded
    time and id, not to the sixteen lowest ids (which ``supersedes`` keeps)."""
    _seed(tmp_path)
    new = _one(tmp_path, "quartz current")
    # The test authority mints ids from a counter, so every id of a later
    # ingest is higher: the lowest sixteen ids are exactly the older ones.
    older = sorted(
        _ingest_facts(
            tmp_path,
            bodies=tuple(f"retired note {n}" for n in range(16)),
            now=_NOW - timedelta(seconds=2),
            requested_trust=TrustClass.CANDIDATE,
        ),
        key=lambda i: i.int,
    )
    (newest,) = _ingest_facts(
        tmp_path,
        bodies=("later note",),
        now=_NOW - timedelta(seconds=1),
        requested_trust=TrustClass.CANDIDATE,
    )
    assert all(str(i).endswith("-0000-4000-8000-000000000000") for i in older)
    assert newest.int > older[-1].int
    for old in (*older, newest):
        _supersede(tmp_path, old, new)
    result = _recall(tmp_path, "quartz")
    assert _ids(result) == [
        (new, None),
        (newest, new),
        *((identity, new) for identity in older[:15]),
    ]
    assert result.hits[0].supersedes == tuple(older)


def test_sixteen_refused_lower_ids_leave_the_eligible_seventeenth(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    new = _one(tmp_path, "quartz current")
    # Ids come from the test authority's counter: the later ingest's is
    # higher than every refused one.
    refused = sorted(
        _ingest_facts(
            tmp_path,
            bodies=tuple(f"validated note {n}" for n in range(16)),
            requested_trust=TrustClass.VALIDATED,
        ),
        key=lambda i: i.int,
    )
    (eligible,) = _ingest_facts(
        tmp_path,
        bodies=("candidate note",),
        requested_trust=TrustClass.CANDIDATE,
    )
    assert eligible.int > refused[-1].int
    for old in (*refused, eligible):
        _supersede(tmp_path, old, new)
    result = _recall(tmp_path, "quartz")
    assert _ids(result) == [(new, None), (eligible, new)]
    # ``supersedes`` keeps its own rule: the sixteen lowest visible ids.
    assert result.hits[0].supersedes == tuple(refused)


def test_a_predecessor_is_audited_and_spends_the_budget(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    new = _one(tmp_path, "quartz current")
    old = _one(tmp_path, "quartz retired")
    _supersede(tmp_path, old, new)
    result = _recall(tmp_path, "quartz")
    assert _ids(result) == [(new, None), (old, new)]
    sizes = [len(memory._json(memory_value(hit))) for hit in result.hits]
    assert result.budget_consumed == sum(sizes)
    (event,) = _recall_events(tmp_path)
    assert event["affected_fact_ids"] == sorted((str(new), str(old)))
    # One byte short of both: the predecessor is not shown. It is disclosed
    # but not eligible, so the counters over eligible facts ignore it; only
    # budget_exhausted says something did not fit.
    short = _recall(tmp_path, "quartz", budget=sum(sizes) - 1)
    assert _ids(short) == [(new, None)]
    assert short.budget_exhausted
    # Nor does a predecessor that did not fit give best_skipped_score.
    assert short.omitted == RecallOmitted()


def test_a_predecessor_is_never_shown_without_its_successor(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    new = _one(tmp_path, "quartz current " + "padding " * 200)
    old = _one(tmp_path, "quartz retired")
    _supersede(tmp_path, old, new)
    whole = _recall(tmp_path, "quartz")
    assert _ids(whole) == [(new, None), (old, new)]
    successor, predecessor = (len(memory._json(memory_value(h))) for h in whole.hits)
    assert predecessor < successor
    # Room for the predecessor alone: the successor is skipped, and the
    # predecessor, which only means something after it, is not shown.
    short = _recall(tmp_path, "quartz", budget=successor - 1)
    assert short.hits == () and short.budget_exhausted
    # The successor is the skip, and its score is the one it showed whole.
    assert short.omitted == RecallOmitted(
        1, 1, False, best_skipped_score=whole.hits[0].relevance_score
    )
    (_, event) = _recall_events(tmp_path)
    assert event["affected_fact_ids"] == []


@pytest.mark.parametrize("hidden_by", ["clearance", "scope"])
def test_a_predecessor_the_caller_may_not_see_changes_nothing(
    catalogue: Catalogue, tmp_path: Path, hidden_by: str
) -> None:
    _seed(tmp_path)
    new = _one(tmp_path, "quartz current")
    seen = _one(tmp_path, "quartz seen")
    hidden = (
        _one(tmp_path, "quartz hidden", classification=Classification.RESTRICTED)
        if hidden_by == "clearance"
        else _one(tmp_path, "quartz hidden", scope=Scope(_SCOPE.realm, (_SIBLING_JOB,)))
    )
    _supersede(tmp_path, seen, new)
    before = _recall(tmp_path, "quartz")
    _supersede(tmp_path, hidden, new)
    after = _recall(tmp_path, "quartz")
    assert _ids(after) == [(new, None), (seen, new)]
    assert memory._json(memory_value(after)) == memory._json(memory_value(before))
    events = _recall_events(tmp_path)
    assert [e["affected_fact_ids"] for e in events] == [
        sorted((str(new), str(seen)))
    ] * 2


def test_the_trust_filter_keeps_a_readable_predecessor_out_of_the_hits(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Trust is the caller's filter, not access: history's rule lets the
    caller see the predecessor, so the successor still names it in
    ``supersedes``, but it is placed only when the filter
    admits its trust."""
    _seed(tmp_path)
    new = _one(tmp_path, "quartz current")
    old = _one(tmp_path, "quartz validated", trust=TrustClass.VALIDATED)
    _supersede(tmp_path, old, new)
    filtered = _recall(tmp_path, "quartz")
    assert _ids(filtered) == [(new, None)]
    assert filtered.hits[0].supersedes == (old,)
    widened = _recall(
        tmp_path,
        "quartz",
        trust=frozenset({TrustClass.CANDIDATE, TrustClass.VALIDATED}),
    )
    assert _ids(widened) == [(new, None), (old, new)]


# --- an inferred history gives eligible hits the budget first ------------------


def _packet(
    path: Path,
    intent: str | None,
    budget: int,
    *,
    cap: int | None = None,
    detail: str | None = None,
) -> memory.RecallResult:
    query = "the quartz oven formerly called furnace"
    assert recall_pipeline.read_query(query) == "history"
    result = _memory(path, now=_LATER).recall(
        _agent_actor(),
        memory.Recall(
            _SCOPE, query, budget, intent=intent, max_hit_bytes=cap, detail=detail
        ),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(result, memory.RecallResult)
    validate_recall(
        json.loads(memory._json(memory_value(result))),
        budget=budget,
        max_hit_bytes=cap,
        intent=intent,
        detail=detail,
    )
    return result


def _furnaces(path: Path) -> tuple[list[UUID], list[UUID]]:
    """Four ranked live facts of falling overlap, and what the first two
    replaced; every body is long enough for an excerpt."""
    _seed(path)
    pad = " padding" * 60
    live = [
        _one(path, body + pad)
        for body in (
            "quartz oven called furnace alpha",
            "quartz oven furnace bravo",
            "quartz oven charlie",
            "quartz delta",
        )
    ]
    olds = [_one(path, f"retired note {n}" + pad) for n in range(2)]
    for old, new in zip(olds, live, strict=False):
        _supersede(path, old, new)
    return live, olds


@pytest.mark.parametrize("detail", [None, "brief"])
@pytest.mark.parametrize("cap", [None, 256])
def test_an_inferred_history_never_costs_a_hit_that_current_returns(
    catalogue: Catalogue, tmp_path: Path, cap: int | None, detail: str | None
) -> None:
    live, olds = _furnaces(tmp_path)
    whole = _packet(tmp_path, None, 65536, cap=cap, detail=detail)
    placed = [
        (live[0], None),
        (olds[0], live[0]),
        (live[1], None),
        (olds[1], live[1]),
        (live[2], None),
        (live[3], None),
    ]
    # With room for all, an inferred history is the requested one.
    assert _ids(whole) == placed
    assert whole == _packet(tmp_path, "history", 65536, cap=cap, detail=detail)
    sizes = [len(memory._json(memory_value(hit))) for hit in whole.hits]
    # At every budget, from nothing to room for all, the live hits are those
    # of ``current``.
    seen: set[int] = set()
    for budget in range(1, sum(sizes) + 64, 61):
        current = _packet(tmp_path, "current", budget, cap=cap, detail=detail)
        inferred = _packet(tmp_path, None, budget, cap=cap, detail=detail)
        assert inferred.intent == "history" and current.intent == "current"
        assert (
            tuple(hit for hit in inferred.hits if hit.superseded_by is None)
            == current.hits
        )
        assert inferred.omitted == current.omitted
        assert inferred.policy == current.policy
        assert inferred.budget_consumed == sum(
            len(memory._json(memory_value(hit))) for hit in inferred.hits
        )
        assert inferred.budget_exhausted or not current.budget_exhausted
        shown = _ids(inferred)
        assert shown == [pair for pair in placed if pair in shown]
        seen.add(len(inferred.hits) - len(current.hits))
    assert seen == {0, 1, 2}


def test_a_requested_history_still_admits_in_the_order_shown(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    live, olds = _furnaces(tmp_path)
    whole = _packet(tmp_path, "history", 65536)
    sizes = [len(memory._json(memory_value(hit))) for hit in whole.hits]
    budget = sum(sizes[:3])
    requested = _packet(tmp_path, "history", budget)
    assert _ids(requested) == [(live[0], None), (olds[0], live[0]), (live[1], None)]
    assert requested.omitted.budget_skipped == 2
    inferred = _packet(tmp_path, None, budget)
    assert _ids(inferred)[:3] == [(fact, None) for fact in live[:3]]
    assert inferred.budget_exhausted


def test_an_inferred_history_can_leave_less_room_for_a_disagreement(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Relationship records come after every hit, so a predecessor can take
    their room. The hits stay, and say that their context is cut."""
    live, olds = _furnaces(tmp_path)
    recorded = _memory(tmp_path, now=_NOW).disagree(
        _agent_actor(),
        memory.Disagree(_SCOPE, live[0], live[1], Classification.INTERNAL, "differ"),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(recorded, Committed)
    # Room for the live hits and one predecessor, which is larger than the
    # record. Admission reserves two flags at a byte more than they take.
    whole = _packet(tmp_path, None, 65536)
    budget = 2 + sum(
        len(memory._json(memory_value(hit)))
        for hit in whole.hits
        if hit.superseded_by is None or hit.fact.fact_id == olds[0]
    )
    current = _packet(tmp_path, "current", budget)
    inferred = _packet(tmp_path, None, budget)
    assert len(current.disagreements) == 1 and inferred.disagreements == ()
    shown = [hit for hit in inferred.hits if hit.superseded_by is None]
    assert [hit.fact for hit in shown] == [hit.fact for hit in current.hits]
    assert (olds[0], live[0]) in _ids(inferred)
    assert shown[0].has_disagreement and shown[0].disagreement_context_incomplete
    assert not current.hits[0].disagreement_context_incomplete
    assert inferred.budget_exhausted and not current.budget_exhausted


def test_an_inferred_history_searches_predecessors_for_excerpts_last(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, olds = _furnaces(tmp_path)
    current = _packet(tmp_path, "current", 65536, cap=256)
    searched = sum(cast(int, hit.body_bytes) for hit in current.hits)
    monkeypatch.setattr(memory, "MAX_EXCERPT_SEARCH_BYTES", searched)
    inferred = _packet(tmp_path, None, 65536, cap=256)
    # The bound is spent on the live hits. A predecessor left out at it is in
    # no count, and the budget left nothing out.
    assert _ids(inferred) == [(fact, None) for fact in live]
    assert inferred.hits == current.hits
    assert inferred.omitted == current.omitted == RecallOmitted()
    assert not inferred.budget_exhausted


# --- omitted: folded and subject_capped ----------------------------------------


def test_folded_names_the_first_sixteen_eligible_duplicates(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    copies = _ingest_facts(
        tmp_path,
        bodies=("quartz oven duplicate reading",) * (MAX_OMITTED_FOLDED + 4),
        requested_trust=TrustClass.CANDIDATE,
    )
    other = _one(tmp_path, "quartz lamp")
    result = _recall(tmp_path, "quartz", intent=None)
    # Equal bodies, one writer, one recorded time: the order is by id, the
    # first is kept and every later copy folds into it, in that order.
    ordered = sorted(copies, key=lambda i: i.int)
    assert {hit.fact.fact_id for hit in result.hits} == {ordered[0], other}
    assert result.omitted.folded == tuple(ordered[1 : 1 + MAX_OMITTED_FOLDED])
    assert result.omitted.not_returned == len(copies) - 1
    assert result.omitted.subject_capped == 0
    # Every folded id is a fact this caller may recall: unfolded, it is a hit.
    unfolded = _recall(tmp_path, "quartz", intent=None, fold=False)
    assert set(result.omitted.folded) <= {hit.fact.fact_id for hit in unfolded.hits}
    assert unfolded.omitted.folded == ()
    # Both fields reach the wire, folded ids as strings.
    assert memory_value(result.omitted) == {
        "not_returned": len(copies) - 1,
        "budget_skipped": 0,
        "skipped_higher_ranked": False,
        "folded": [str(i) for i in ordered[1 : 1 + MAX_OMITTED_FOLDED]],
        "subject_capped": 0,
        # Folded facts are not budget skips and give no score.
        "best_skipped_score": None,
    }


def test_a_hidden_duplicate_is_never_named_as_folded(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    kept = _one(tmp_path, "quartz oven duplicate reading")
    _one(
        tmp_path,
        "quartz oven duplicate reading",
        classification=Classification.RESTRICTED,
    )
    result = _recall(tmp_path, "quartz", intent=None)
    assert [hit.fact.fact_id for hit in result.hits] == [kept]
    assert result.omitted.folded == ()
    assert result.omitted.not_returned == 0


def test_folded_ids_are_recorded_as_referenced_in_the_audit(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    copies = _ingest_facts(
        tmp_path,
        bodies=("quartz oven duplicate reading",) * 3,
        requested_trust=TrustClass.CANDIDATE,
    )
    result = _recall(tmp_path, "quartz", intent=None)
    ordered = sorted(copies, key=lambda i: i.int)
    assert result.omitted.folded == tuple(ordered[1:])
    (event,) = _recall_events(tmp_path)
    assert event["affected_fact_ids"] == [str(ordered[0])]
    assert event["referenced_fact_ids"] == sorted(str(i) for i in ordered[1:])


def test_recall_caches_body_profiles_under_its_realm_only(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(
        tmp_path,
        bodies=("quartz oven reading", "quartz kiln reading"),
        requested_trust=TrustClass.CANDIDATE,
    )
    recall_pipeline._reset_profile_cache()
    try:
        result = _recall(tmp_path, "quartz", intent=None)
        assert len(result.hits) == 2
        assert {key[0] for key in recall_pipeline._profile_cache} == {_SCOPE.realm}
    finally:
        recall_pipeline._reset_profile_cache()


def test_a_fold_into_a_hit_not_returned_is_counted_but_not_named(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    copies = _ingest_facts(
        tmp_path,
        bodies=("quartz oven duplicate reading",) * 3,
        requested_trust=TrustClass.CANDIDATE,
    )
    result = _recall(tmp_path, "quartz", intent=None, budget=64)
    assert result.hits == () and result.budget_exhausted
    # Every copy is eligible and not returned; none is named.
    assert result.omitted.not_returned == len(copies)
    assert result.omitted.budget_skipped == 1
    assert result.omitted.folded == ()
    (event,) = _recall_events(tmp_path)
    assert event["affected_fact_ids"] == []
    # An event with no referenced fact carries no such field.
    assert "referenced_fact_ids" not in event


def test_a_hidden_fact_cannot_change_folded(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    _ingest_facts(
        tmp_path,
        bodies=("quartz oven duplicate reading",) * 3,
        requested_trust=TrustClass.CANDIDATE,
    )
    before = _recall(tmp_path, "quartz", intent=None)
    for hidden_by in ("clearance", "scope"):
        _one(
            tmp_path,
            "quartz oven duplicate reading",
            classification=Classification.RESTRICTED,
        ) if hidden_by == "clearance" else _one(
            tmp_path,
            "quartz oven duplicate reading",
            scope=Scope(_SCOPE.realm, (_SIBLING_JOB,)),
        )
        after = _recall(tmp_path, "quartz", intent=None)
        assert memory._json(memory_value(after)) == memory._json(memory_value(before))
