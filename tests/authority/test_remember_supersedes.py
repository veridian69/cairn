"""remember with ``supersedes``: a new fact replaces named facts in one
transaction, exactly as the memory surface's ``correct`` at the remember's
scope would invalidate them, and recall shows the relation.

Two seeds. ``test_retrieval``'s agent holds all four data operations at the
realm root, so the ordinary ``invalidate`` path applies; the own-notes seed of
``test_own_supersession`` holds only ``retrieve`` and ``ingest``, so a
supersession is the agent's own-supersession or nothing. Every equivalence
case runs the same request through ``correct`` on a twin catalogue.
"""

import hashlib
import json
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum, auto
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid4

import psycopg
import pytest
import test_mutations as h
import test_own_supersession as own
from support.catalogue_fixture import Catalogue, CheckedStore
from support.store import catalogue_store
from test_memory import _memory, _seed, _verify
from test_memory_pages import _page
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

from cairn.authority import memory, memory_pages
from cairn.authority.credentials import CLEARANCE_ORDER, GrantOperation
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.gate import AUTHORISATION_DENIED_MESSAGE, Fetch, fetch_from
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_page_types import RecallPage, RecallPageResult
from cairn.authority.memory_types import MAX_FACT_SUPERSEDES
from cairn.authority.mutations import (
    AssertionIngested,
    CairnAuthority,
    FactsInvalidated,
    IngestAssertion,
    InvalidateFacts,
    Supersede,
    SupersedingIngested,
    _ingest_digest,
)
from cairn.catalogue.audit import Classification, Scope, TrustClass
from cairn.catalogue.sql_scan import to_pyformat
from cairn.catalogue.store import (
    CatalogueStore,
    StoreConnection,
    StoreConstraintViolation,
    StoreError,
    StoreWriteConnection,
    Utf8Text,
)
from cairn.catalogue.timestamps import canonical_timestamp, parse_timestamp
from cairn.catalogue.transactions import (
    CatalogueTransactionError,
    CatalogueTransactions,
    Committed,
    FailureCode,
    MutationOutcome,
    Rejected,
    Replayed,
    RetryClass,
    StableFailure,
    _MutationRecord,
)
from cairn.catalogue.verification import VerificationError
from cairn.screening import SecretScreen

_KEY = UUID("77777777-9999-4777-8777-777777777777")
_REASON = "Superseded by a newer fact saved with remember."
_SOURCE = h._SOURCE_SCOPE
_OLD = h._SOURCE_FACT_ID
# A fact the agent ingested, out of the remember's exact scope.
_ELSEWHERE = UUID("cccccccc-4444-4ccc-8ccc-cccccccccccc")


def _remember(
    authority: CairnAuthority,
    bodies: tuple[str, ...],
    supersedes: tuple[tuple[UUID, ...] | None, ...],
    *,
    scope: Scope = _SCOPE,
    classification: Classification = Classification.INTERNAL,
    key: UUID = _KEY,
    reason: str = _REASON,
    evidence_payload: bytes | None = None,
) -> MutationOutcome[AssertionIngested]:
    """What the memory surface's remember hands the authority."""
    return authority.ingest(
        h._agent_actor(),
        IngestAssertion(
            scope=scope,
            classification=classification,
            source_type=SourceType.AGENT_CLAIM,
            facts=tuple(FactDraft(body, None, None) for body in bodies),
            evidence_payload=evidence_payload,
        ),
        idempotency_key=key,
        correlation_id=_CORRELATION_ID,
        reauthorise_at_commit=True,
        supersedes=tuple(
            None if ids is None else Supersede(ids, reason) for ids in supersedes
        ),
        hide_realm=True,
    )


def _pairs(value: AssertionIngested) -> tuple[tuple[UUID, tuple[UUID, ...]], ...]:
    assert isinstance(value, SupersedingIngested)
    return value.supersessions


def _invalidations(path: Path) -> list[tuple[object, ...]]:
    return _rows(path, "SELECT fact_id, superseded_by FROM fact_invalidations")


def _fact_count(path: Path) -> int:
    return len(_rows(path, "SELECT fact_id FROM facts"))


def _events(path: Path) -> list[dict[str, Any]]:
    return [
        cast(dict[str, Any], json.loads(cast(bytes, row[0])))
        for row in _rows(
            path,
            "SELECT canonical_event FROM audit_events ORDER BY chain_kind, sequence",
        )
    ]


def _denial(path: Path, result: object) -> tuple[object, ...]:
    """The public failure and where and why the refusal was recorded."""
    assert isinstance(result, Rejected)
    (row,) = h._persisted(path, result.audit_receipt)
    return (
        result.failure.code,
        result.failure.safe_message,
        result.failure.retry,
        result.failure.detail,
        result.audit_receipt.chain_kind.value,
        row[-3],  # action_code
        row[-1],  # reason_code
    )


# --- the slice --------------------------------------------------------------


