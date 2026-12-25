"""Proposal authority, real PostgreSQL persistence and normal promotion fencing."""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
import test_mutations as h
from support import catalogue_rows
from support.catalogue_fixture import Catalogue
from support.catalogue_scan import failing_at
from support.store import catalogue_store
from test_memory import _answer, _damage_body, _refusal
from test_sessions import NewerScreen

from cairn.authority.credentials import GrantOperation
from cairn.authority.gate import Actor
from cairn.authority.mutations import CairnAuthority
from cairn.authority.proposal_codec import digest
from cairn.catalogue.audit import Classification
from cairn.catalogue.store import StoreError
from cairn.catalogue.transactions import (
    Committed,
    FailureCode,
    FailureDetail,
    Rejected,
    Replayed,
)
from cairn.runtime.logging import LogEvent
from cairn.screening import SecretScreen


def api() -> Any:
    assert importlib.util.find_spec("cairn.authority.proposals") is not None, (
        "proposal authority is not implemented"
    )
    return importlib.import_module("cairn.authority.proposals")


def service(
    path: Path,
    before_lock: Callable[[], None] = lambda: None,
    clock: Callable[[], datetime] = lambda: h._NOW,
) -> Any:
    tx = h._GrantRaceTransactions(
        catalogue_store(path),
        writer_gate=threading.Lock(),
        clock=clock,
        uuid_factory=uuid4,
        interfere=lambda path: before_lock(),
        data_path=path,
    )
    authority = CairnAuthority(
        catalogue_store(path),
        tx,
        clock=clock,
        uuid_factory=uuid4,
        exact_evidence_enabled=True,
        screen=SecretScreen(),
    )
    return api().CairnProposals(
        catalogue_store(path), tx, clock, SecretScreen(), authority
    )


def seed(path: Path) -> None:
    h._seed_promotable(path)
    h._insert_grant(path, grant_id=h._INGEST_GRANT_ID)


def proposal(**changes: Any) -> Any:
    return api().ProposeMemory(
        **dict(
            scope=h._SOURCE_SCOPE,
            proposal_id=uuid4(),
            source_fact_id=h._SOURCE_FACT_ID,
            target_scope=h._PARENT_SCOPE,
            reason="A reusable finding",
            **changes,
        )
    )


def invoke(
    s: Any,
    method: str,
    command: Any,
    *,
    key: UUID | None = None,
    actor: Actor | None = None,
) -> Any:
    kwargs: dict[str, Any] = {"correlation_id": h._CORRELATION_ID}
    if method not in {"read", "list"}:
        kwargs["idempotency_key"] = key or uuid4()
    return getattr(s, method)(actor or h._agent_actor(), command, **kwargs)


def accept(p: Any, **changes: Any) -> Any:
    return replace(
        api().AcceptProposal(
            p.scope, p.proposal_id, h._NAMED_EVIDENCE_ID, Classification.INTERNAL
        ),
        **changes,
    )


@pytest.mark.parametrize("method", ["propose", "accept", "reject"])
@pytest.mark.parametrize(
    "key",
    [
        *(UUID(f"22222222-2222-5222-{n}222-222222222222") for n in "01234567cdef"),
        UUID(int=0),
        UUID(int=(1 << 128) - 1),
        "bad-key",
        None,
        1,
    ],
)
def test_i27_direct_key_refusal_is_safe_and_audited(
    catalogue: Catalogue, tmp_path: Path, method: str, key: Any
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    if method != "propose":
        assert isinstance(invoke(s, "propose", p), Committed)
    command = (
        p
        if method == "propose"
        else accept(p)
        if method == "accept"
        else api().RejectProposal(p.scope, p.proposal_id, "No")
    )
    tables = [
        name
        for name in catalogue_rows.tables(tmp_path)
        if not name.startswith("audit_")
    ]
    before = {name: h._rows(tmp_path, f'SELECT * FROM "{name}"') for name in tables}
    audit_count = len(h._audit_rows(tmp_path))
    result = getattr(s, method)(
        h._agent_actor(), command, idempotency_key=key, correlation_id=h._CORRELATION_ID
    )
    assert isinstance(result, Rejected)
    assert result.failure.code.value == "invalid_request"
    assert {
        name: h._rows(tmp_path, f'SELECT * FROM "{name}"') for name in tables
    } == before
    assert len(h._audit_rows(tmp_path)) == audit_count + 1
    events = h._rows(
        tmp_path, "SELECT canonical_event FROM audit_events WHERE outcome='deny'"
    )
    encoded = events[-1][0]
    assert isinstance(encoded, bytes)
    event = json.loads(encoded)
    assert event["chain_kind"] == "instance"
    assert event["idempotency_key"] is None
    assert event["mutation_id"] is None
    assert event["command_digest"] is None
    assert event["safe_request_fingerprint"] is None
    assert event["action_code"] == (
        "memory-propose" if method == "propose" else f"memory-proposal-{method}"
    )
    assert "bad-key" not in json.dumps(event)


@pytest.mark.parametrize("method", ["propose", "accept", "reject"])
@pytest.mark.parametrize("version", "025f")
@pytest.mark.parametrize("variant", "89ab")
def test_i27_direct_rfc_keys_commit_and_replay_without_version_pin(
    catalogue: Catalogue, tmp_path: Path, method: str, version: str, variant: str
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    if method != "propose":
        assert isinstance(invoke(s, "propose", p), Committed)
    command = (
        p
        if method == "propose"
        else accept(p)
        if method == "accept"
        else api().RejectProposal(p.scope, p.proposal_id, "No")
    )
    key = UUID(f"22222222-2222-{version}222-{variant}222-222222222222")
    committed = invoke(s, method, command, key=key)
    replay = invoke(s, method, command, key=key)
    assert isinstance(committed, Committed) and isinstance(replay, Replayed)
    assert committed.mutation_receipt == replay.mutation_receipt
    assert h._rows(tmp_path, "SELECT count(*) FROM facts") == [
        (2 if method == "accept" else 1,)
    ]


def _revoking(grant: UUID) -> Callable[[Path], None]:
    """A competing revocation of ``grant``, made through the store; raced
    with ``h._racing``, which records each firing."""
    return lambda path: h._revoke_grant_row(path, grant, write=h._store_write)


def read(s: Any, p: Any, actor: Actor | None = None) -> Any:
    return invoke(s, "read", api().ReadProposal(p.scope, p.proposal_id), actor=actor)


def reviewer(
    path: Path,
    *,
    clearance: Classification = Classification.RESTRICTED,
    segments: Any = h._PARENT_SCOPE.segments,
) -> Actor:
    actor = Actor(uuid4(), uuid4())
    h._insert_principal(
        path, actor.principal_id, label="reviewer-" + actor.principal_id.hex
    )
    h._insert_credential(path, actor.credential_id, actor.principal_id)
    h._insert_grant(
        path,
        grant_id=uuid4(),
        principal_id=actor.principal_id,
        segments=segments,
        read_clearance=clearance,
        operations=frozenset({GrantOperation.RETRIEVE, GrantOperation.PROMOTE}),
    )
    return actor


def test_worker_proposes_without_publication_or_target_rights(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path)
    h._revoke_grant_row(tmp_path, h._PROMOTE_GRANT_ID)
    p, s = proposal(), service(tmp_path)
    source_before = h._rows(tmp_path, "SELECT * FROM facts")
    result = invoke(s, "propose", p)
    assert isinstance(result, Committed)
    assert result.value.proposal_id == p.proposal_id
    assert h._rows(tmp_path, "SELECT * FROM facts") == source_before
    view = read(s, p)
    assert view.classification is Classification.INTERNAL
    assert view.proposed_by == h._AGENT_ID and view.state == "pending"
    assert isinstance(invoke(s, "accept", accept(p)), Rejected)
    assert isinstance(
        invoke(s, "reject", api().RejectProposal(p.scope, p.proposal_id, "No")),
        Rejected,
    )
    assert h._rows(tmp_path, "SELECT count(*) FROM memory_proposal_decisions") == [(0,)]


def test_acceptance_replay_has_real_receipt_and_preserves_source(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    seed(tmp_path)
    p, s, key = proposal(), service(tmp_path), uuid4()
    assert isinstance(invoke(s, "propose", p), Committed)
    before = h._rows(tmp_path, "SELECT * FROM memory_proposals")
    first = invoke(s, "accept", accept(p), key=key)
    assert isinstance(first, Committed)
    again = invoke(service(tmp_path), "accept", accept(p), key=key)
    assert isinstance(again, Replayed)
    assert (
        again.value == first.value and again.mutation_receipt == first.mutation_receipt
    )
    assert h._rows(tmp_path, "SELECT * FROM memory_proposals") == before
    view = read(s, p)
    assert view.state == "accepted"
    assert view.decision.mutation_id == first.mutation_receipt.mutation_id
    assert view.decision.promoted_fact_id == first.value.promotions[0][1]
    assert view.decision.evidence_id == first.value.evidence_id
    assert h._dangling_references(catalogue, tmp_path) == []
    assert h._rows(tmp_path, "SELECT count(*) FROM projection_outbox") == [(1,)]


@pytest.mark.parametrize("other", ["accept", "reject"])
def test_distinct_reviewers_race_one_atomic_decision(
    catalogue: Catalogue, tmp_path: Path, other: str
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    assert isinstance(invoke(s, "propose", p), Committed)
    second = reviewer(tmp_path)
    barrier = threading.Barrier(2)

    def synchronise() -> None:
        barrier.wait(timeout=10)

    command = (
        accept(p)
        if other == "accept"
        else api().RejectProposal(p.scope, p.proposal_id, "Not reusable")
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                invoke,
                service(tmp_path, synchronise),
                "accept",
                accept(p),
            ),
            pool.submit(
                invoke,
                service(tmp_path, synchronise),
                other,
                command,
                actor=second,
            ),
        ]
        results = [f.result(timeout=20) for f in futures]
    assert sum(isinstance(r, Committed) for r in results) == 1
    assert sum(isinstance(r, Rejected) for r in results) == 1
    assert h._rows(tmp_path, "SELECT count(*) FROM memory_proposal_decisions") == [(1,)]
    accepted = read(s, p).state == "accepted"
    assert h._rows(tmp_path, "SELECT count(*) FROM facts") == [(1 + int(accepted),)]
    assert h._rows(tmp_path, "SELECT count(*) FROM projection_outbox") == [
        (int(accepted),)
    ]


@pytest.mark.parametrize("grant", [h._RETRIEVE_GRANT_ID, h._INGEST_GRANT_ID])
@pytest.mark.parametrize("replay", [False, True])
def test_proposal_current_grants_inside_writer_before_replay(
    catalogue: Catalogue, tmp_path: Path, grant: UUID, replay: bool
) -> None:
    seed(tmp_path)
    p, key = proposal(), uuid4()
    if replay:
        assert isinstance(invoke(service(tmp_path), "propose", p, key=key), Committed)
    fires: list[int] = []
    race = h._racing(catalogue, _revoking(grant), fires)
    result = invoke(
        service(tmp_path, lambda: race(tmp_path)),
        "propose",
        p,
        key=key,
    )
    assert fires == h._writes(catalogue)
    assert isinstance(result, Rejected)
    assert h._rows(tmp_path, "SELECT count(*) FROM memory_proposals") == [
        (int(replay),)
    ]


@pytest.mark.parametrize("method", ["accept", "reject"])
@pytest.mark.parametrize("replay", [False, True])
def test_decision_current_target_grant_inside_writer(
    catalogue: Catalogue, tmp_path: Path, method: str, replay: bool
) -> None:
    seed(tmp_path)
    p, key = proposal(), uuid4()
    assert isinstance(invoke(service(tmp_path), "propose", p), Committed)
    command = (
        accept(p)
        if method == "accept"
        else api().RejectProposal(p.scope, p.proposal_id, "Not reusable")
    )
    if replay:
        assert isinstance(
            invoke(service(tmp_path), method, command, key=key), Committed
        )
    fires: list[int] = []
    race = h._racing(catalogue, _revoking(h._PROMOTE_GRANT_ID), fires)
    result = invoke(service(tmp_path, lambda: race(tmp_path)), method, command, key=key)
    assert fires == h._writes(catalogue)
    assert isinstance(result, Rejected)
    assert h._rows(tmp_path, "SELECT count(*) FROM memory_proposal_decisions") == [
        (int(replay),)
    ]


def test_invalidation_refuses_fresh_but_preserves_bound_acceptance_replay(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    seed(tmp_path)
    p, q, s, key = proposal(), proposal(), service(tmp_path), uuid4()
    assert isinstance(invoke(s, "propose", p), Committed)
    assert isinstance(invoke(s, "propose", q), Committed)
    first = invoke(s, "accept", accept(p), key=key)
    assert isinstance(first, Committed)
    h._invalidate_fact_row(tmp_path)
    replay = invoke(s, "accept", accept(p), key=key)
    assert isinstance(replay, Replayed) and replay.value == first.value
    assert isinstance(invoke(s, "accept", accept(q)), Rejected)
    assert isinstance(invoke(s, "accept", accept(p)), Rejected)
    assert isinstance(
        invoke(s, "accept", accept(p), key=key, actor=reviewer(tmp_path)), Rejected
    )


def test_same_key_cross_proposals_and_legacy_domains(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path)
    p, q, s, key = proposal(), proposal(), service(tmp_path), uuid4()
    for command in (p, q):
        assert isinstance(invoke(s, "propose", command), Committed)
    plain = h._promote_command(
        target_scope=p.target_scope,
        target_classification=Classification.INTERNAL,
        reason=p.reason,
    )
    legacy = h._promote(h._authority(tmp_path), plain, idempotency_key=key)
    assert isinstance(legacy, Committed)
    first = invoke(s, "accept", accept(p), key=key)
    assert isinstance(first, Committed) and first.value != legacy.value
    assert isinstance(invoke(s, "accept", accept(q), key=key), Rejected)
    assert read(s, q).state == "pending"
    assert h._rows(tmp_path, "SELECT count(*) FROM facts") == [(3,)]


@pytest.mark.parametrize(
    "target", [h._SIBLING_SCOPE, h._CHILD_SCOPE, h._CROSS_REALM_SCOPE]
)
def test_proposal_target_must_be_legal_ancestor(
    catalogue: Catalogue, tmp_path: Path, target: Any
) -> None:
    seed(tmp_path)
    refused = invoke(
        service(tmp_path), "propose", replace(proposal(), target_scope=target)
    )
    assert isinstance(refused, Rejected)
    # Named to the caller (v2.0.2): a bare invalid_request for a child
    # target gave an agent nothing to correct.
    assert refused.failure.code is FailureCode.INVALID_REQUEST
    assert refused.failure.detail == FailureDetail(
        policy="", rule="invalid_target", field_path="target_scope"
    )
    assert h._rows(tmp_path, "SELECT count(*) FROM memory_proposals") == [(0,)]


def test_proposal_target_may_be_the_source_scope_itself(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    # Ruled 16 December 2026: a target equal to the source scope
    # is accepted. Browse validates a fact in place this way.
    seed(tmp_path)
    p, s = replace(proposal(), target_scope=h._SOURCE_SCOPE), service(tmp_path)
    assert isinstance(invoke(s, "propose", p), Committed)
    stored = read(s, p)
    assert stored.state == "pending" and stored.target_scope == h._SOURCE_SCOPE


@pytest.mark.parametrize(
    "reason",
    [
        "",
        "é" * 2049,
        "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge",
    ],
    ids=["empty", "bytes", "secret"],
)
@pytest.mark.parametrize("method", ["propose", "reject"])
def test_screening_and_byte_limits_before_custody(
    catalogue: Catalogue, tmp_path: Path, reason: str, method: str
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    if method == "propose":
        command = replace(p, reason=reason)
    else:
        assert isinstance(invoke(s, "propose", p), Committed)
        command = api().RejectProposal(p.scope, p.proposal_id, reason)
    assert isinstance(invoke(s, method, command), Rejected)
    assert h._rows(tmp_path, "SELECT count(*) FROM memory_proposal_decisions") == [(0,)]


def test_rejection_is_attributed_replayable_and_does_not_invalidate(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    seed(tmp_path)
    p, s, key = proposal(), service(tmp_path), uuid4()
    assert isinstance(invoke(s, "propose", p), Committed)
    command = api().RejectProposal(
        p.scope, p.proposal_id, "Evidence does not support reuse"
    )
    first = invoke(s, "reject", command, key=key)
    assert isinstance(first, Committed)
    assert isinstance(invoke(s, "reject", command, key=key), Replayed)
    assert isinstance(invoke(s, "accept", accept(p)), Rejected)
    assert isinstance(
        invoke(s, "reject", replace(command, reason="Changed"), key=key), Rejected
    )
    view = read(s, p)
    assert (
        view.decision.decided_by == h._AGENT_ID
        and view.decision.reason == command.reason
    )
    assert view.decision.promoted_fact_id is None
    assert h._rows(tmp_path, "SELECT count(*) FROM fact_invalidations") == [(0,)]


def test_explicit_listing_filters_classification_before_cursor_and_has_no_descendants(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    assert isinstance(invoke(s, "propose", p), Committed)
    reader = reviewer(tmp_path, clearance=Classification.INTERNAL)
    listing = api().ListProposals(p.scope, limit=1)
    before = invoke(s, "list", listing, actor=reader)
    h._insert_fact_row(
        tmp_path, h._SECOND_FACT_ID, classification=Classification.RESTRICTED
    )
    hidden = replace(proposal(), source_fact_id=h._SECOND_FACT_ID)
    assert isinstance(invoke(s, "propose", hidden), Committed)
    after = invoke(s, "list", listing, actor=reader)
    assert after == before and after.next_cursor is None
    assert isinstance(read(s, hidden, reader), Rejected)
    missing = read(s, replace(hidden, proposal_id=uuid4()), reader)
    assert missing.failure == read(s, hidden, reader).failure
    parent = invoke(s, "list", api().ListProposals(h._PARENT_SCOPE), actor=reader)
    assert parent.items == ()
    assert isinstance(
        invoke(s, "list", replace(listing, after=hidden.proposal_id), actor=reader),
        Rejected,
    )
    visible = proposal()
    assert isinstance(invoke(s, "propose", visible), Committed)
    first = invoke(s, "list", listing, actor=reader)
    assert first.next_cursor == first.items[-1].proposal_id
    second = invoke(s, "list", replace(listing, after=first.next_cursor), actor=reader)
    assert {first.items[0].proposal_id, second.items[0].proposal_id} == {
        p.proposal_id,
        visible.proposal_id,
    }


@pytest.mark.parametrize("change", ["evidence", "classification", "scope"])
def test_acceptance_boundaries_and_changed_command_replay(
    catalogue: Catalogue, tmp_path: Path, change: str
) -> None:
    seed(tmp_path)
    p, s, key = proposal(), service(tmp_path), uuid4()
    assert isinstance(invoke(s, "propose", p), Committed)
    assert isinstance(invoke(s, "accept", accept(p), key=key), Committed)
    variants: dict[str, dict[str, Any]] = {
        "evidence": {"evidence_id": h._UNKNOWN_EVIDENCE_ID},
        "classification": {"target_classification": Classification.PUBLIC},
        "scope": {"scope": h._PARENT_SCOPE},
    }
    assert isinstance(
        invoke(s, "accept", accept(p, **variants[change]), key=key), Rejected
    )
    assert h._rows(tmp_path, "SELECT count(*) FROM facts") == [(2,)]


def test_hidden_evidence_and_unknown_evidence_have_identical_denials_and_audit(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    assert isinstance(invoke(s, "propose", p), Committed)
    hidden = uuid4()
    h._insert_evidence_row(tmp_path, hidden, scope=h._SIBLING_SCOPE)
    denied = invoke(s, "accept", accept(p, evidence_id=hidden))
    missing = invoke(s, "accept", accept(p, evidence_id=uuid4()))
    assert isinstance(denied, Rejected) and isinstance(missing, Rejected)
    assert denied.failure == missing.failure
    audits = [row for row in h._audit_rows(tmp_path) if row[-2] == "deny"]
    assert audits[-1] == audits[-2]
    assert audits[-1][0] == "instance"


def test_source_only_reader_gets_no_hidden_publication_reference(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    assert isinstance(invoke(s, "propose", p), Committed)
    assert isinstance(
        invoke(s, "accept", accept(p, target_classification=Classification.RESTRICTED)),
        Committed,
    )
    source_reader = reviewer(
        tmp_path, clearance=Classification.INTERNAL, segments=h._SOURCE_SCOPE.segments
    )
    view = read(s, p, source_reader)
    assert view.state == "accepted" and view.decision.promoted_fact_id is None
    assert view.decision.evidence_id == h._NAMED_EVIDENCE_ID
    public_reader = reviewer(tmp_path, segments=())
    # Retrieve is a prefix grant. To model a parent-only reader while the
    # origin is private, use source restricted / target restricted separately.
    assert isinstance(
        invoke(
            s,
            "read",
            api().ReadProposal(h._PARENT_SCOPE, p.proposal_id),
            actor=public_reader,
        ),
        Rejected,
    )


# The acceptance's decision insert, the product's (CairnProposals.accept's
# record): its ninth bound parameter is target_classification.
_DECISION = (
    "INSERT INTO memory_proposal_decisions VALUES (?, 'accepted', ?, "
    "'memory-proposal-accept', ?, ?, ?, ?, NULL, ?, ?, ?)"
)


def test_failed_decision_insert_rolls_back_normal_publication(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The decision insert fails inside the promotion's callback: its
    savepoint and the whole publication roll back, and the refusal is a
    committed denial, ``Rejected(IDEMPOTENCY_CONFLICT)``. The test injects
    the fault at the send seam using ``failing_at``: the
    registered insert with ``target_classification`` invalid, refused by
    its CHECK, and the product sees ``StoreConstraintViolation``. This takes
    the same branch; the trace of the store's sends is PostgreSQL's."""
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    assert isinstance(invoke(s, "propose", p), Committed)
    with failing_at(
        tmp_path,
        _DECISION,
        9,
        b"invalid",
        "ck_memory_proposal_decisions_target_classification",
    ) as fault:
        result = invoke(s, "accept", accept(p))
    before = [(text.split(" (")[0], status) for text, status in fault.before()]
    assert ("INSERT INTO facts", ("COMMAND_OK",)) in before
    assert ("INSERT INTO projection_outbox", ("COMMAND_OK",)) in before
    after = [text for text, _ in fault.after()]
    assert after[0] == "ROLLBACK TO SAVEPOINT cairn_attempt"
    rollback = after.index("ROLLBACK")
    assert "COMMIT" not in after[:rollback]
    # The idempotency record follows the callback: it was never sent.
    assert not [
        text
        for text, _ in fault.trace
        if text.startswith("INSERT INTO idempotency_records")
    ]
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.IDEMPOTENCY_CONFLICT
    # The denial the refusal returns was committed, as its receipt says.
    assert h._persisted(tmp_path, result.audit_receipt) == h._receipted(
        result.audit_receipt, "memory-proposal-accept", "deny", "proposal_conflict"
    )
    assert h._rows(tmp_path, "SELECT count(*) FROM facts") == [(1,)]
    assert h._rows(tmp_path, "SELECT count(*) FROM projection_outbox") == [(0,)]
    assert h._rows(tmp_path, "SELECT count(*) FROM idempotency_records") == [(1,)]
    assert read(s, p).state == "pending"


@pytest.mark.parametrize("identity", ["bad", None])
def test_malformed_proposal_identity_is_audited_before_storage(
    catalogue: Catalogue, tmp_path: Path, identity: Any
) -> None:
    seed(tmp_path)
    result = invoke(
        service(tmp_path), "propose", replace(proposal(), proposal_id=identity)
    )
    assert isinstance(result, Rejected)
    assert result.failure.code.value == "invalid_request"


@pytest.mark.parametrize("method", ["propose", "accept", "reject"])
def test_expiry_inside_writer_denies_replay(
    catalogue: Catalogue, tmp_path: Path, method: str
) -> None:
    seed(tmp_path)
    p, s, key = proposal(), service(tmp_path), uuid4()
    if method == "propose":
        command = p
    else:
        assert isinstance(invoke(s, "propose", p), Committed)
        command = (
            accept(p)
            if method == "accept"
            else api().RejectProposal(p.scope, p.proposal_id, "No")
        )
    first = invoke(s, method, command, key=key)
    assert isinstance(first, Committed)
    now = h._NOW

    def expire() -> None:
        nonlocal now
        now = datetime(2100, 1, 1, tzinfo=h._NOW.tzinfo)

    result = invoke(service(tmp_path, expire, lambda: now), method, command, key=key)
    assert isinstance(result, Rejected)


@pytest.mark.parametrize("field", ["evidence", "classification"])
def test_accepted_replay_refuses_otherwise_valid_changed_command(
    catalogue: Catalogue, tmp_path: Path, field: str
) -> None:
    seed(tmp_path)
    p, s, key = proposal(), service(tmp_path), uuid4()
    assert isinstance(invoke(s, "propose", p), Committed)
    assert isinstance(invoke(s, "accept", accept(p), key=key), Committed)
    evidence_id = uuid4()
    h._insert_evidence_row(tmp_path, evidence_id)
    command = (
        accept(p, evidence_id=evidence_id)
        if field == "evidence"
        else accept(p, target_classification=Classification.RESTRICTED)
    )
    assert isinstance(invoke(s, "accept", command, key=key), Rejected)
    assert h._rows(tmp_path, "SELECT count(*) FROM facts") == [(2,)]


def test_sibling_proposals_do_not_change_explicit_source_page(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    assert isinstance(invoke(s, "propose", p), Committed)
    actor = reviewer(tmp_path)
    command = api().ListProposals(p.scope, limit=1)
    before = invoke(s, "list", command, actor=actor)
    h._insert_grant(
        tmp_path,
        grant_id=uuid4(),
        segments=(),
        operations=frozenset({GrantOperation.RETRIEVE, GrantOperation.INGEST}),
    )
    assertion, fact = uuid4(), uuid4()
    h._insert_assertion_row(tmp_path, assertion_id=assertion, scope=h._SIBLING_SCOPE)
    h._insert_fact_row(tmp_path, fact, scope=h._SIBLING_SCOPE, assertion_id=assertion)
    sibling = replace(
        proposal(),
        scope=h._SIBLING_SCOPE,
        source_fact_id=fact,
        target_scope=h._ROOT_SCOPE,
    )
    assert isinstance(invoke(s, "propose", sibling), Committed)
    assert invoke(s, "list", command, actor=actor) == before
    hidden = invoke(
        s, "read", api().ReadProposal(p.scope, sibling.proposal_id), actor=actor
    )
    absent = invoke(s, "read", api().ReadProposal(p.scope, uuid4()), actor=actor)
    assert isinstance(hidden, Rejected) and isinstance(absent, Rejected)
    assert hidden.failure == absent.failure


@pytest.mark.parametrize("method", ["propose", "reject"])
def test_source_classification_requires_writable_grant(
    catalogue: Catalogue, tmp_path: Path, method: str
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    if method == "propose":
        h._revoke_grant_row(tmp_path, h._INGEST_GRANT_ID)
        operation = GrantOperation.INGEST
        command = p
    else:
        assert isinstance(invoke(s, "propose", p), Committed)
        h._revoke_grant_row(tmp_path, h._PROMOTE_GRANT_ID)
        operation = GrantOperation.PROMOTE
        command = api().RejectProposal(p.scope, p.proposal_id, "No")
    h._insert_grant(
        tmp_path,
        grant_id=uuid4(),
        operations=frozenset({operation}),
        write_classifications=frozenset({Classification.PUBLIC}),
    )
    assert isinstance(invoke(s, method, command), Rejected)


def test_invalidation_inside_publication_writer_keeps_proposal_pending(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    seed(tmp_path)
    p = proposal()
    assert isinstance(invoke(service(tmp_path), "propose", p), Committed)
    fires: list[int] = []
    race = h._racing(catalogue, h._invalidate_source, fires)
    result = invoke(service(tmp_path, lambda: race(tmp_path)), "accept", accept(p))
    assert fires == h._writes(catalogue)
    assert isinstance(result, Rejected)
    assert h._rows(tmp_path, "SELECT count(*) FROM facts") == [(1,)]
    assert read(service(tmp_path), p).state == "pending"


@pytest.mark.parametrize("limit", [0, -1, 101, True])
def test_list_budget_is_bounded(
    catalogue: Catalogue, tmp_path: Path, limit: int
) -> None:
    seed(tmp_path)
    result = invoke(
        service(tmp_path), "list", api().ListProposals(h._SOURCE_SCOPE, limit=limit)
    )
    assert isinstance(result, Rejected)


def test_proposal_creation_replay_binds_reason_identity_and_receipt(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    seed(tmp_path)
    p, s, key = proposal(), service(tmp_path), uuid4()
    first = invoke(s, "propose", p, key=key)
    assert isinstance(first, Committed)
    replay = invoke(service(tmp_path), "propose", p, key=key)
    assert (
        isinstance(replay, Replayed)
        and replay.mutation_receipt == first.mutation_receipt
    )
    assert isinstance(
        invoke(s, "propose", replace(p, reason="Changed"), key=key), Rejected
    )
    assert isinstance(
        invoke(s, "propose", replace(p, proposal_id=uuid4()), key=key), Rejected
    )
    assert isinstance(invoke(s, "propose", p), Rejected)
    assert h._rows(tmp_path, "SELECT count(*) FROM memory_proposals") == [(1,)]


@pytest.mark.parametrize("table", ["memory_proposals", "memory_proposal_decisions"])
@pytest.mark.parametrize("method", ["read", "list", "accept", "reject"])
def test_malformed_stored_timestamp_is_an_opaque_audited_refusal(
    catalogue: Catalogue, tmp_path: Path, table: str, method: str
) -> None:
    seed(tmp_path)
    p, s, key = proposal(), service(tmp_path), uuid4()
    assert isinstance(invoke(s, "propose", p), Committed)
    if table == "memory_proposal_decisions":
        decision_method = "reject" if method == "reject" else "accept"
        decision = (
            api().RejectProposal(p.scope, p.proposal_id, "No")
            if decision_method == "reject"
            else accept(p)
        )
        assert isinstance(invoke(s, decision_method, decision, key=key), Committed)
    malformed = "2026-13-45T99:99:99.000000Z"
    # The shape every CHECK asks of recorded_at holds; only the table's
    # no-update trigger refuses the write.
    with h._tampered(catalogue, tmp_path, "data") as connection:
        connection.execute(
            f"UPDATE {table} SET recorded_at=? WHERE proposal_id=?",
            (malformed, str(p.proposal_id)),
        )
    assert h._dangling_references(catalogue, tmp_path) == []
    commands = {
        "read": api().ReadProposal(p.scope, p.proposal_id),
        "list": api().ListProposals(p.scope),
        "accept": accept(p),
        "reject": api().RejectProposal(p.scope, p.proposal_id, "No"),
    }
    before_audit = len(h._audit_rows(tmp_path))
    before_records = h._rows(tmp_path, "SELECT count(*) FROM idempotency_records")
    result = invoke(s, method, commands[method], key=key)
    assert isinstance(result, Rejected)
    assert result.failure.code.value == "authorisation_denied"
    assert len(h._audit_rows(tmp_path)) == before_audit + 1
    assert (
        h._rows(tmp_path, "SELECT count(*) FROM idempotency_records") == before_records
    )
    denials = [row for row in h._audit_rows(tmp_path) if row[-2] == "deny"]
    assert denials == [
        (
            "instance",
            "data",
            f"memory-proposal-{method}",
            "deny",
            "proposal_authorisation_denied",
        )
    ]
    assert malformed not in repr(result)


@pytest.mark.parametrize("method", ["read", "list"])
def test_source_only_grant_reads_inherited_ancestor_publication_and_evidence(
    catalogue: Catalogue, tmp_path: Path, method: str
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    evidence = uuid4()
    h._insert_evidence_row(tmp_path, evidence, scope=h._PARENT_SCOPE)
    assert isinstance(invoke(s, "propose", p), Committed)
    published = invoke(s, "accept", accept(p, evidence_id=evidence))
    assert isinstance(published, Committed)
    actor = reviewer(tmp_path, segments=p.scope.segments)
    command = (
        api().ReadProposal(p.scope, p.proposal_id)
        if method == "read"
        else api().ListProposals(p.scope)
    )
    result = invoke(s, method, command, actor=actor)
    view = result if method == "read" else result.items[0]
    assert view.decision.promoted_fact_id == published.value.promotions[0][1]
    assert view.decision.evidence_id == evidence


@pytest.mark.parametrize("method", ["read", "list"])
def test_inherited_references_still_require_source_clearance(
    catalogue: Catalogue, tmp_path: Path, method: str
) -> None:
    seed(tmp_path)
    p, s, evidence = proposal(), service(tmp_path), uuid4()
    h._insert_evidence_row(
        tmp_path,
        evidence,
        scope=h._PARENT_SCOPE,
        classification=Classification.RESTRICTED,
    )
    assert isinstance(invoke(s, "propose", p), Committed)
    assert isinstance(
        invoke(
            s,
            "accept",
            accept(
                p, evidence_id=evidence, target_classification=Classification.RESTRICTED
            ),
        ),
        Committed,
    )
    actor = reviewer(
        tmp_path, clearance=Classification.INTERNAL, segments=p.scope.segments
    )
    command = (
        api().ReadProposal(p.scope, p.proposal_id)
        if method == "read"
        else api().ListProposals(p.scope)
    )
    result = invoke(s, method, command, actor=actor)
    view = result if method == "read" else result.items[0]
    assert view.decision.evidence_id is None
    assert view.decision.promoted_fact_id is None


@pytest.mark.parametrize(
    "corruption",
    [
        "proposal_uuid",
        "target_shape",
        "target_json",
        "source_enum",
        "decision_uuid",
        "decision_enum",
    ],
)
def test_stored_decode_families_have_one_opaque_list_refusal(
    catalogue: Catalogue, tmp_path: Path, corruption: str
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    assert isinstance(invoke(s, "propose", p), Committed)
    if corruption.startswith("decision"):
        assert isinstance(invoke(s, "accept", accept(p)), Committed)
    if corruption in _DECODE_WRITES:
        # Past the no-update triggers and the foreign keys; every CHECK in
        # force, and the foreign keys judged afterwards where they hold.
        with h._tampered(catalogue, tmp_path, "data") as connection:
            connection.execute(*_DECODE_WRITES[corruption])
        if corruption != "decision_uuid":
            assert h._dangling_references(catalogue, tmp_path) == []
    elif corruption == "source_enum":
        # ck_facts_trust, named on both backends, refuses the trust.
        for (fact_id,) in h._rows(tmp_path, "SELECT fact_id FROM facts"):
            h._rewritten(
                catalogue,
                tmp_path,
                "facts",
                "fact_id",
                fact_id,
                {"trust": "unknown"},
                defeated=("ck_facts_trust",),
            )
    else:
        table, key_column, change, defeated = _DECODE_DAMAGE[corruption]
        h._rewritten(
            catalogue,
            tmp_path,
            table,
            key_column,
            p.proposal_id,
            change,
            defeated=defeated,
        )
    before = len(h._audit_rows(tmp_path))
    result = invoke(s, "list", api().ListProposals(p.scope))
    assert isinstance(result, Rejected)
    assert result.failure.code.value == "authorisation_denied"
    assert len(h._audit_rows(tmp_path)) == before + 1
    assert [r for r in h._audit_rows(tmp_path) if r[-2] == "deny"] == [
        (
            "instance",
            "data",
            "memory-proposal-list",
            "deny",
            "proposal_authorisation_denied",
        )
    ]


# The corruptions every CHECK of both schemas admits: proposal_uuid and
# target_shape satisfy the real schema checks, and decision_uuid's value
# is refused only by the foreign key to evidence_records.
_DECODE_WRITES: dict[str, tuple[str, tuple[object, ...]]] = {
    "proposal_uuid": ("UPDATE memory_proposals SET proposal_id=?", ("x" * 36,)),
    "target_shape": (
        "UPDATE memory_proposals SET target_segments=?",
        ('[{"kind":7,"id":null}]',),
    ),
    "decision_uuid": (
        "UPDATE memory_proposal_decisions SET evidence_id=?",
        ("x" * 36,),
    ),
}
# Corruptions that require bypassing named CHECKs:
# (table, key column, change, the constraints that refuse it), each row
# keyed by the proposal. decision_enum's state is refused by two, the
# state's own and the state's form.
_DECODE_DAMAGE: dict[str, tuple[str, str, dict[str, object], tuple[str, ...]]] = {
    "target_json": (
        "memory_proposals",
        "proposal_id",
        {"target_segments": "[broken"},
        ("ck_memory_proposals_target_segments",),
    ),
    "decision_enum": (
        "memory_proposal_decisions",
        "proposal_id",
        {"state": "unknown"},
        (
            "ck_memory_proposal_decisions_state",
            "ck_memory_proposal_decisions_state_form",
        ),
    ),
}


@pytest.mark.parametrize(
    "error_type",
    [ValueError, TypeError, KeyError, IndexError, AttributeError, AssertionError],
)
def test_stored_decode_guard_does_not_swallow_unrelated_snapshot_bugs(
    catalogue: Catalogue,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[Exception],
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    assert isinstance(invoke(s, "propose", p), Committed)

    def broken_snapshot(*args: Any, **kwargs: Any) -> None:
        raise error_type("unrelated implementation fault")

    monkeypatch.setattr(s, "_snapshot", broken_snapshot)
    with pytest.raises(error_type, match="unrelated implementation fault"):
        read(s, p)


@pytest.mark.parametrize(
    "method,shape",
    [
        (method, shape)
        for method in ("propose", "accept", "reject")
        for shape in ("missing", "container", "uuid_type")
    ]
    + [("accept", "empty_promotions")],
)
def test_malformed_stored_replay_payload_is_opaque_and_audited(
    catalogue: Catalogue, tmp_path: Path, method: str, shape: str
) -> None:
    seed(tmp_path)
    p, s, key = proposal(), service(tmp_path), uuid4()
    if method != "propose":
        assert isinstance(invoke(s, "propose", p), Committed)
    command = {
        "propose": p,
        "accept": accept(p),
        "reject": api().RejectProposal(p.scope, p.proposal_id, "No"),
    }[method]
    first = invoke(s, method, command, key=key)
    assert isinstance(first, Committed)
    # A receipt is canonical bytes no CHECK reads; only the table's
    # no-update trigger refuses the write.
    with h._tampered(catalogue, tmp_path, "data") as connection:
        row = connection.execute(
            "SELECT result_bytes FROM idempotency_records WHERE mutation_id=?",
            (str(first.mutation_receipt.mutation_id),),
        ).fetchone()
        payload = json.loads(row[0])
        if shape == "missing":
            payload = {}
        elif shape == "container":
            payload = []
        elif shape == "empty_promotions":
            payload["result"]["promotions"] = []
        elif method == "accept":
            payload["result"]["evidence_id"] = []
        else:
            payload["proposal_id"] = []
        encoded = json.dumps(payload).encode()
        connection.execute(
            "UPDATE idempotency_records SET result_bytes=?, result_digest=? WHERE mutation_id=?",
            (
                encoded,
                hashlib.sha256(encoded).digest(),
                str(first.mutation_receipt.mutation_id),
            ),
        )
    assert h._dangling_references(catalogue, tmp_path) == []
    before = len(h._audit_rows(tmp_path))
    result = invoke(s, method, command, key=key)
    assert isinstance(result, Rejected)
    assert result.failure.code.value == "authorisation_denied"
    assert len(h._audit_rows(tmp_path)) == before + 1


@pytest.mark.parametrize("method", ["read", "list"])
@pytest.mark.parametrize("reference_scope", [h._SIBLING_SCOPE, h._CHILD_SCOPE])
def test_reference_disclosure_never_widens_explicit_source_closure(
    catalogue: Catalogue, tmp_path: Path, method: str, reference_scope: Any
) -> None:
    seed(tmp_path)
    p, s = proposal(), service(tmp_path)
    assert isinstance(invoke(s, "propose", p), Committed)
    assert isinstance(invoke(s, "accept", accept(p)), Committed)
    evidence, fact = uuid4(), uuid4()
    h._insert_evidence_row(tmp_path, evidence, scope=reference_scope)
    h._insert_fact_row(tmp_path, fact, scope=reference_scope)
    # Corrupted-but-SQL-valid references must not widen this source's view,
    # even for a reader with broad realm authority. Live history now refuses
    # a decision that disagrees with its actual receipt/publication (F2).
    # Both references exist, so only the no-update trigger refuses it.
    with h._tampered(catalogue, tmp_path, "data") as connection:
        connection.execute(
            "UPDATE memory_proposal_decisions SET evidence_id=?, promoted_fact_id=? WHERE proposal_id=?",
            (str(evidence), str(fact), str(p.proposal_id)),
        )
    assert h._dangling_references(catalogue, tmp_path) == []
    actor = reviewer(tmp_path, segments=())
    command = (
        api().ReadProposal(p.scope, p.proposal_id)
        if method == "read"
        else api().ListProposals(p.scope)
    )
    result = invoke(s, method, command, actor=actor)
    assert isinstance(result, Rejected)
    assert result.failure.code.value == "authorisation_denied"


def _newer(path: Path) -> Any:
    s = service(path)
    s._screen = s._authority._screen = NewerScreen()
    return s


def _stored(path: Path) -> list[Any]:
    return [
        h._rows(path, f"SELECT count(*) FROM {table}")
        for table in (
            "memory_proposals",
            "memory_proposal_decisions",
            "idempotency_records",
            "facts",
        )
    ]


@pytest.mark.parametrize("method", ["propose", "reject"])
def test_repeat_of_a_committed_reason_outlives_a_stricter_rule(
    catalogue: Catalogue, tmp_path: Path, method: str
) -> None:
    seed(tmp_path)
    s, p, key = service(tmp_path), proposal(), uuid4()
    command: Any = replace(p, reason="legacy one")
    if method == "reject":
        assert isinstance(invoke(s, "propose", p), Committed)
        command = api().RejectProposal(p.scope, p.proposal_id, "legacy one")
    first = invoke(s, method, command, key=key)
    assert isinstance(first, Committed)
    before = _stored(tmp_path)

    newer = _newer(tmp_path)
    again = invoke(newer, method, command, key=key)
    assert isinstance(again, Replayed)
    assert again.value == first.value
    assert again.mutation_receipt == first.mutation_receipt

    # Content the rules now refuse is refused under any key, the used one
    # included, and its digest is kept nowhere. A clean change conflicts.
    refused = replace(command, reason="legacy two")
    for retry, changed in ((uuid4(), command), (uuid4(), refused), (key, refused)):
        denied = invoke(newer, method, changed, key=retry)
        assert isinstance(denied, Rejected)
        assert denied.failure.code is FailureCode.SECRET_REJECTED
    conflict = invoke(newer, method, replace(command, reason="clean"), key=key)
    assert isinstance(conflict, Rejected)
    assert conflict.failure.code is FailureCode.IDEMPOTENCY_CONFLICT
    events = repr(h._rows(tmp_path, "SELECT canonical_event FROM audit_events"))
    assert digest(command).hex() in events
    assert digest(refused).hex() not in events and "legacy" not in events

    h._revoke_grant_row(
        tmp_path,
        h._INGEST_GRANT_ID if method == "propose" else h._PROMOTE_GRANT_ID,
    )
    for changed in (command, refused):
        denied = invoke(newer, method, changed, key=key)
        assert isinstance(denied, Rejected)
        assert denied.failure.code is FailureCode.AUTHORISATION_DENIED
    assert _stored(tmp_path) == before


def test_repeat_of_an_acceptance_outlives_a_stricter_rule(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The proposal's reason is screened again for a new acceptance only."""
    seed(tmp_path)
    s, key = service(tmp_path), uuid4()
    done = replace(proposal(), reason="legacy one")
    pending = replace(proposal(), reason="legacy two")
    for p in (done, pending):
        assert isinstance(invoke(s, "propose", p), Committed)
    first = invoke(s, "accept", accept(done), key=key)
    assert isinstance(first, Committed)
    before = _stored(tmp_path)
    newer = _newer(tmp_path)
    again = invoke(newer, "accept", accept(done), key=key)
    assert isinstance(again, Replayed) and again.value == first.value
    refused = invoke(newer, "accept", accept(pending))
    assert isinstance(refused, Rejected)
    assert refused.failure.code is FailureCode.SECRET_REJECTED
    assert _stored(tmp_path) == before
    h._revoke_grant_row(tmp_path, h._PROMOTE_GRANT_ID)
    denied = invoke(newer, "accept", accept(done), key=key)
    assert isinstance(denied, Rejected)
    assert denied.failure.code is FailureCode.AUTHORISATION_DENIED


def test_repeat_of_a_refused_proposal_is_checked_afresh(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A refusal reserves nothing, so the rule of the day decides."""
    seed(tmp_path)
    p, key = replace(proposal(), reason="legacy one"), uuid4()
    for _ in range(2):
        refused = invoke(_newer(tmp_path), "propose", p, key=key)
        assert isinstance(refused, Rejected)
        assert refused.failure.code is FailureCode.SECRET_REJECTED
    assert isinstance(invoke(service(tmp_path), "propose", p, key=key), Committed)


@pytest.mark.parametrize("method", ["propose", "reject"])
def test_another_principal_cannot_tell_stored_content_from_a_wrong_guess(
    catalogue: Catalogue, tmp_path: Path, method: str
) -> None:
    """The committed key and content are a repeat for their principal only."""
    seed(tmp_path)
    s, p, key = service(tmp_path), proposal(), uuid4()
    command: Any = replace(p, reason="legacy one")
    if method == "reject":
        assert isinstance(invoke(s, "propose", p), Committed)
        command = api().RejectProposal(p.scope, p.proposal_id, "legacy one")
    assert isinstance(invoke(s, method, command, key=key), Committed)
    before = _stored(tmp_path)
    other = reviewer(tmp_path)
    h._insert_grant(
        tmp_path,
        grant_id=uuid4(),
        principal_id=other.principal_id,
        operations=frozenset({GrantOperation.INGEST}),
    )
    newer = _newer(tmp_path)
    # Standing is proven: a clean change reaches the conflict decision.
    clean = invoke(newer, method, replace(command, reason="ok"), key=key, actor=other)
    assert isinstance(clean, Rejected)
    assert clean.failure.code is FailureCode.IDEMPOTENCY_CONFLICT
    stored, guess = (
        invoke(newer, method, replace(command, reason=reason), key=key, actor=other)
        for reason in ("legacy one", "legacy two")
    )
    assert isinstance(stored, Rejected) and isinstance(guess, Rejected)
    assert stored.failure == guess.failure
    assert stored.failure.code is FailureCode.SECRET_REJECTED
    assert _stored(tmp_path) == before


def _naming(path: Path, method: str, actor: Actor) -> Callable[[], Any]:
    """One operation by ``actor`` on a proposal, or, for ``propose``, on its
    source."""
    p = proposal()
    if method != "propose":
        assert isinstance(invoke(service(path), "propose", p), Committed)
    command = {
        "propose": p,
        "read": api().ReadProposal(p.scope, p.proposal_id),
        "list": api().ListProposals(p.scope, after=p.proposal_id),
        "accept": accept(p),
        "reject": api().RejectProposal(p.scope, p.proposal_id, "No"),
    }[method]
    key = uuid4()
    return lambda: invoke(service(path), method, command, key=key, actor=actor)


@pytest.mark.parametrize("method", ["propose", "read", "list", "accept", "reject"])
def test_damage_to_a_source_the_caller_may_not_read_is_not_told(
    catalogue: Catalogue, tmp_path: Path, method: str
) -> None:
    seed(tmp_path)
    actor = reviewer(tmp_path, clearance=Classification.PUBLIC)
    operation = _naming(tmp_path, method, actor)
    operation()  # The first use of a store sends the store's own checks too.
    intact = _refusal(tmp_path, operation)
    _damage_body(catalogue, tmp_path, h._SOURCE_FACT_ID)
    assert _refusal(tmp_path, operation) == intact


@pytest.mark.parametrize("method", ["propose", "read", "accept", "reject"])
def test_a_damaged_source_the_caller_may_read_still_fails_the_operation(
    catalogue: Catalogue, tmp_path: Path, method: str
) -> None:
    seed(tmp_path)
    operation = _naming(tmp_path, method, reviewer(tmp_path))
    _damage_body(catalogue, tmp_path, h._SOURCE_FACT_ID)
    with pytest.raises(StoreError, match="^store_value_unreadable$"):
        operation()


def _damage_reason(
    catalogue: Catalogue, path: Path, whose: str, *proposals: UUID
) -> None:
    """The stored reason of each proposal, or of its rejection, no longer
    valid UTF-8."""
    table = {
        "proposal": "memory_proposals",
        "rejection": "memory_proposal_decisions",
    }[whose]
    with h._tampered(catalogue, path, "data") as connection:
        for identity in proposals:
            changed = connection.execute(
                f"UPDATE {table} SET reason = ? WHERE proposal_id = ?",
                (b"\xff", str(identity)),
            )
            assert changed.rowcount == 1


def _rejected(path: Path, p: Any) -> None:
    command = api().RejectProposal(p.scope, p.proposal_id, "No")
    assert isinstance(invoke(service(path), "reject", command), Committed)


@pytest.mark.parametrize("whose", ["proposal", "rejection"])
@pytest.mark.parametrize("method", ["propose", "read", "list", "accept", "reject"])
def test_damage_to_a_reason_the_caller_may_not_read_is_not_told(
    catalogue: Catalogue, tmp_path: Path, method: str, whose: str
) -> None:
    """``propose`` names the hidden proposal's ID with a source of its own."""
    seed(tmp_path)
    p, own = proposal(), uuid4()
    assert isinstance(invoke(service(tmp_path), "propose", p), Committed)
    _rejected(tmp_path, p)
    actor = reviewer(tmp_path, clearance=Classification.PUBLIC)
    h._insert_fact_row(tmp_path, own, classification=Classification.PUBLIC)
    command = {
        "propose": replace(p, source_fact_id=own),
        "read": api().ReadProposal(p.scope, p.proposal_id),
        "list": api().ListProposals(p.scope, after=p.proposal_id),
        "accept": accept(p),
        "reject": api().RejectProposal(p.scope, p.proposal_id, "No"),
    }[method]
    key = uuid4()

    def operation() -> Any:
        return invoke(service(tmp_path), method, command, key=key, actor=actor)

    operation()  # The first use of a store sends the store's own checks too.
    intact = _refusal(tmp_path, operation)
    _damage_reason(catalogue, tmp_path, whose, p.proposal_id)
    assert _refusal(tmp_path, operation) == intact


@pytest.mark.parametrize("whose", ["proposal", "rejection"])
@pytest.mark.parametrize("method", ["read", "accept", "reject"])
def test_a_damaged_reason_the_caller_may_read_still_fails_the_operation(
    catalogue: Catalogue, tmp_path: Path, method: str, whose: str
) -> None:
    seed(tmp_path)
    p = proposal()
    assert isinstance(invoke(service(tmp_path), "propose", p), Committed)
    _rejected(tmp_path, p)
    _damage_reason(catalogue, tmp_path, whose, p.proposal_id)
    command = {
        "read": api().ReadProposal(p.scope, p.proposal_id),
        "accept": accept(p),
        "reject": api().RejectProposal(p.scope, p.proposal_id, "No"),
    }[method]
    with pytest.raises(StoreError, match="^store_value_unreadable$"):
        invoke(service(tmp_path), method, command, actor=reviewer(tmp_path))


def _listed(path: Path, count: int, source: UUID, *, first: int = 1) -> list[UUID]:
    """That many rejected proposals of ``source``, in the list's order, with
    room between their IDs."""
    found = []
    for n in range(count):
        p = replace(
            proposal(), proposal_id=UUID(int=first + 2 * n), source_fact_id=source
        )
        assert isinstance(invoke(service(path), "propose", p), Committed)
        _rejected(path, p)
        found.append(p.proposal_id)
    return found


@pytest.mark.parametrize("whose", ["proposal", "rejection"])
def test_a_list_counts_the_damaged_proposals_and_pages_past_them(
    catalogue: Catalogue, tmp_path: Path, whose: str
) -> None:
    seed(tmp_path)
    ids = _listed(tmp_path, 5, h._SOURCE_FACT_ID)
    s, actor = service(tmp_path), reviewer(tmp_path)
    s._logger = logger = Mock()

    def pages(limit: int) -> list[Any]:
        found: list[Any] = []
        after = None
        while not found or after is not None:
            command = api().ListProposals(h._SOURCE_SCOPE, limit=limit, after=after)
            found.append(invoke(s, "list", command, actor=actor))
            after = found[-1].next_cursor
        return found

    (whole,) = pages(5)
    assert whole.unreadable == 0
    assert logger.mock_calls == []
    # In the middle, side by side, and the last.
    _damage_reason(catalogue, tmp_path, whose, ids[1], ids[2], ids[4])
    (page,) = pages(5)
    assert page.items == (whole.items[0], whole.items[3])
    assert (page.unreadable, page.next_cursor) == (3, None)
    paged = pages(1)
    assert [item for page in paged for item in page.items] == list(page.items)
    assert [page.unreadable for page in paged] == [0, 1, 1, 0, 1]
    assert [page.next_cursor for page in paged] == [*ids[:4], None]
    # The operator is told which, once each: never for the row beyond a page.
    told = [
        (
            (LogEvent.PROPOSAL_REASON_UNREADABLE,),
            {
                "level": logging.WARNING,
                "transport": None,
                "correlation_id": h._CORRELATION_ID,
                "proposal_id": identity,
            },
        )
        for identity in (ids[1], ids[2], ids[4])
    ]
    assert logger.emit.call_args_list == told * 2
    assert [(len(p.items), p.unreadable) for p in pages(2)] == [(1, 1), (1, 1), (0, 1)]
    assert logger.emit.call_args_list == told * 3


@pytest.mark.parametrize("whose", ["proposal", "rejection"])
def test_a_list_tells_nothing_of_damage_the_caller_may_not_read(
    catalogue: Catalogue, tmp_path: Path, whose: str
) -> None:
    """Hidden proposals lie between, before and after those it may read."""
    seed(tmp_path)
    public = uuid4()
    h._insert_fact_row(tmp_path, public, classification=Classification.PUBLIC)
    hidden = _listed(tmp_path, 4, h._SOURCE_FACT_ID, first=1)
    shown = _listed(tmp_path, 3, public, first=2)
    s = service(tmp_path)
    s._logger = logger = Mock()
    actor = reviewer(tmp_path, clearance=Classification.PUBLIC)

    def operations() -> list[tuple[object, ...]]:
        return [
            _answer(
                tmp_path,
                lambda limit=limit, after=after: invoke(  # type: ignore[misc]
                    s,
                    "list",
                    api().ListProposals(h._SOURCE_SCOPE, limit=limit, after=after),
                    actor=actor,
                ),
            )
            for limit, after in ((1, None), (1, shown[0]), (2, None), (50, None))
        ]

    operations()  # The first use of a store sends the store's own checks too.
    intact = operations()
    assert [answer[0].next_cursor for answer in intact] == [  # type: ignore[attr-defined]
        shown[0],
        shown[1],
        shown[1],
        None,
    ]
    _damage_reason(catalogue, tmp_path, whose, *hidden)
    assert operations() == intact
    assert logger.mock_calls == []


def test_a_list_and_its_pages_show_a_proposal_whose_source_is_damaged(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A proposal holds nothing of its source's body, so none is left out."""
    seed(tmp_path)
    other = uuid4()
    h._insert_fact_row(tmp_path, other)
    s, actor = service(tmp_path), reviewer(tmp_path)
    for source in (h._SOURCE_FACT_ID, other, h._SOURCE_FACT_ID):
        p = replace(proposal(), source_fact_id=source)
        assert isinstance(invoke(s, "propose", p), Committed)
    whole = invoke(s, "list", api().ListProposals(p.scope), actor=actor)
    assert len(whole.items) == 3
    _damage_body(catalogue, tmp_path, h._SOURCE_FACT_ID)
    assert invoke(s, "list", api().ListProposals(p.scope), actor=actor) == whole
    paged, after = [], None
    for _ in whole.items:
        command = api().ListProposals(p.scope, limit=1, after=after)
        page = invoke(s, "list", command, actor=actor)
        paged.extend(page.items)
        after = page.next_cursor
    assert tuple(paged) == whole.items and after is None