def test_one_fact_supersedes_one_and_recall_and_history_show_it(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    (old,) = _ingest_facts(
        tmp_path,
        bodies=("the quartz oven runs at 400 degrees",),
        requested_trust=TrustClass.CANDIDATE,
    )
    result = _remember(
        _authority(tmp_path), ("the quartz oven runs at 450 degrees",), ((old,),)
    )
    assert isinstance(result, Committed)
    (new,) = result.value.fact_ids
    assert _pairs(result.value) == ((new, (old,)),)
    assert _invalidations(tmp_path) == [(str(old), str(new))]

    later = _NOW + timedelta(seconds=1)
    recalled = _memory(tmp_path, now=later).recall(
        _agent_actor(),
        memory.Recall(
            _SCOPE, "quartz oven", trust_filters=frozenset({TrustClass.CANDIDATE})
        ),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(recalled, memory.RecallResult)
    assert [hit.fact.fact_id for hit in recalled.hits] == [new]
    assert recalled.hits[0].supersedes == (old,)
    page = _page(
        tmp_path,
        RecallPage(
            _SCOPE, "quartz oven", trust_filters=frozenset({TrustClass.CANDIDATE})
        ),
        now=later,
    )
    assert isinstance(page, RecallPageResult)
    assert [(h.memory.fact.fact_id, h.memory.supersedes) for h in page.hits] == [
        (new, (old,))
    ]

    history = _memory(tmp_path, now=later).history(
        _agent_actor(), memory.History(_SCOPE, new), correlation_id=_CORRELATION_ID
    )
    assert isinstance(history, memory.MemoryHistory)
    assert [(c.fact_id, c.superseded_by) for c in history.corrections] == [(old, new)]
    assert _verify(catalogue, tmp_path).invalidation_count == 1


# --- (d) audit and outbox: correct's records, in the remember's transaction --


def test_the_remember_records_what_correct_would_after_its_own_event(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    olds = _ingest_facts(
        tmp_path,
        bodies=("first stale", "second stale", "third stale"),
        requested_trust=TrustClass.CANDIDATE,
    )
    before = len(_events(tmp_path))
    authority = _authority(tmp_path)
    result = _remember(
        authority,
        ("replaces two", "replaces none", "replaces one"),
        (olds[:2], None, olds[2:]),
    )
    assert isinstance(result, Committed)
    added = _events(tmp_path)[before:]
    assert [(e["action_code"], e["reason_code"]) for e in added] == [
        ("ingest", "assertion_ingested"),
        ("invalidate", "facts_invalidated"),
        ("invalidate", "facts_invalidated"),
    ]
    mutation = str(result.mutation_receipt.mutation_id)
    assert added[0]["mutation_id"] == mutation
    assert added[0]["idempotency_key"] == str(_KEY)
    assert len({e["mutation_id"] for e in added}) == len(added)
    assert len({e["idempotency_key"] for e in added}) == len(added)
    pairs = dict(_pairs(result.value))
    stored = {
        cast(str, body): UUID(cast(str, fact_id))
        for body, fact_id in _rows(tmp_path, "SELECT body, fact_id FROM facts")
    }
    expected_pairs = {
        stored["replaces two"]: tuple(sorted(olds[:2], key=str)),
        stored["replaces one"]: olds[2:],
    }
    assert pairs == expected_pairs
    assert sorted(tuple(e["affected_fact_ids"]) for e in added[1:]) == sorted(
        tuple(str(old) for old in olds) for olds in pairs.values()
    )
    assert all(e["requested_scope"] == added[0]["requested_scope"] for e in added)
    outbox = _rows(
        tmp_path,
        "SELECT fact_id, mutation_id FROM projection_outbox "
        "WHERE kind = 'fact-invalidated' ORDER BY fact_id",
    )
    assert outbox == sorted(
        (old, e["mutation_id"]) for e in added[1:] for old in e["affected_fact_ids"]
    )
    bindings = _rows(
        tmp_path,
        "SELECT mutation_id, idempotency_key, operation, result_schema, "
        "original_event_id, result_bytes FROM idempotency_records "
        "WHERE operation = 'invalidate'",
    )
    assert len(bindings) == len(added) - 1
    for mutation_id, key, operation, schema, original, raw in bindings:
        (event,) = (e for e in added[1:] if e["mutation_id"] == mutation_id)
        assert key == event["idempotency_key"]
        assert operation == "invalidate" and schema == "cairn.authority.invalidation/v1"
        assert original == event["event_id"]
        assert json.loads(cast(bytes, raw))["result"] == {
            "fact_ids": event["affected_fact_ids"],
            "invalidated_at": event["recorded_at"],
        }
        (replacement, targets) = next(
            (new, superseded)
            for new, superseded in pairs.items()
            if tuple(str(old) for old in superseded)
            == tuple(event["affected_fact_ids"])
        )
        replay = authority.invalidate(
            _agent_actor(),
            InvalidateFacts(
                tuple(old for old in olds if old in targets), _REASON, replacement
            ),
            idempotency_key=UUID(cast(str, key)),
            correlation_id=_CORRELATION_ID,
            reauthorise_at_commit=True,
            expected_scope=_SCOPE,
            allow_own_supersession=True,
        )
        assert isinstance(replay, Replayed)
        assert str(replay.mutation_receipt.mutation_id) == mutation_id
    assert sorted(_invalidations(tmp_path)) == sorted(
        (str(old), str(new))
        for new, superseded in expected_pairs.items()
        for old in superseded
    )
    assert _verify(catalogue, tmp_path).invalidation_count == 3


_CUSTODY_TABLES = (
    "assertions",
    "facts",
    "fact_invalidations",
    "audit_events",
    "audit_heads",
    "audit_scope_index",
    "idempotency_records",
    "evidence_records",
    "evidence_outbox",
    "projection_outbox",
)


def _custody_snapshot(path: Path) -> dict[str, list[tuple[object, ...]]]:
    return {
        table: sorted(_rows(path, f"SELECT * FROM {table}"), key=repr)
        for table in _CUSTODY_TABLES
    }


def test_second_child_idempotency_insert_failure_rolls_back_all_custody(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    old_a, old_b = _ingest_facts(
        tmp_path,
        bodies=("stale alpha", "stale beta"),
        requested_trust=TrustClass.CANDIDATE,
    )
    before = _custody_snapshot(tmp_path)
    original = CatalogueTransactions._record_mutation
    recorded: list[_MutationRecord] = []

    def collide_on_second_child(
        self: CatalogueTransactions,
        connection: StoreWriteConnection,
        record: _MutationRecord,
    ) -> Any:
        if len(recorded) == 2:
            assert [item.operation for item in recorded] == ["ingest", "invalidate"]
            assert record.operation == "invalidate"
            record = replace(
                record,
                draft=replace(
                    record.draft, idempotency_key=recorded[1].draft.idempotency_key
                ),
            )
        receipt = original(self, connection, record)
        recorded.append(record)
        return receipt

    monkeypatch.setattr(
        CatalogueTransactions, "_record_mutation", collide_on_second_child
    )
    with pytest.raises(StoreConstraintViolation) as caught:
        _remember(
            _authority(tmp_path),
            ("new alpha", "new beta"),
            ((old_a,), (old_b,)),
            evidence_payload=b"Source notes for the two replacements.",
        )
    assert "idempotency_records" in caught.value.name
    assert len(recorded) == 2
    assert _custody_snapshot(tmp_path) == before


# --- (a) equivalence with correct, case by case ------------------------------


def _own_seed(
    path: Path,
    case: str,
    *,
    replacement_classification: Classification = Classification.INTERNAL,
) -> UUID:
    """The own-notes seed, varied; returns the fact the request names."""
    clearance = Classification.PUBLIC if case == "clearance" else None
    own.seed(
        path,
        target_owner=h._OUTSIDER_ID if case == "foreign" else h._AGENT_ID,
        trust=TrustClass.VALIDATED if case == "validated" else TrustClass.CANDIDATE,
        replacement_classification=replacement_classification,
    )
    if case == "invalidate":
        h._insert_grant(
            path,
            grant_id=h._INVALIDATE_GRANT_ID,
            segments=(),
            operations=frozenset({GrantOperation.INVALIDATE}),
        )
    if clearance is not None:
        # A second retrieve grant cannot lower the first; revoke it and
        # grant retrieve again at public only.
        h._revoke_grant_row(path, h._RETRIEVE_GRANT_ID)
        h._insert_grant(
            path,
            grant_id=uuid4(),
            segments=(),
            operations=frozenset({GrantOperation.RETRIEVE}),
            read_clearance=clearance,
        )
    if case == "invalidated":
        h._invalidate_fact_row(path)
    if case == "unknown":
        return h._UNKNOWN_FACT_ID
    if case in ("sibling", "parent"):
        scope = h._SIBLING_SCOPE if case == "sibling" else h._PARENT_SCOPE
        h._insert_fact_row(path, _ELSEWHERE, scope=scope)
        return _ELSEWHERE
    return _OLD


class _Transition(Enum):
    RETRIEVE_BEFORE = auto()
    RETRIEVE_LOCKED = auto()
    RETRIEVE_EXPIRED = auto()
    WITHDRAWN = auto()
    SECOND_CHILD_HIDDEN = auto()
    CORRUPT = auto()
    INVALIDATE_EXPIRED = auto()
    INVALIDATE_REVOKED = auto()
    INVALIDATE_REPLACED = auto()
    INVALIDATE_AND_RETRIEVE_REVOKED = auto()
    REPLACEMENT_HIDDEN = auto()
    INGEST_REVOKED = auto()


class _ClockStep(Enum):
    BACK_VISIBLE = auto()
    BACK_ACROSS_REPLACEMENT = auto()
    # The clock was wound back before the request, and stays there.
    BACK_BEFORE_ADMISSION = auto()
    BACK_BEFORE_PREDECESSOR = auto()
    FORWARD_ACROSS_REPLACEMENT = auto()


_INVALIDATE_TRANSITIONS = {
    _Transition.INVALIDATE_EXPIRED,
    _Transition.INVALIDATE_REVOKED,
    _Transition.INVALIDATE_REPLACED,
    _Transition.INVALIDATE_AND_RETRIEVE_REVOKED,
}
_EXPIRY_TRANSITIONS = {_Transition.INVALIDATE_EXPIRED, _Transition.RETRIEVE_EXPIRED}
_LOCKED_GRANT_TRANSITIONS = {
    _Transition.RETRIEVE_LOCKED,
    _Transition.INVALIDATE_REVOKED,
    _Transition.INVALIDATE_REPLACED,
    _Transition.INVALIDATE_AND_RETRIEVE_REVOKED,
    _Transition.REPLACEMENT_HIDDEN,
    _Transition.INGEST_REVOKED,
}
_GRANT_EXPIRY = h._NOW + timedelta(seconds=1)


@dataclass(frozen=True)
class _Case:
    reason: str
    code: FailureCode | None = None
    seed: str = "own"
    history: Literal["fresh", "committed", "uncommitted", "stored-child"] = "fresh"
    transition: _Transition | None = None
    clock_step: _ClockStep | None = None
    stops_at_admission: bool = False
    changed_body: bool = False
    replacement_classification: Classification = Classification.INTERNAL
    retry_classification: Classification | None = None


_SCOPED_DENIAL = _Case("scoped_correction_denied", FailureCode.AUTHORISATION_DENIED)
_INVALIDATE_DENIAL = _Case(
    "invalidate_grant_not_held", FailureCode.AUTHORISATION_DENIED
)
_REPLAY = _Case("idempotent_replay", history="committed")
_CASES = {
    "own": _Case("own_facts_superseded"),
    "invalidate": _Case("facts_invalidated", seed="invalidate"),
    "unknown": replace(_SCOPED_DENIAL, seed="unknown"),
    "sibling": replace(_SCOPED_DENIAL, seed="sibling"),
    "parent": replace(_SCOPED_DENIAL, seed="parent"),
    "clearance": replace(
        _SCOPED_DENIAL,
        seed="clearance",
        replacement_classification=Classification.PUBLIC,
    ),
    "foreign": _Case(
        "own_supersession_not_source", FailureCode.AUTHORISATION_DENIED, seed="foreign"
    ),
    "validated": _Case(
        "own_supersession_not_candidate",
        FailureCode.AUTHORISATION_DENIED,
        seed="validated",
    ),
    "invalidated": _Case(
        "fact_already_invalidated", FailureCode.INVALID_REQUEST, seed="invalidated"
    ),
    "retrieve-revoked-before": replace(
        _SCOPED_DENIAL, transition=_Transition.RETRIEVE_BEFORE
    ),
    "retrieve-revoked-under-lock": replace(
        _SCOPED_DENIAL, transition=_Transition.RETRIEVE_LOCKED
    ),
    "retrieve-expired-by-lock": replace(
        _SCOPED_DENIAL, history="committed", transition=_Transition.RETRIEVE_EXPIRED
    ),
    "clock-back-fresh": replace(_SCOPED_DENIAL, clock_step=_ClockStep.BACK_VISIBLE),
    "clock-back-replay": replace(_REPLAY, clock_step=_ClockStep.BACK_VISIBLE),
    "live-replay": _REPLAY,
    "withdrawn-replacement": replace(
        _REPLAY, seed="invalidate", transition=_Transition.WITHDRAWN
    ),
    "direct-stored-child": replace(_REPLAY, history="stored-child"),
    "changed-live": _Case(
        "idempotency_conflict",
        FailureCode.IDEMPOTENCY_CONFLICT,
        history="committed",
        changed_body=True,
    ),
    "second-child-hidden": replace(
        _SCOPED_DENIAL,
        history="stored-child",
        transition=_Transition.SECOND_CHILD_HIDDEN,
    ),
    "corrupt-stored-child": _Case(
        "idempotency_record_corrupt",
        history="stored-child",
        transition=_Transition.CORRUPT,
    ),
    **{
        f"invalidate-{change}-{owner}": replace(
            _INVALIDATE_DENIAL, seed=owner, transition=transition
        )
        for owner in ("own", "foreign")
        for change, transition in (
            ("expired", _Transition.INVALIDATE_EXPIRED),
            ("revoked", _Transition.INVALIDATE_REVOKED),
            ("replaced", _Transition.INVALIDATE_REPLACED),
        )
    },
    **{
        f"{'changed' if changed else 'matching'}-revoked-{history}": replace(
            _SCOPED_DENIAL,
            history=history,
            transition=_Transition.RETRIEVE_BEFORE,
            changed_body=changed,
        )
        for history in ("committed", "uncommitted")
        for changed in (False, True)
    },
    **{
        f"changed-hidden-replacement-{history}": replace(
            _SCOPED_DENIAL,
            history=history,
            transition=_Transition.REPLACEMENT_HIDDEN,
            changed_body=True,
            replacement_classification=Classification.RESTRICTED,
        )
        for history in ("committed", "uncommitted")
    },
}


def _correct(
    authority: CairnAuthority,
    targets: tuple[UUID, ...],
    replacement: UUID,
    *,
    key: UUID = _KEY,
    reason: str = _REASON,
) -> MutationOutcome[FactsInvalidated]:
    return authority.invalidate(
        h._agent_actor(),
        InvalidateFacts(targets, reason, replacement),
        idempotency_key=key,
        correlation_id=_CORRELATION_ID,
        reauthorise_at_commit=True,
        expected_scope=_SOURCE,
        allow_own_supersession=True,
    )


def _change_grant(path: Path, transition: _Transition) -> None:
    if transition is _Transition.INVALIDATE_AND_RETRIEVE_REVOKED:
        h._revoke_grant_row(path, h._INVALIDATE_GRANT_ID)
        h._revoke_grant_row(path, h._RETRIEVE_GRANT_ID)
    elif transition in {
        _Transition.INVALIDATE_REVOKED,
        _Transition.INVALIDATE_REPLACED,
    }:
        h._revoke_grant_row(path, h._INVALIDATE_GRANT_ID)
    elif transition is _Transition.INGEST_REVOKED:
        h._revoke_grant_row(path, h._INGEST_GRANT_ID)
    else:
        h._revoke_grant_row(path, h._RETRIEVE_GRANT_ID)
    if transition is _Transition.INVALIDATE_REPLACED:
        h._insert_grant(
            path,
            grant_id=uuid4(),
            segments=(),
            operations=frozenset({GrantOperation.INVALIDATE}),
        )
    if transition in {_Transition.REPLACEMENT_HIDDEN, _Transition.SECOND_CHILD_HIDDEN}:
        h._insert_grant(
            path,
            grant_id=uuid4(),
            segments=(),
            operations=frozenset({GrantOperation.RETRIEVE}),
            read_clearance=Classification.INTERNAL,
        )


def _equivalence_seed(path: Path, case: _Case) -> UUID:
    target = _own_seed(
        path, case.seed, replacement_classification=case.replacement_classification
    )
    lapse = canonical_timestamp(_GRANT_EXPIRY)
    if case.transition in _INVALIDATE_TRANSITIONS:
        h._insert_grant(
            path,
            grant_id=h._INVALIDATE_GRANT_ID,
            segments=(),
            operations=frozenset({GrantOperation.INVALIDATE}),
            expires_at=lapse
            if case.transition is _Transition.INVALIDATE_EXPIRED
            else h._FUTURE_TS,
        )
    if case.transition is _Transition.RETRIEVE_EXPIRED:
        h._revoke_grant_row(path, h._RETRIEVE_GRANT_ID)
        h._insert_grant(
            path,
            grant_id=uuid4(),
            segments=(),
            operations=frozenset({GrantOperation.RETRIEVE}),
            expires_at=lapse,
        )
    return target


def _audit_signature(event: dict[str, Any]) -> tuple[object, ...]:
    return tuple(
        event[name]
        for name in (
            "chain_kind",
            "chain_identity",
            "action_code",
            "outcome",
            "reason_code",
            "safe_request_fingerprint",
        )
    )


def _equivalence_twin(
    catalogue: Catalogue,
    path: Path,
    case: _Case,
    *,
    via_correct: bool,
    absent_key: bool = False,
) -> tuple[object, ...] | None:
    applied: list[_Transition] = []
    target = _equivalence_seed(path, case)
    replacement = own._REPLACEMENT_ID
    bodies: tuple[str, ...] = ("Replacement for the first note",)
    targets: tuple[tuple[UUID, ...], ...] = ((target,),)
    if case.transition is _Transition.SECOND_CHILD_HIDDEN:
        target = h._UNKNOWN_FACT_ID
        assertion = uuid4()
        own._assertion(path, assertion, classification=Classification.RESTRICTED)
        h._insert_fact_row(
            path,
            target,
            assertion_id=assertion,
            classification=Classification.RESTRICTED,
        )
        bodies += ("Replacement for the second note",)
        targets += ((target,),)
    original_time = admission = locked = h._NOW
    match case.clock_step:
        case _ClockStep.BACK_VISIBLE:
            admission = h._NOW + timedelta(minutes=5)
            locked = admission - timedelta(seconds=1)
            if via_correct and case.history == "fresh":
                actual = _remember(
                    _authority_with_gate(path, lambda: admission),
                    bodies,
                    (None,),
                    scope=_SOURCE,
                    key=uuid4(),
                )
                assert isinstance(actual, Committed)
                (replacement,) = actual.value.fact_ids
        case _ClockStep.BACK_ACROSS_REPLACEMENT:
            original_time = h._NOW + timedelta(minutes=5)
            admission = original_time + timedelta(seconds=1)
            locked = original_time - timedelta(seconds=1)
        case _ClockStep.BACK_BEFORE_ADMISSION:
            original_time = h._NOW + timedelta(minutes=5)
            admission = locked = original_time - timedelta(seconds=1)
        case _ClockStep.BACK_BEFORE_PREDECESSOR:
            admission = locked = parse_timestamp(h._TS) - timedelta(seconds=1)
        case _ClockStep.FORWARD_ACROSS_REPLACEMENT:
            original_time = h._NOW + timedelta(minutes=5)
            admission = original_time - timedelta(seconds=1)
            locked = original_time + timedelta(seconds=1)
        case None:
            pass
    if case.transition in _EXPIRY_TRANSITIONS:
        locked = h._NOW + timedelta(hours=1)
    initial_authority = _authority_with_gate(path, lambda: original_time)

    key = _KEY
    child: dict[str, Any] | None = None
    original: Committed[AssertionIngested] | Committed[FactsInvalidated] | None = None
    if case.history == "stored-child" or (
        case.history == "committed" and not via_correct
    ):
        first = _remember(
            initial_authority,
            bodies,
            targets,
            classification=case.replacement_classification,
            scope=_SOURCE,
        )
        assert isinstance(first, Committed)
        original = first
        replacement = dict((old, new) for new, old in _pairs(first.value))[(target,)]
        if case.history == "stored-child":
            (child,) = (
                event
                for event in _events(path)
                if event["action_code"] == "invalidate"
                and event["affected_fact_ids"] == [str(target)]
            )
            child_key = UUID(child["idempotency_key"])
            if via_correct:
                key = child_key
            if case.transition is _Transition.CORRUPT:
                with catalogue.tamper(str(path.resolve()), "data") as connection:
                    connection.execute(
                        "UPDATE idempotency_records SET result_digest = ? "
                        "WHERE operation = 'invalidate' AND idempotency_key = ?",
                        (bytes(32), str(child_key)),
                    )
                applied.append(_Transition.CORRUPT)
    elif case.history == "committed":
        correction = _correct(initial_authority, (target,), replacement)
        assert isinstance(correction, Committed)
        original = correction

    if case.transition is _Transition.WITHDRAWN:
        assert isinstance(
            own.supersede(
                initial_authority,
                fact_ids=(replacement,),
                replacement=None,
                key=uuid4(),
            ),
            Committed,
        )
        applied.append(_Transition.WITHDRAWN)
    if case.transition in {
        _Transition.RETRIEVE_BEFORE,
        _Transition.SECOND_CHILD_HIDDEN,
    }:
        _change_grant(path, case.transition)
        applied.append(case.transition)

    clock_calls: list[datetime] = []

    def clock() -> datetime:
        now = locked if clock_calls else admission
        clock_calls.append(now)
        if case.transition in _EXPIRY_TRANSITIONS and now >= _GRANT_EXPIRY:
            assert admission < _GRANT_EXPIRY
            applied.append(case.transition)
        return now

    def change_grant_under_lock_window(race_path: Path) -> None:
        transition = case.transition
        assert transition in _LOCKED_GRANT_TRANSITIONS
        assert clock_calls == [admission]
        _change_grant(race_path, transition)
        applied.append(transition)

    store = catalogue_store(path)
    writer_gate = threading.Lock()

    def audit_clock() -> datetime:
        return locked

    transactions: CatalogueTransactions
    if case.transition in _LOCKED_GRANT_TRANSITIONS:
        transactions = h._GrantRaceTransactions(
            store,
            writer_gate=writer_gate,
            clock=audit_clock,
            uuid_factory=uuid4,
            interfere=change_grant_under_lock_window,
            data_path=path,
        )
    else:
        transactions = CatalogueTransactions(
            store, writer_gate=writer_gate, clock=audit_clock, uuid_factory=uuid4
        )
    authority = _authority_with_gate(
        path, clock, transactions=transactions, store=store
    )
    before = _custody_snapshot(path)
    before_events = {event["event_id"] for event in _events(path)}

    def run() -> MutationOutcome[FactsInvalidated] | MutationOutcome[AssertionIngested]:
        reason = "A changed correction reason" if case.changed_body else _REASON
        if via_correct:
            return _correct(authority, (target,), replacement, key=key, reason=reason)
        change_reason = case.clock_step in {
            _ClockStep.BACK_ACROSS_REPLACEMENT,
            _ClockStep.BACK_BEFORE_ADMISSION,
            _ClockStep.BACK_BEFORE_PREDECESSOR,
        }
        request_bodies = (
            ("A changed replacement body",)
            if case.changed_body and not change_reason
            else bodies
        )
        return _remember(
            authority,
            request_bodies,
            targets,
            key=uuid4() if absent_key else key,
            reason=reason if change_reason else _REASON,
            classification=case.replacement_classification
            if case.retry_classification is None
            else case.retry_classification,
            scope=_SOURCE,
        )

    if case.transition is _Transition.CORRUPT:
        with pytest.raises(CatalogueTransactionError) as caught:
            run()
        assert caught.value.code == case.reason
        assert _custody_snapshot(path) == before
        assert applied == [case.transition]
        return None

    result = run()
    assert applied == ([] if case.transition is None else [case.transition])
    if case.clock_step is not None or case.transition in _EXPIRY_TRANSITIONS:
        assert clock_calls == (
            [admission] if case.stops_at_admission else [admission, locked]
        )
    added = [event for event in _events(path) if event["event_id"] not in before_events]
    if case.code is not None:
        assert isinstance(result, Rejected)
        assert result.failure.code == case.code
        (event,) = added
        assert event["event_id"] == str(result.audit_receipt.event_id)
    elif case.history == "fresh":
        assert isinstance(result, Committed)
        if via_correct:
            (event,) = added
        else:
            ingest, event = added
            assert _audit_signature(ingest) == (
                "realm",
                _SOURCE.realm,
                "ingest",
                "allow",
                "assertion_ingested",
                None,
            )
            assert isinstance(result.value, AssertionIngested)
            (replacement,) = result.value.fact_ids
        assert event["grant_id"] == str(
            h._INVALIDATE_GRANT_ID if case.seed == "invalidate" else h._INGEST_GRANT_ID
        )
        assert event["affected_fact_ids"] == [str(target)]
        assert (str(target), str(replacement)) in _invalidations(path)
    else:
        assert isinstance(result, Replayed)
        assert original is not None
        if via_correct and case.history == "stored-child":
            assert child is not None
            assert result.mutation_receipt.mutation_id == UUID(child["mutation_id"])
            assert isinstance(result.value, FactsInvalidated)
            assert result.value.fact_ids == (target,)
            assert result.value.invalidated_at == original_time
        else:
            assert result.value == original.value
            assert result.mutation_receipt == original.mutation_receipt
        (event,) = added
        assert event["event_id"] == str(result.audit_receipt.event_id)

    expected_action = "invalidate"
    if not via_correct and case.reason in {
        "idempotency_conflict",
        "idempotent_replay",
        "ingest_grant_not_held",
    }:
        expected_action = "ingest"
    instance = case.reason == "scoped_correction_denied" or case.reason.startswith(
        "own_supersession_not_"
    )
    fingerprint = None
    if case.reason.startswith("own_supersession_not_"):
        fingerprint = hashlib.sha256(json.dumps([str(target)]).encode()).hexdigest()
    assert _audit_signature(event) == (
        "instance" if instance else "realm",
        str(h._INSTANCE_ID) if instance else _SOURCE.realm,
        expected_action,
        "deny" if case.code is not None else "allow",
        case.reason,
        fingerprint,
    )
    if not isinstance(result, Committed):
        after = _custody_snapshot(path)
        for table in (
            "facts",
            "assertions",
            "fact_invalidations",
            "idempotency_records",
            "evidence_records",
            "evidence_outbox",
            "projection_outbox",
        ):
            assert after[table] == before[table]
    chain_kind, chain_identity, _, outcome, reason, observed_fingerprint = (
        _audit_signature(event)
    )
    return (
        chain_kind,
        chain_identity,
        outcome,
        reason,
        observed_fingerprint,
        result.failure if isinstance(result, Rejected) else None,
    )


@pytest.mark.parametrize("name", sorted(_CASES))
def test_supersedes_admits_and_refuses_exactly_what_correct_does(
    catalogue: Catalogue, tmp_path: Path, name: str
) -> None:
    """Run the same lifecycle and compare correction-visible outcomes and audits."""
    remembered = _equivalence_twin(
        catalogue, tmp_path / "remember", _CASES[name], via_correct=False
    )
    corrected = _equivalence_twin(
        catalogue, tmp_path / "correct", _CASES[name], via_correct=True
    )
    assert remembered == corrected


@pytest.mark.parametrize(
    "difference",
    [
        "changed-retry-after-rewind",
        "matching-retry-after-recovery",
        "rewind-with-invalidate-grant-loss",
    ],
)
def test_accepted_clock_step_difference_from_correct(
    catalogue: Catalogue, tmp_path: Path, difference: str
) -> None:
    # Pin the accepted differences when the clock crosses the
    # stored replacement's recording time during the request.
    case = replace(
        _SCOPED_DENIAL,
        seed="invalidate",
        history="stored-child",
        clock_step=_ClockStep.BACK_ACROSS_REPLACEMENT,
    )
    if difference == "changed-retry-after-rewind":
        case = replace(case, changed_body=True)
        remember = replace(
            case, code=FailureCode.IDEMPOTENCY_CONFLICT, reason="idempotency_conflict"
        )
        correct = case
        _equivalence_twin(
            catalogue, tmp_path / "absent-key", case, via_correct=False, absent_key=True
        )
    elif difference == "matching-retry-after-recovery":
        case = replace(case, clock_step=_ClockStep.FORWARD_ACROSS_REPLACEMENT)
        remember = replace(case, code=None, reason="idempotent_replay")
        correct = replace(case, stops_at_admission=True)
    else:
        assert difference == "rewind-with-invalidate-grant-loss"
        case = replace(case, seed="own", transition=_Transition.INVALIDATE_REVOKED)
        remember = replace(case, reason="invalidate_grant_not_held")
        correct = case
    assert _equivalence_twin(
        catalogue, tmp_path / "remember", remember, via_correct=False
    ) != _equivalence_twin(catalogue, tmp_path / "correct", correct, via_correct=True)


_SCOPED_DENIAL_ON_THE_INSTANCE_CHAIN = (
    "instance",
    str(h._INSTANCE_ID),
    "deny",
    "scoped_correction_denied",
)


def test_a_changed_reason_after_a_rewind_conflicts_but_correct_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # Contract: with the clock wound back, before admission, to a time at
    # which the saved replacement is in the future, a remember retry with a
    # changed reason returns idempotency_conflict, while scoped correct is
    # refused at admission. Every grant and the predecessor stay visible.
    case = replace(
        _SCOPED_DENIAL,
        seed="invalidate",
        history="stored-child",
        clock_step=_ClockStep.BACK_BEFORE_ADMISSION,
        changed_body=True,
    )
    remember = replace(
        case, code=FailureCode.IDEMPOTENCY_CONFLICT, reason="idempotency_conflict"
    )
    # The twin checks where each stopped, by its readings of the clock.
    remembered = _equivalence_twin(
        catalogue, tmp_path / "remember", remember, via_correct=False
    )
    corrected = _equivalence_twin(
        catalogue,
        tmp_path / "correct",
        replace(case, stops_at_admission=True),
        via_correct=True,
    )
    assert remembered is not None
    assert corrected is not None
    assert remembered[:4] == (
        "realm",
        _SOURCE.realm,
        "deny",
        "idempotency_conflict",
    )
    assert corrected[:4] == _SCOPED_DENIAL_ON_THE_INSTANCE_CHAIN


def test_a_rewind_past_the_predecessor_denies_remember_before_any_conflict(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # Contract: live grants alone do not keep a predecessor visible. The same
    # changed retry, with the clock wound back past the predecessor's own
    # recording time, is denied at admission instead of conflicting.
    case = replace(
        _SCOPED_DENIAL,
        seed="invalidate",
        history="stored-child",
        clock_step=_ClockStep.BACK_BEFORE_PREDECESSOR,
        changed_body=True,
        stops_at_admission=True,
    )
    remembered = _equivalence_twin(
        catalogue, tmp_path / "remember", case, via_correct=False
    )
    corrected = _equivalence_twin(
        catalogue, tmp_path / "correct", case, via_correct=True
    )
    assert remembered is not None
    assert remembered[:4] == _SCOPED_DENIAL_ON_THE_INSTANCE_CHAIN
    assert remembered == corrected


def test_retrieve_and_invalidate_lost_in_a_rewind_are_both_denied_on_the_instance_chain(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # Contract: the replacement becomes future at the lock and the admitted
    # invalidate grant is lost in the same window. With retrieve standing
    # kept, remember records invalidate_grant_not_held on the realm chain
    # (test_accepted_clock_step_difference_from_correct); with it lost too,
    # both denials are recorded on the instance chain.
    case = replace(
        _SCOPED_DENIAL,
        history="stored-child",
        clock_step=_ClockStep.BACK_ACROSS_REPLACEMENT,
        transition=_Transition.INVALIDATE_AND_RETRIEVE_REVOKED,
    )
    remembered = _equivalence_twin(
        catalogue, tmp_path / "remember", case, via_correct=False
    )
    corrected = _equivalence_twin(
        catalogue, tmp_path / "correct", case, via_correct=True
    )
    assert remembered is not None
    assert remembered[:4] == _SCOPED_DENIAL_ON_THE_INSTANCE_CHAIN
    assert remembered == corrected


@pytest.mark.parametrize(
    "retry_classification",
    [Classification.INTERNAL, Classification.RESTRICTED],
    ids=["reclassified", "kept"],
)
def test_clearance_lowered_before_the_lock_decides_remember_and_correct_differently(
    catalogue: Catalogue, tmp_path: Path, retry_classification: Classification
) -> None:
    # A superseding remember committed a restricted replacement; its key is
    # retried with the same targets and reason, and the caller's retrieve
    # clearance drops to internal between admission and the writer lock.
    # Correct retries with the stored replacement, which is now hidden, so it
    # is refused as a scoped denial. A remember whose draft is reclassified
    # internal differs from the stored command, so it is refused as an
    # idempotency conflict on the realm chain. Admission and the writer-lock
    # checks on the predecessors and the pending draft have already run; the
    # conflict is reported before the check of the saved replacement.
    # A remember that keeps the stored classification agrees with correct.
    case = replace(
        _SCOPED_DENIAL,
        history="committed",
        transition=_Transition.REPLACEMENT_HIDDEN,
        replacement_classification=Classification.RESTRICTED,
    )
    remember = replace(case, retry_classification=retry_classification)
    if retry_classification is Classification.INTERNAL:
        remember = replace(
            remember,
            code=FailureCode.IDEMPOTENCY_CONFLICT,
            reason="idempotency_conflict",
        )
    remembered = _equivalence_twin(
        catalogue, tmp_path / "remember", remember, via_correct=False
    )
    corrected = _equivalence_twin(
        catalogue, tmp_path / "correct", case, via_correct=True
    )
    # The twin has already checked each action code: ingest for the
    # remember conflict, invalidate for every scoped denial.
    assert remembered is not None
    assert corrected is not None
    assert isinstance(corrected[5], StableFailure)
    assert corrected[5].code is FailureCode.AUTHORISATION_DENIED
    assert isinstance(remembered[5], StableFailure)
    assert remembered[5].code is (
        FailureCode.IDEMPOTENCY_CONFLICT
        if retry_classification is Classification.INTERNAL
        else FailureCode.AUTHORISATION_DENIED
    )
    assert corrected[:4] == (
        "instance",
        str(h._INSTANCE_ID),
        "deny",
        "scoped_correction_denied",
    )
    if retry_classification is Classification.INTERNAL:
        assert remembered[:4] == (
            "realm",
            _SOURCE.realm,
            "deny",
            "idempotency_conflict",
        )
        assert remembered != corrected
    else:
        assert remembered == corrected


def test_ingest_revoked_before_the_lock_denies_remember_but_correct_replays(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # Contract: with a steady clock, if only the ingest grant is revoked after
    # admission, a remember retry is denied with ingest_grant_not_held while
    # the same scoped correct retry by a caller with invalidate standing
    # replays. Both callers hold an explicit invalidate grant; the matching
    # retry follows a committed first request under the same key.
    case = replace(_REPLAY, seed="invalidate", transition=_Transition.INGEST_REVOKED)
    remember = replace(
        case, code=FailureCode.AUTHORISATION_DENIED, reason="ingest_grant_not_held"
    )
    # The twin checks the revocation ran inside the lock window, one event,
    # the action code and unchanged custody.
    remembered = _equivalence_twin(
        catalogue, tmp_path / "remember", remember, via_correct=False
    )
    corrected = _equivalence_twin(
        catalogue, tmp_path / "correct", case, via_correct=True
    )
    assert remembered is not None
    assert corrected is not None
    assert isinstance(remembered[5], StableFailure)
    assert remembered[5].code is FailureCode.AUTHORISATION_DENIED
    assert remembered[:4] == ("realm", _SOURCE.realm, "deny", "ingest_grant_not_held")
    assert corrected[5] is None
    assert corrected[:4] == ("realm", _SOURCE.realm, "allow", "idempotent_replay")


@pytest.mark.parametrize(
    "corruption",
    [
        "missing-child",
        "preview-without-child-key",
        "wrong-replacement",
        "wrong-targets",
        "wrong-order",
    ],
)
def test_verifier_rejects_unreplayable_parent_supersession(
    catalogue: Catalogue, tmp_path: Path, corruption: str
) -> None:
    _seed(tmp_path)
    olds = tuple(
        sorted(
            _ingest_facts(
                tmp_path,
                bodies=("first predecessor", "second predecessor"),
                requested_trust=TrustClass.CANDIDATE,
            ),
            key=str,
            reverse=True,
        )
    )
    bodies = ("replacement", "another fact")
    supersedes = (olds, None)
    authority = _authority(tmp_path)
    assert isinstance(_remember(authority, bodies, supersedes), Committed)
    assert _verify(catalogue, tmp_path).invalidation_count == 2
    assert isinstance(_remember(authority, bodies, supersedes), Replayed)
    _corrupt_parent_supersession(catalogue, tmp_path, corruption)
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, tmp_path)
    assert caught.value.code == "idempotency_invalid"


def _corrupt_parent_supersession(
    catalogue: Catalogue, path: Path, corruption: str
) -> None:
    with catalogue.tamper(str(path.resolve()), "data") as connection:
        [(stored,)] = connection.execute(
            "SELECT result_bytes FROM idempotency_records "
            "WHERE operation = 'ingest' AND idempotency_key = ?",
            (str(_KEY),),
        ).fetchall()
        document = json.loads(cast(bytes, stored))
        result = document["result"]
        (entry,) = result["supersessions"]
        if corruption == "missing-child":
            entry["child_key"] = str(uuid4())
        elif corruption == "preview-without-child-key":
            del entry["child_key"]
            del entry["command_fact_ids"]
        elif corruption == "wrong-replacement":
            (other,) = set(result["fact_ids"]) - {entry["fact_id"]}
            entry["fact_id"] = other
        elif corruption == "wrong-targets":
            entry["supersedes"].pop()
            entry["command_fact_ids"] = entry["supersedes"]
        else:
            assert corruption == "wrong-order"
            entry["command_fact_ids"].reverse()
        raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        connection.execute(
            "UPDATE idempotency_records SET result_bytes = ?, result_digest = ? "
            "WHERE operation = 'ingest' AND idempotency_key = ?",
            (raw, hashlib.sha256(raw).digest(), str(_KEY)),
        )


@pytest.mark.parametrize("corruption", ["list-removed", "last-child-omitted"])
def test_verifier_requires_the_parent_receipt_to_claim_every_linked_child(
    catalogue: Catalogue, tmp_path: Path, corruption: str
) -> None:
    # Each child's hashed event names its parent, so the chain itself says
    # how many corrections the ingest made. A receipt edited to claim fewer
    # is otherwise consistent: every remaining entry still verifies.
    _seed(tmp_path)
    first, second = _ingest_facts(
        tmp_path,
        bodies=("first predecessor", "second predecessor"),
        requested_trust=TrustClass.CANDIDATE,
    )
    assert isinstance(
        _remember(
            _authority(tmp_path),
            ("first replacement", "second replacement"),
            ((first,), (second,)),
        ),
        Committed,
    )
    assert _verify(catalogue, tmp_path).invalidation_count == 2
    events = _events(tmp_path)
    (parent,) = (
        event
        for event in events
        if event["action_code"] == "ingest" and event["idempotency_key"] == str(_KEY)
    )
    children = [event for event in events if event.get("parent_mutation_id")]
    assert [child["parent_mutation_id"] for child in children] == [
        parent["mutation_id"]
    ] * 2
    assert {child["schema"] for child in children} == {"cairn.audit/v2"}
    assert parent["schema"] == "cairn.audit/v1"
    with catalogue.tamper(str(tmp_path.resolve()), "data") as connection:
        [(stored,)] = connection.execute(
            "SELECT result_bytes FROM idempotency_records "
            "WHERE operation = 'ingest' AND idempotency_key = ?",
            (str(_KEY),),
        ).fetchall()
        document = json.loads(cast(bytes, stored))
        if corruption == "list-removed":
            del document["result"]["supersessions"]
        else:
            document["result"]["supersessions"].pop()
        raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        connection.execute(
            "UPDATE idempotency_records SET result_bytes = ?, result_digest = ? "
            "WHERE operation = 'ingest' AND idempotency_key = ?",
            (raw, hashlib.sha256(raw).digest(), str(_KEY)),
        )
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, tmp_path)
    assert caught.value.code == "idempotency_invalid"


def test_verifier_rejects_two_parents_claiming_each_others_child(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # Swapping the child keys between two receipts leaves each parent with
    # one claimed child and one linked event, so the counts still agree.
    # Each claimed child names the other parent and sits under the other
    # ingest in the chain.
    _seed(tmp_path)
    first, second = _ingest_facts(
        tmp_path,
        bodies=("first predecessor", "second predecessor"),
        requested_trust=TrustClass.CANDIDATE,
    )
    authority = _authority(tmp_path)
    other = uuid4()
    assert isinstance(
        _remember(authority, ("first replacement",), ((first,),)), Committed
    )
    assert isinstance(
        _remember(authority, ("second replacement",), ((second,),), key=other),
        Committed,
    )
    assert _verify(catalogue, tmp_path).invalidation_count == 2
    with catalogue.tamper(str(tmp_path.resolve()), "data") as connection:
        documents = {}
        for key in (_KEY, other):
            [(stored,)] = connection.execute(
                "SELECT result_bytes FROM idempotency_records "
                "WHERE operation = 'ingest' AND idempotency_key = ?",
                (str(key),),
            ).fetchall()
            documents[key] = json.loads(cast(bytes, stored))
        (mine,) = documents[_KEY]["result"]["supersessions"]
        (theirs,) = documents[other]["result"]["supersessions"]
        mine["child_key"], theirs["child_key"] = theirs["child_key"], mine["child_key"]
        for key, document in documents.items():
            raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
            connection.execute(
                "UPDATE idempotency_records SET result_bytes = ?, result_digest = ? "
                "WHERE operation = 'ingest' AND idempotency_key = ?",
                (raw, hashlib.sha256(raw).digest(), str(key)),
            )
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, tmp_path)
    assert caught.value.code == "idempotency_invalid"


def test_verifier_rejects_child_time_moved_in_receipt_and_rows(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # A later time written consistently into the child receipt and its
    # invalidation rows would delay the supersession; the replacement fact's
    # recording time is the writer's single clock reading and still differs.
    _seed(tmp_path)
    olds = _ingest_facts(
        tmp_path,
        bodies=("first predecessor", "second predecessor"),
        requested_trust=TrustClass.CANDIDATE,
    )
    assert isinstance(
        _remember(_authority(tmp_path), ("replacement",), (olds,)), Committed
    )
    assert _verify(catalogue, tmp_path).invalidation_count == 2
    with catalogue.tamper(str(tmp_path.resolve()), "data") as connection:
        [(parent,)] = connection.execute(
            "SELECT result_bytes FROM idempotency_records "
            "WHERE operation = 'ingest' AND idempotency_key = ?",
            (str(_KEY),),
        ).fetchall()
        (entry,) = json.loads(cast(bytes, parent))["result"]["supersessions"]
        [(stored,)] = connection.execute(
            "SELECT result_bytes FROM idempotency_records "
            "WHERE operation = 'invalidate' AND idempotency_key = ?",
            (entry["child_key"],),
        ).fetchall()
        document = json.loads(cast(bytes, stored))
        result = document["result"]
        shifted = canonical_timestamp(
            parse_timestamp(result["invalidated_at"]) + timedelta(days=1)
        )
        result["invalidated_at"] = shifted
        raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        connection.execute(
            "UPDATE idempotency_records SET result_bytes = ?, result_digest = ? "
            "WHERE operation = 'invalidate' AND idempotency_key = ?",
            (raw, hashlib.sha256(raw).digest(), entry["child_key"]),
        )
        for target in entry["supersedes"]:
            connection.execute(
                "UPDATE fact_invalidations SET invalidated_at = ? WHERE fact_id = ?",
                (shifted, target),
            )
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, tmp_path)
    assert caught.value.code == "idempotency_invalid"


@pytest.mark.parametrize(
    ("case", "code", "reason"),
    [
        (
            "unknown-target",
            FailureCode.AUTHORISATION_DENIED,
            "scoped_correction_denied",
        ),
        ("unknown-realm", FailureCode.AUTHORISATION_DENIED, "realm_not_found"),
        ("no-ingest", FailureCode.AUTHORISATION_DENIED, "ingest_grant_not_held"),
    ],
)
def test_correction_admission_releases_read_before_auditing_denial(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    code: FailureCode,
    reason: str,
) -> None:
    target = _own_seed(tmp_path, "unknown")
    scope = _SOURCE
    if case == "unknown-realm":
        scope = Scope("unknown", _SOURCE.segments)
    elif case == "no-ingest":
        h._revoke_grant_row(tmp_path, h._INGEST_GRANT_ID)
    store = catalogue_store(tmp_path)
    if isinstance(store, CheckedStore):
        # Exercise the real PostgreSQL pool and bound the bad path's wait.
        store._pool.resize(1, 1)
        monkeypatch.setattr(store, "_pool_timeout", 1.0)
    else:
        read, write = store.read, store.write
        checked_out = False

        @contextmanager
        def one_slot_read() -> Iterator[StoreConnection]:
            nonlocal checked_out
            assert not checked_out
            checked_out = True
            try:
                with read() as connection:
                    yield connection
            finally:
                checked_out = False

        @contextmanager
        def one_slot_write() -> Iterator[StoreWriteConnection]:
            if checked_out:
                raise StoreError("store_no_connection")
            with write() as connection:
                yield connection

        monkeypatch.setattr(store, "read", one_slot_read)
        monkeypatch.setattr(store, "write", one_slot_write)

    authority = _authority_with_gate(tmp_path, lambda: h._NOW, store=store)
    remembered = _remember(authority, ("Replacement",), ((target,),), scope=scope)
    denial = _denial(tmp_path, remembered)
    assert denial[0] == code
    assert denial[-3:] == (
        "instance",
        "invalidate" if case == "unknown-target" else "ingest",
        reason,
    )
    if case == "unknown-target":
        corrected = _correct(authority, (target,), own._REPLACEMENT_ID)
        assert denial == _denial(tmp_path, corrected)


# --- (b) no existence oracle --------------------------------------------------


def test_unknown_hidden_and_foreign_facts_are_refused_alike(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Publicly one refusal, recorded on the instance chain with no detail,
    whether the fact does not exist, exists out of sight, or exists in sight
    but is another principal's."""
    seen: set[tuple[object, ...]] = set()
    for case in ("unknown", "sibling", "foreign"):
        path = tmp_path / case
        path.mkdir()
        named = _own_seed(path, case)
        result = _remember(h._authority(path), ("body",), ((named,),), scope=_SOURCE)
        assert isinstance(result, Rejected)
        seen.add(
            (
                result.failure.code,
                result.failure.safe_message,
                result.failure.retry,
                result.failure.detail,
                result.audit_receipt.chain_kind.value,
            )
        )
    assert seen == {
        (
            FailureCode.AUTHORISATION_DENIED,
            AUTHORISATION_DENIED_MESSAGE,
            RetryClass.NEVER,
            None,
            "instance",
        )
    }


def test_recall_lists_only_predecessors_the_reader_may_see(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A predecessor out of the request's scope or above the reader's
    clearance is not named on the hit, though the link exists."""
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=(), read_clearance=Classification.INTERNAL)
    (new,) = _ingest_facts(
        tmp_path, bodies=("quartz current",), requested_trust=TrustClass.CANDIDATE
    )
    (seen,) = _ingest_facts(
        tmp_path, bodies=("quartz seen",), requested_trust=TrustClass.CANDIDATE
    )
    (restricted,) = _ingest_facts(
        tmp_path,
        bodies=("quartz restricted",),
        requested_trust=TrustClass.CANDIDATE,
        classification=Classification.RESTRICTED,
    )
    (sibling,) = _ingest_facts(
        tmp_path,
        bodies=("quartz sibling",),
        requested_trust=TrustClass.CANDIDATE,
        scope=Scope(_SCOPE.realm, (_SIBLING_JOB,)),
    )
    for old in (seen, restricted, sibling):
        result = _authority(tmp_path).invalidate(
            _agent_actor(),
            InvalidateFacts((old,), "superseded", new),
            idempotency_key=uuid4(),
            correlation_id=_CORRELATION_ID,
        )
        assert isinstance(result, Committed)
    recalled = _memory(tmp_path, now=_NOW + timedelta(seconds=1)).recall(
        _agent_actor(),
        memory.Recall(
            _SCOPE, "quartz", trust_filters=frozenset({TrustClass.CANDIDATE})
        ),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(recalled, memory.RecallResult)
    assert [(hit.fact.fact_id, hit.supersedes) for hit in recalled.hits] == [
        (new, (seen,))
    ]


def test_a_hit_names_at_most_the_bound_and_its_cost_is_counted(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    olds = _ingest_facts(
        tmp_path,
        bodies=tuple(f"stale {n}" for n in range(MAX_FACT_SUPERSEDES + 1)),
        requested_trust=TrustClass.CANDIDATE,
    )
    result = _remember(_authority(tmp_path), ("quartz current",), (olds,))
    assert isinstance(result, Committed)
    query = memory.Recall(
        _SCOPE, "quartz", trust_filters=frozenset({TrustClass.CANDIDATE})
    )
    recalled = _memory(tmp_path, now=_NOW + timedelta(seconds=1)).recall(
        _agent_actor(), query, correlation_id=_CORRELATION_ID
    )
    assert isinstance(recalled, memory.RecallResult)
    (hit,) = recalled.hits
    assert hit.supersedes == tuple(sorted(olds, key=str))[:MAX_FACT_SUPERSEDES]
    cost = len(memory._json(memory_value(hit)))
    assert "supersedes" in cast(dict[str, object], memory_value(hit))
    assert recalled.budget_consumed == cost
    short = _memory(tmp_path, now=_NOW + timedelta(seconds=1)).recall(
        _agent_actor(), replace(query, budget=cost - 1), correlation_id=_CORRELATION_ID
    )
    assert isinstance(short, memory.RecallResult)
    assert short.hits == () and short.budget_exhausted


def test_predecessor_lookup_bounds_rows_in_sql_and_batches_the_page(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_catalogue(tmp_path)
    _seed_agent(tmp_path, segments=(), read_clearance=Classification.INTERNAL)
    replacements = _ingest_facts(
        tmp_path,
        bodies=("quartz first", "quartz second"),
        requested_trust=TrustClass.CANDIDATE,
    )
    expected: dict[UUID, tuple[UUID, ...]] = {}
    for replacement in replacements:
        visible: list[UUID] = []
        # The helper mints ascending IDs. Hidden IDs precede the SQL cut.
        for classification, count in (
            (Classification.RESTRICTED, 40),
            (Classification.INTERNAL, 80),
            (Classification.INTERNAL, 80),
            (Classification.INTERNAL, 80),
        ):
            older = _ingest_facts(
                tmp_path,
                bodies=tuple(f"older {n}" for n in range(count)),
                requested_trust=TrustClass.CANDIDATE,
                classification=classification,
            )
            result = _authority(tmp_path).invalidate(
                _agent_actor(),
                InvalidateFacts(older, "replaced", replacement),
                idempotency_key=uuid4(),
                correlation_id=_CORRELATION_ID,
            )
            assert isinstance(result, Committed)
            if classification is Classification.INTERNAL:
                visible.extend(older)
        expected[replacement] = tuple(sorted(visible)[:MAX_FACT_SUPERSEDES])
    now = _NOW + timedelta(seconds=1)
    executed: list[tuple[str, tuple[object, ...], int]] = []
    with catalogue_store(tmp_path).read() as connection:
        fetch = fetch_from(connection)

        def record(
            sql: str, parameters: Sequence[object] = ()
        ) -> tuple[tuple[object, ...], ...]:
            rows = fetch(sql, parameters)
            executed.append((sql, tuple(parameters), len(rows)))
            return rows

        found = memory._superseded(
            record, replacements, _SCOPE, CLEARANCE_ORDER[Classification.INTERNAL], now
        )
    ((query, parameters, returned),) = executed
    assert returned == len(replacements) * MAX_FACT_SUPERSEDES
    assert found == expected
    name = catalogue.name_of(tmp_path)
    assert name is not None
    database = catalogue.database(name)
    with psycopg.connect(database.conninfo().reveal()) as pg:
        pg.execute("SET LOCAL search_path = cairn, pg_catalog")
        pg.execute("ANALYZE cairn.fact_invalidations")
        pg.execute("ANALYZE cairn.facts")
        # In this fixture each replacement owns half of a 560-row table,
        # so a sequential scan with a hash join is the cheaper plan and
        # the planner rightly takes it. The assertion is that the bounded
        # plan exists: the reverse index carries both the replacement and
        # the SQL cut, which is what a large table with ordinary
        # selectivity gets.
        pg.execute("SET LOCAL enable_seqscan = off")
        pg.execute("SET LOCAL enable_hashjoin = off")
        pg.execute("SET LOCAL enable_mergejoin = off")
        plan = "\n".join(
            row[0]
            for row in pg.execute("EXPLAIN (ANALYZE) " + to_pyformat(query), parameters)
        )
    assert "ix_fact_invalidations_superseded_fact" in plan, plan
    assert "Index Cond: ((superseded_by = r.fact_id) AND (fact_id <= " in plan, plan
    print(plan)

    lookups: list[tuple[UUID, ...]] = []
    lookup = memory._superseded

    def count_call(
        fetch: Fetch, ids: Iterable[UUID], scope: Scope, ceiling: int, now: datetime
    ) -> dict[UUID, tuple[UUID, ...]]:
        identities = tuple(ids)
        lookups.append(identities)
        return lookup(fetch, identities, scope, ceiling, now)

    monkeypatch.setattr(memory_pages, "_superseded", count_call)
    page = _page(tmp_path, RecallPage(_SCOPE, "quartz"), now=now)
    assert {
        hit.memory.fact.fact_id: hit.memory.supersedes for hit in page.hits
    } == expected
    assert len(lookups) == 1 and set(lookups[0]) == set(replacements)

    replacement = replacements[0]
    # A self-reference stored before correct refused one (v2.0.2): written
    # as a row, since no command produces it any more. Reads still bound it.
    with catalogue_store(tmp_path).write() as connection:
        connection.execute(
            h._WITHDRAW,
            (
                str(replacement),
                canonical_timestamp(now),
                str(_agent_actor().principal_id),
                str(replacement),
                Utf8Text("old self-reference"),
            ),
        )
    with catalogue_store(tmp_path).read() as connection:
        assert memory._superseded(
            fetch_from(connection),
            (replacement,),
            _SCOPE,
            CLEARANCE_ORDER[Classification.INTERNAL],
            now,
        ) == {replacement: expected[replacement]}


# --- (c) atomicity: one wins, the other is refused cleanly -------------------


def _authority_with_gate(
    path: Path,
    clock: Callable[[], datetime],
    *,
    transactions: CatalogueTransactions | None = None,
    store: CatalogueStore | None = None,
) -> CairnAuthority:
    if store is None:
        store = catalogue_store(path)
    return CairnAuthority(
        store,
        transactions
        or CatalogueTransactions(
            store,
            writer_gate=threading.Lock(),
            clock=clock,
            uuid_factory=uuid4,
        ),
        clock=clock,
        uuid_factory=uuid4,
        exact_evidence_enabled=True,
        screen=SecretScreen(),
    )


@pytest.mark.parametrize("first", ["correct", "remember", "race"])
def test_a_concurrent_correct_and_supersede_of_one_fact(
    catalogue: Catalogue, tmp_path: Path, first: str
) -> None:
    """Two writers with their own writer gates on one catalogue: exactly one
    invalidates the fact; the other is fact_already_invalidated, and a
    refused remember leaves no new fact behind."""
    _own_seed(tmp_path, "invalidate")
    facts = _fact_count(tmp_path)
    outcomes: dict[str, object] = {}
    barrier = threading.Barrier(2, timeout=30)
    # Built here: the catalogue fixture's stores are made on the test's
    # thread. Each has its own writer gate, as two processes would.
    authorities = {
        name: _authority_with_gate(tmp_path, lambda: h._NOW)
        for name in ("correct", "remember")
    }
    calls: dict[str, Callable[[], object]] = {
        "correct": lambda: own.supersede(authorities["correct"], key=uuid4()),
        "remember": lambda: _remember(
            authorities["remember"],
            ("replacement",),
            ((_OLD,),),
            scope=_SOURCE,
            key=uuid4(),
        ),
    }

    def run(name: str) -> None:
        # Anything raised is kept as the outcome and judged on the test's
        # thread; nothing here may fail the test from inside product code.
        try:
            if first == "race":
                barrier.wait()
            outcomes[name] = calls[name]()
        except BaseException as error:  # noqa: BLE001
            outcomes[name] = error

    order = ["remember", "correct"] if first == "remember" else ["correct", "remember"]
    if first == "race":
        threads = [threading.Thread(target=run, args=(name,)) for name in order]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    else:
        for name in order:
            run(name)

    winners = [name for name, out in outcomes.items() if isinstance(out, Committed)]
    assert len(winners) == 1
    (loser,) = set(outcomes) - set(winners)
    refused = outcomes[loser]
    assert isinstance(refused, Rejected)
    assert refused.failure.code is FailureCode.INVALID_REQUEST
    assert _denial(tmp_path, refused)[-1] == "fact_already_invalidated"
    assert len(_invalidations(tmp_path)) == 1
    assert _fact_count(tmp_path) == facts + (winners == ["remember"])


def test_two_remembers_racing_for_one_target_leave_only_winner_custody(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _own_seed(tmp_path, "invalidate")
    before = _custody_snapshot(tmp_path)
    events_before = len(_events(tmp_path))
    authorities = [_authority_with_gate(tmp_path, lambda: h._NOW) for _ in range(2)]
    keys = [uuid4(), uuid4()]
    barrier = threading.Barrier(2, timeout=30)

    def compete(index: int) -> MutationOutcome[AssertionIngested]:
        barrier.wait()
        return _remember(
            authorities[index],
            (f"Rival replacement {index}",),
            ((_OLD,),),
            scope=_SOURCE,
            key=keys[index],
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(compete, range(2)))
    (winner,) = [
        index for index, result in enumerate(outcomes) if isinstance(result, Committed)
    ]
    committed, denied = outcomes[winner], outcomes[1 - winner]
    assert isinstance(committed, Committed) and isinstance(denied, Rejected)
    assert denied.failure.code is FailureCode.INVALID_REQUEST
    assert _denial(tmp_path, denied)[-1] == "fact_already_invalidated"
    (new,) = committed.value.fact_ids
    assert _invalidations(tmp_path) == [(str(_OLD), str(new))]
    assert (f"Rival replacement {winner}", str(new)) in _rows(
        tmp_path, "SELECT body, fact_id FROM facts"
    )
    added = _events(tmp_path)[events_before:]
    assert [(event["outcome"], event["action_code"]) for event in added] == [
        ("allow", "ingest"),
        ("allow", "invalidate"),
        ("deny", "invalidate"),
    ]
    assert added[0]["idempotency_key"] == str(keys[winner])
    assert added[2]["event_id"] == str(denied.audit_receipt.event_id)
    assert set(_rows(tmp_path, "SELECT idempotency_key FROM idempotency_records")) == {
        (added[0]["idempotency_key"],),
        (added[1]["idempotency_key"],),
    }
    assert set(
        _rows(tmp_path, "SELECT kind, fact_id, mutation_id FROM projection_outbox")
    ) == {
        ("fact-ingested", str(new), added[0]["mutation_id"]),
        ("fact-invalidated", str(_OLD), added[1]["mutation_id"]),
    }
    after = _custody_snapshot(tmp_path)
    for table in ("assertions", "facts"):
        assert len(after[table]) == len(before[table]) + 1
    assert after["evidence_outbox"] == before["evidence_outbox"]


@pytest.mark.parametrize(
    "lapsing, reason",
    [
        (GrantOperation.RETRIEVE, "scoped_correction_denied"),
        (GrantOperation.INVALIDATE, "invalidate_grant_not_held"),
    ],
)
def test_a_grant_lapsing_before_the_write_refuses_it(
    catalogue: Catalogue, tmp_path: Path, lapsing: GrantOperation, reason: str
) -> None:
    """correct re-checks its scoped standing and its grant at a fresh clock
    under the writer lock; so does remember. The request is evaluated at
    _NOW and the writer lock is reached an hour later, after one grant
    expired."""
    h._seed_catalogue(tmp_path)
    h._seed_ingester(tmp_path, segments=())
    lapse = "2026-08-05T10:11:13.000000Z"
    for grant_id, operation in (
        (h._INVALIDATE_GRANT_ID, GrantOperation.INVALIDATE),
        (h._RETRIEVE_GRANT_ID, GrantOperation.RETRIEVE),
    ):
        h._insert_grant(
            tmp_path,
            grant_id=grant_id,
            segments=(),
            operations=frozenset({operation}),
            expires_at=lapse if operation is lapsing else h._FUTURE_TS,
        )
    own._assertion(tmp_path, h._SOURCE_ASSERTION_ID)
    h._insert_fact_row(tmp_path)
    times = iter([h._NOW])

    def clock() -> datetime:
        return next(times, h._NOW + timedelta(hours=1))

    facts = _fact_count(tmp_path)
    result = _remember(
        _authority_with_gate(tmp_path, clock), ("body",), ((_OLD,),), scope=_SOURCE
    )
    assert _denial(tmp_path, result)[-1] == reason
    assert _fact_count(tmp_path) == facts and _invalidations(tmp_path) == []


# --- (e) shape refusals and the reason screen ---------------------------------


@pytest.mark.parametrize(
    "supersedes, reason",
    [
        (((_OLD,), (_OLD,)), "duplicate_identity"),
        (((_OLD, _OLD), None), "duplicate_identity"),
        (
            (tuple(uuid4() for _ in range(60)), tuple(uuid4() for _ in range(41))),
            "batch_too_large",
        ),
        (((UUID(int=7),), None), "invalid_scope"),
        (((), None), "empty_batch"),
    ],
)
def test_shape_refusals_store_nothing(
    catalogue: Catalogue,
    tmp_path: Path,
    supersedes: tuple[tuple[UUID, ...] | None, ...],
    reason: str,
) -> None:
    _own_seed(tmp_path, "invalidate")
    facts = _fact_count(tmp_path)
    result = _remember(
        h._authority(tmp_path), ("one", "two"), supersedes, scope=_SOURCE
    )
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.INVALID_REQUEST
    assert _denial(tmp_path, result)[-1] == reason
    assert _fact_count(tmp_path) == facts and _invalidations(tmp_path) == []


def test_a_secret_in_the_reason_is_refused_and_stores_nothing(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _own_seed(tmp_path, "invalidate")
    facts = _fact_count(tmp_path)
    result = _remember(
        h._authority(tmp_path),
        ("body",),
        ((_OLD,),),
        scope=_SOURCE,
        reason="-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge",
    )
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.SECRET_REJECTED
    assert result.failure.detail is not None
    assert result.failure.detail.field_path == "facts[0].supersede_reason"
    assert _fact_count(tmp_path) == facts and _invalidations(tmp_path) == []


# --- idempotency ---------------------------------------------------------------


@pytest.mark.parametrize("withdraw_replacement", [False, True])
def test_a_replay_returns_the_original_receipt_and_writes_nothing(
    catalogue: Catalogue, tmp_path: Path, withdraw_replacement: bool
) -> None:
    _own_seed(tmp_path, "own")
    authority = h._authority(tmp_path)
    first = _remember(authority, ("body",), ((_OLD,),), scope=_SOURCE)
    assert isinstance(first, Committed)
    if withdraw_replacement:
        assert isinstance(
            own.supersede(authority, fact_ids=first.value.fact_ids, key=uuid4()),
            Committed,
        )
    invalidations = _invalidations(tmp_path)
    events = len(_events(tmp_path))
    again = _remember(authority, ("body",), ((_OLD,),), scope=_SOURCE)
    assert isinstance(again, Replayed)
    assert again.value == first.value and _pairs(first.value)
    assert _invalidations(tmp_path) == invalidations
    added = _events(tmp_path)[events:]
    assert [(e["action_code"], e["reason_code"]) for e in added] == [
        ("ingest", "idempotent_replay")
    ]
    conflict = _remember(authority, ("body",), ((own._REPLACEMENT_ID,),), scope=_SOURCE)
    assert isinstance(conflict, Rejected)
    assert conflict.failure.code is FailureCode.IDEMPOTENCY_CONFLICT
    changed_body = _remember(authority, ("changed body",), ((_OLD,),), scope=_SOURCE)
    assert isinstance(changed_body, Rejected)
    assert changed_body.failure.code is FailureCode.IDEMPOTENCY_CONFLICT


@pytest.mark.parametrize(
    "revoked_grant", [h._RETRIEVE_GRANT_ID, h._INVALIDATE_GRANT_ID]
)
def test_replay_refuses_disclosure_after_correction_standing_is_revoked(
    catalogue: Catalogue, tmp_path: Path, revoked_grant: UUID
) -> None:
    _own_seed(tmp_path, "foreign")
    h._insert_grant(
        tmp_path,
        grant_id=h._INVALIDATE_GRANT_ID,
        segments=(),
        operations=frozenset({GrantOperation.INVALIDATE}),
    )
    authority = h._authority(tmp_path)
    first = _remember(authority, ("body",), ((_OLD,),), scope=_SOURCE)
    assert isinstance(first, Committed)
    h._revoke_grant_row(tmp_path, revoked_grant)
    events = len(_events(tmp_path))
    invalidations = _invalidations(tmp_path)
    facts = _fact_count(tmp_path)

    retry = _remember(authority, ("body",), ((_OLD,),), scope=_SOURCE)
    assert isinstance(retry, Rejected)
    assert retry.failure.code is FailureCode.AUTHORISATION_DENIED
    after = _events(tmp_path)
    assert len(after) == events + 1
    (denial,) = (e for e in after if e["event_id"] == str(retry.audit_receipt.event_id))
    assert denial["affected_fact_ids"] == []
    assert denial["replay_of_mutation_id"] is None
    assert _fact_count(tmp_path) == facts
    assert _invalidations(tmp_path) == invalidations

    (replacement,) = first.value.fact_ids
    correction = own.supersede(authority, replacement=replacement)
    assert _denial(tmp_path, retry) == _denial(tmp_path, correction)


def test_replay_checks_correction_standing_at_the_fresh_clock(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _own_seed(tmp_path, "own")
    h._revoke_grant_row(tmp_path, h._RETRIEVE_GRANT_ID)
    h._insert_grant(
        tmp_path,
        grant_id=uuid4(),
        segments=(),
        operations=frozenset({GrantOperation.RETRIEVE}),
        expires_at="2026-08-05T10:11:13.000000Z",
    )
    first = _remember(h._authority(tmp_path), ("body",), ((_OLD,),), scope=_SOURCE)
    assert isinstance(first, Committed)
    times = iter([h._NOW])

    def clock() -> datetime:
        return next(times, h._NOW + timedelta(hours=1))

    replay = _remember(
        _authority_with_gate(tmp_path, clock), ("body",), ((_OLD,),), scope=_SOURCE
    )
    assert isinstance(replay, Rejected)
    assert replay.failure.code is FailureCode.AUTHORISATION_DENIED
    assert _denial(tmp_path, replay)[-1] == "scoped_correction_denied"


@pytest.mark.parametrize("owner", ["own", "foreign"])
@pytest.mark.parametrize("change_body", [False, True], ids=["matching", "conflicting"])
def test_multi_item_replay_keeps_its_admitted_invalidate_grant_when_it_expires(
    catalogue: Catalogue, tmp_path: Path, owner: str, change_body: bool
) -> None:
    _own_seed(tmp_path, owner)
    h._insert_grant(
        tmp_path,
        grant_id=h._INVALIDATE_GRANT_ID,
        segments=(),
        operations=frozenset({GrantOperation.INVALIDATE}),
        expires_at="2026-08-05T10:11:13.000000Z",
    )
    bodies = ("Replacement for the second note", "Replacement for the first note")
    targets = ((own._REPLACEMENT_ID,), (_OLD,))
    first = _remember(h._authority(tmp_path), bodies, targets, scope=_SOURCE)
    assert isinstance(first, Committed)
    before = _custody_snapshot(tmp_path)
    before_events = {event["event_id"] for event in _events(tmp_path)}

    def with_expiry() -> CairnAuthority:
        times = iter([h._NOW])
        return _authority_with_gate(
            tmp_path, lambda: next(times, h._NOW + timedelta(hours=1))
        )

    retry_bodies = ("A changed replacement body", bodies[1]) if change_body else bodies
    replay = _remember(with_expiry(), retry_bodies, targets, scope=_SOURCE)
    assert isinstance(replay, Rejected)
    added = [
        event for event in _events(tmp_path) if event["event_id"] not in before_events
    ]
    (replacement, _), _ = _pairs(first.value)
    correct = own.supersede(with_expiry(), fact_ids=targets[0], replacement=replacement)
    assert _denial(tmp_path, replay) == _denial(tmp_path, correct)
    assert _denial(tmp_path, replay)[4:] == (
        "realm",
        "invalidate",
        "invalidate_grant_not_held",
    )
    (denial,) = added
    assert denial["event_id"] == str(replay.audit_receipt.event_id)
    assert denial["outcome"] == "deny"
    assert denial["safe_request_fingerprint"] is None
    after_custody = _custody_snapshot(tmp_path)
    for table in (
        "assertions",
        "facts",
        "fact_invalidations",
        "idempotency_records",
        "evidence_outbox",
        "projection_outbox",
    ):
        assert after_custody[table] == before[table]


def test_fresh_remember_cannot_fall_back_when_admitted_invalidate_is_revoked(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _own_seed(tmp_path, "invalidate")
    before = _custody_snapshot(tmp_path)
    original = CatalogueTransactions.mutate_idempotent

    def revoke_before_lock(
        self: CatalogueTransactions, *args: Any, **kwargs: Any
    ) -> Any:
        h._revoke_grant_row(tmp_path, h._INVALIDATE_GRANT_ID)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(CatalogueTransactions, "mutate_idempotent", revoke_before_lock)
    outcome = _remember(
        h._authority(tmp_path),
        ("An eligible own replacement",),
        ((_OLD,),),
        scope=_SOURCE,
    )
    assert isinstance(outcome, Rejected)
    assert outcome.failure.code is FailureCode.AUTHORISATION_DENIED
    assert _denial(tmp_path, outcome)[4:] == (
        "realm",
        "invalidate",
        "invalidate_grant_not_held",
    )
    assert _events(tmp_path)[-1]["safe_request_fingerprint"] is None
    after = _custody_snapshot(tmp_path)
    for table in (
        "assertions",
        "facts",
        "fact_invalidations",
        "idempotency_records",
        "evidence_outbox",
        "projection_outbox",
    ):
        assert after[table] == before[table]


def test_a_remember_that_supersedes_nothing_keeps_its_digest_and_bytes(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    command = IngestAssertion(
        scope=_SOURCE,
        classification=Classification.INTERNAL,
        source_type=SourceType.AGENT_CLAIM,
        facts=(FactDraft("body", None, None),),
    )
    assert _ingest_digest(command) == _ingest_digest(command, (None,))
    assert _ingest_digest(command) != _ingest_digest(
        command, (Supersede((_OLD,), _REASON),)
    )
    _own_seed(tmp_path, "own")
    result = _remember(h._authority(tmp_path), ("body",), (None,), scope=_SOURCE)
    assert isinstance(result, Committed)
    (stored,) = _rows(tmp_path, "SELECT result_bytes FROM idempotency_records")
    assert b"supersessions" not in cast(bytes, stored[0])
