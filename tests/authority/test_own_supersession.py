"""Own supersession: a principal without ``invalidate`` may supersede its own candidates.

The narrow grant needs every named fact to be a candidate the actor ingested
itself under a scope its live ``ingest`` grant still covers. A replacement is
optional (I-106); one that is named must be a fact the actor also ingested at
that same scope. Anything else is the ordinary ``authorisation_denied`` and
writes nothing.
"""

import json
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import test_mutations as h
from support import catalogue_rows
from support.catalogue_fixture import Catalogue
from support.store import catalogue_store

from cairn.authority.credentials import GrantOperation
from cairn.authority.gate import AUTHORISATION_DENIED_MESSAGE
from cairn.authority.mutations import CairnAuthority, InvalidateFacts
from cairn.catalogue.audit import (
    Classification,
    Scope,
    ScopeSegment,
    TrustClass,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.transactions import (
    CatalogueTransactions,
    Committed,
    FailureCode,
    MutationReceipt,
    Rejected,
    Replayed,
)
from cairn.catalogue.verification import verify_store

_REPLACEMENT_ID = UUID("cccccccc-3333-4ccc-8ccc-cccccccccccc")
_REPLACEMENT_ASSERTION_ID = UUID("cccccccc-0000-4ccc-8ccc-000000000003")

# The competing writes of the writer-window races, the test's own
# statements, sent through the catalogue's store and registered for it
# (Catalogue.extend, before the test's first store is built).
_REVOKE = (
    "INSERT INTO grant_revocations (grant_id, revoked_at, revoked_by, reason_code) "
    "VALUES (?, ?, NULL, ?)"
)
_WITHDRAW = (
    "INSERT INTO fact_invalidations (fact_id, invalidated_at, principal_id, "
    "superseded_by, reason) VALUES (?, ?, ?, NULL, 'x')"
)
_RACES = [_REVOKE, _WITHDRAW]
_SITE = "tests/authority/test_own_supersession.py"


def _racing(
    catalogue: Catalogue, statement: str, parameters: tuple[str, ...], fires: list[int]
) -> Callable[[Path], None]:
    """A writer sending ``statement`` through the store of the catalogue it
    is handed; each firing appends what it cost in admissions of the
    fixture's stores (one write transaction on PostgreSQL, where every
    admission is counted)."""

    def write(path: Path) -> None:
        before = catalogue.admissions
        with catalogue_store(path).write() as connection:
            connection.execute(statement, parameters)
            connection.commit()
        fires.append(catalogue.admissions - before)

    return write


def _one_write(catalogue: Catalogue) -> list[int]:
    return [(1)]


def _assertion(
    path: Path,
    assertion_id: UUID,
    *,
    principal_id: UUID = h._AGENT_ID,
    scope: Scope = h._SOURCE_SCOPE,
    classification: Classification = Classification.INTERNAL,
) -> None:
    with catalogue_rows.write(path) as connection:
        connection.execute(
            "INSERT INTO assertions (assertion_id, realm_id, scope_segments, "
            "classification, source_type, principal_id, observed_at, metadata, "
            "recorded_at) VALUES (?, ?, ?, ?, 'agent-claim', ?, NULL, NULL, ?)",
            (
                str(assertion_id),
                scope.realm,
                h._json_column(
                    [{"id": s.identifier, "kind": s.kind} for s in scope.segments]
                ),
                classification.value,
                str(principal_id),
                h._TS,
            ),
        )


def seed(
    path: Path,
    *,
    ingest_segments: tuple[ScopeSegment, ...] = (),
    write_classifications: frozenset[Classification] = h._ALL_CLASSIFICATIONS,
    trust: TrustClass = TrustClass.CANDIDATE,
    target_owner: UUID = h._AGENT_ID,
    replacement_owner: UUID = h._AGENT_ID,
    replacement_scope: Scope = h._SOURCE_SCOPE,
    replacement_classification: Classification = Classification.INTERNAL,
) -> None:
    """An agent holding ``retrieve`` and ``ingest`` at the realm root, no
    ``invalidate``, one target fact and one replacement fact."""
    h._seed_catalogue(path)
    h._seed_ingester(
        path, segments=ingest_segments, write_classifications=write_classifications
    )
    h._insert_grant(
        path,
        grant_id=h._RETRIEVE_GRANT_ID,
        segments=(),
        operations=frozenset({GrantOperation.RETRIEVE}),
    )
    if h._OUTSIDER_ID in (target_owner, replacement_owner):
        h._seed_outsider(path)
    _assertion(path, h._SOURCE_ASSERTION_ID, principal_id=target_owner)
    h._insert_fact_row(path, trust=trust)
    _assertion(
        path,
        _REPLACEMENT_ASSERTION_ID,
        principal_id=replacement_owner,
        scope=replacement_scope,
        classification=replacement_classification,
    )
    h._insert_fact_row(
        path,
        _REPLACEMENT_ID,
        scope=replacement_scope,
        body="replacement body",
        classification=replacement_classification,
        assertion_id=_REPLACEMENT_ASSERTION_ID,
    )


def supersede(
    authority: CairnAuthority,
    *,
    fact_ids: tuple[UUID, ...] = (h._SOURCE_FACT_ID,),
    replacement: UUID | None = _REPLACEMENT_ID,
    allow: bool = True,
    scope: Scope | None = h._SOURCE_SCOPE,
    key: UUID = h._IDEMPOTENCY_KEY,
) -> object:
    return authority.invalidate(
        h._agent_actor(),
        InvalidateFacts(
            fact_ids=fact_ids, reason=h._INVALIDATE_REASON, superseded_by=replacement
        ),
        idempotency_key=key,
        correlation_id=h._CORRELATION_ID,
        reauthorise_at_commit=True,
        expected_scope=scope,
        allow_own_supersession=allow,
    )


def _invalidations(path: Path) -> list[tuple[object, ...]]:
    return h._rows(path, "SELECT fact_id, superseded_by FROM fact_invalidations")


def _assert_denied(
    path: Path,
    result: object,
    reason: str,
    code: FailureCode = FailureCode.AUTHORISATION_DENIED,
) -> None:
    assert isinstance(result, Rejected)
    assert result.failure.code is code
    assert _invalidations(path) == []
    assert h._audit_rows(path)[-1][-1] == reason


def _receipt_bytes(_value: None, receipt: MutationReceipt) -> bytes:
    """A canonical stored result that holds its receipt alone."""
    return json.dumps(
        {
            "mutation_receipt": {
                "command_digest": receipt.command_digest.hex(),
                "mutation_id": str(receipt.mutation_id),
            }
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _no_replay(_stored: bytes) -> tuple[None, MutationReceipt]:
    raise AssertionError("a fresh key replays nothing")


def _audit_seeded_ingests(path: Path) -> None:
    """The audited ingest the verifier expects of each fact ``seed`` planted:
    this test's own invalidate event, renamed to an ingest of each."""
    # The first: a replay's event follows the original's.
    (raw,), *_ = h._rows(
        path,
        "SELECT canonical_event FROM audit_events "
        "WHERE action_code = 'invalidate' ORDER BY sequence",
    )
    draft = parse_canonical_audit_bytes(cast(bytes, raw)).draft
    assert draft.principal_id is not None
    for assertion_id, fact_id in (
        (h._SOURCE_ASSERTION_ID, h._SOURCE_FACT_ID),
        (_REPLACEMENT_ASSERTION_ID, _REPLACEMENT_ID),
    ):
        CatalogueTransactions(
            catalogue_store(path),
            writer_gate=threading.Lock(),
            clock=lambda: h._NOW,
            uuid_factory=uuid4,
        ).mutate_idempotent(
            replace(
                draft,
                action_code="ingest",
                reason_code="assertion_ingested",
                affected_assertion_ids=(assertion_id,),
                affected_fact_ids=(fact_id,),
            ),
            principal_id=draft.principal_id,
            operation="ingest",
            idempotency_key=uuid4(),
            command_digest=bytes(32),
            result_schema="cairn.authority.assertion/v1",
            mutation=lambda _tx: None,
            encode=_receipt_bytes,
            decode=_no_replay,
        )


@pytest.mark.parametrize("scope", [h._SOURCE_SCOPE, None])
def test_agent_supersedes_its_own_candidate(
    catalogue: Catalogue, tmp_path: Path, scope: Scope | None
) -> None:
    seed(tmp_path)
    result = supersede(h._authority(tmp_path), scope=scope)
    assert isinstance(result, Committed)
    assert _invalidations(tmp_path) == [(str(h._SOURCE_FACT_ID), str(_REPLACEMENT_ID))]
    event = h._allow_event(tmp_path)
    assert event["reason_code"] == "own_facts_superseded"
    assert event["grant_id"] == str(h._INGEST_GRANT_ID)
    assert event["action_code"] == "invalidate"
    # Its own audited event accounts for the row.
    _audit_seeded_ingests(tmp_path)
    assert (
        verify_store(catalogue_store(tmp_path), h._INSTANCE_ID).invalidation_count == 1
    )


def test_replay_returns_original_receipt(catalogue: Catalogue, tmp_path: Path) -> None:
    seed(tmp_path)
    authority = h._authority(tmp_path)
    first = supersede(authority)
    replay = supersede(authority)
    assert isinstance(first, Committed) and isinstance(replay, Replayed)
    assert first.value == replay.value
    assert len(_invalidations(tmp_path)) == 1


def test_contract_invalidate_surface_gains_nothing(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path)
    _assert_denied(
        tmp_path,
        supersede(h._authority(tmp_path), allow=False),
        "invalidate_grant_not_held",
    )


def test_invalidate_holder_keeps_the_ordinary_path(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path)
    h._insert_grant(
        tmp_path,
        grant_id=h._INVALIDATE_GRANT_ID,
        segments=(),
        operations=frozenset({GrantOperation.INVALIDATE}),
    )
    assert isinstance(supersede(h._authority(tmp_path)), Committed)
    event = h._allow_event(tmp_path)
    assert event["reason_code"] == "facts_invalidated"
    assert event["grant_id"] == str(h._INVALIDATE_GRANT_ID)


@pytest.mark.parametrize("scope", [h._SOURCE_SCOPE, None])
def test_agent_withdraws_its_own_candidate_without_a_replacement(
    catalogue: Catalogue, tmp_path: Path, scope: Scope | None
) -> None:
    """I-106: the same standing as own supersession, with no replacement."""
    seed(tmp_path)
    authority = h._authority(tmp_path)
    result = supersede(authority, replacement=None, scope=scope)
    assert isinstance(result, Committed)
    assert _invalidations(tmp_path) == [(str(h._SOURCE_FACT_ID), None)]
    event = h._allow_event(tmp_path)
    assert event["reason_code"] == "own_facts_withdrawn"
    assert event["grant_id"] == str(h._INGEST_GRANT_ID)
    assert event["action_code"] == "invalidate"
    replay = supersede(authority, replacement=None, scope=scope)
    assert isinstance(replay, Replayed) and replay.value == result.value
    assert len(_invalidations(tmp_path)) == 1
    _audit_seeded_ingests(tmp_path)
    assert (
        verify_store(catalogue_store(tmp_path), h._INSTANCE_ID).invalidation_count == 1
    )


def test_contract_invalidate_surface_gains_no_withdrawal(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path)
    _assert_denied(
        tmp_path,
        supersede(h._authority(tmp_path), replacement=None, allow=False),
        "invalidate_grant_not_held",
    )


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ({"target_owner": h._OUTSIDER_ID}, "own_supersession_not_source"),
        ({"trust": TrustClass.VALIDATED}, "own_supersession_not_candidate"),
        ({"trust": TrustClass.FAILED_APPROACH}, "own_supersession_not_candidate"),
        ({"ingest_segments": (h._SIBLING_JOB,)}, "own_supersession_ingest_not_held"),
        (
            {"write_classifications": frozenset({Classification.PUBLIC})},
            "own_supersession_ingest_not_held",
        ),
    ],
)
def test_withdrawal_keeps_every_condition_on_the_named_fact(
    catalogue: Catalogue, tmp_path: Path, case: dict[str, Any], reason: str
) -> None:
    """Dropping the replacement drops no condition on the fact withdrawn."""
    seed(tmp_path, **case)
    _assert_denied(
        tmp_path,
        supersede(h._authority(tmp_path), replacement=None, scope=None),
        reason,
    )


def test_withdrawing_an_already_withdrawn_own_fact_is_a_data_refusal(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path)
    authority = h._authority(tmp_path)
    assert isinstance(supersede(authority, replacement=None), Committed)
    again = supersede(authority, replacement=None, key=uuid4())
    assert isinstance(again, Rejected)
    assert again.failure.code is FailureCode.INVALID_REQUEST
    assert h._audit_rows(tmp_path)[-1][-1] == "fact_already_invalidated"
    assert len(_invalidations(tmp_path)) == 1


@pytest.mark.parametrize("replay", [False, True])
def test_ingest_revocation_inside_the_writer_window_refuses_a_withdrawal(
    catalogue: Catalogue, tmp_path: Path, replay: bool
) -> None:
    catalogue.extend(_RACES, _SITE)
    seed(tmp_path)
    if replay:
        assert isinstance(
            supersede(h._authority(tmp_path), replacement=None), Committed
        )
    fires: list[int] = []
    revoke = _racing(
        catalogue, _REVOKE, (str(h._INGEST_GRANT_ID), h._TS, "superseded"), fires
    )
    transactions = h._GrantRaceTransactions(
        catalogue_store(tmp_path),
        writer_gate=threading.Lock(),
        clock=lambda: h._NOW,
        uuid_factory=uuid4,
        interfere=revoke,
        data_path=tmp_path,
    )
    result = supersede(
        h._authority(tmp_path, transactions=transactions), replacement=None
    )
    assert fires == _one_write(catalogue)
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.AUTHORISATION_DENIED
    assert len(_invalidations(tmp_path)) == int(replay)


def test_fact_cannot_supersede_itself(catalogue: Catalogue, tmp_path: Path) -> None:
    seed(tmp_path)
    _assert_denied(
        tmp_path,
        supersede(
            h._authority(tmp_path),
            fact_ids=(h._SOURCE_FACT_ID, _REPLACEMENT_ID),
            replacement=_REPLACEMENT_ID,
        ),
        "own_supersession_self_reference",
    )


@pytest.mark.parametrize("trust", [TrustClass.VALIDATED, TrustClass.FAILED_APPROACH])
def test_only_candidates_may_be_superseded(
    catalogue: Catalogue, tmp_path: Path, trust: TrustClass
) -> None:
    seed(tmp_path, trust=trust)
    _assert_denied(
        tmp_path, supersede(h._authority(tmp_path)), "own_supersession_not_candidate"
    )


def test_another_principals_fact_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path, target_owner=h._OUTSIDER_ID)
    _assert_denied(
        tmp_path, supersede(h._authority(tmp_path)), "own_supersession_not_source"
    )


def test_another_principals_replacement_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path, replacement_owner=h._OUTSIDER_ID)
    _assert_denied(
        tmp_path,
        supersede(h._authority(tmp_path)),
        "own_supersession_replacement_not_own",
    )


@pytest.mark.parametrize("replacement", [_REPLACEMENT_ID, None])
def test_promoted_fact_is_not_the_promoters_own(
    catalogue: Catalogue, tmp_path: Path, replacement: UUID | None
) -> None:
    """A promoted fact carries no assertion of its own, so the promoting
    principal is not its source. The candidate trust is planted to isolate
    the provenance rule from the candidate rule."""
    seed(tmp_path)
    h._insert_evidence_row(tmp_path)
    promoted = uuid4()
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO facts (fact_id, realm_id, scope_segments, body, trust, "
            "classification, assertion_id, derived_from, promoted_by, evidence_id, "
            "valid_from, valid_to, recorded_at) SELECT ?, realm_id, scope_segments, "
            "'promoted body', 'candidate', classification, NULL, fact_id, ?, ?, "
            "NULL, NULL, recorded_at FROM facts WHERE fact_id = ?",
            (
                str(promoted),
                str(h._AGENT_ID),
                str(h._NAMED_EVIDENCE_ID),
                str(h._SOURCE_FACT_ID),
            ),
        )
    _assert_denied(
        tmp_path,
        supersede(
            h._authority(tmp_path), fact_ids=(promoted,), replacement=replacement
        ),
        "own_supersession_not_source",
    )


@pytest.mark.parametrize(
    "replacement_scope",
    [
        h._PARENT_SCOPE,
        h._CHILD_SCOPE,
        h._SIBLING_SCOPE,
    ],
)
def test_replacement_must_share_the_exact_scope(
    catalogue: Catalogue, tmp_path: Path, replacement_scope: Scope
) -> None:
    seed(tmp_path, replacement_scope=replacement_scope)
    # Without a host scope, so only the own-supersession rule is in play.
    _assert_denied(
        tmp_path, supersede(h._authority(tmp_path), scope=None), "superseded_by_unknown"
    )


def test_unknown_replacement_is_refused(catalogue: Catalogue, tmp_path: Path) -> None:
    seed(tmp_path)
    _assert_denied(
        tmp_path,
        supersede(h._authority(tmp_path), replacement=uuid4(), scope=None),
        "superseded_by_unknown",
    )


def test_ingest_grant_must_cover_the_scope(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path, ingest_segments=(h._SIBLING_JOB,))
    _assert_denied(
        tmp_path, supersede(h._authority(tmp_path)), "own_supersession_ingest_not_held"
    )


def test_ingest_grant_must_still_permit_the_classification(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path, write_classifications=frozenset({Classification.PUBLIC}))
    _assert_denied(
        tmp_path, supersede(h._authority(tmp_path)), "own_supersession_ingest_not_held"
    )


def test_expired_ingest_grant_is_refused(catalogue: Catalogue, tmp_path: Path) -> None:
    h._seed_catalogue(tmp_path)
    h._insert_principal(tmp_path, h._AGENT_ID, label="agent")
    h._insert_credential(tmp_path, h._AGENT_CREDENTIAL_ID, h._AGENT_ID)
    h._insert_grant(
        tmp_path,
        grant_id=h._INGEST_GRANT_ID,
        segments=(),
        expires_at=h._EXPIRED_TS,
    )
    _assertion(tmp_path, h._SOURCE_ASSERTION_ID)
    h._insert_fact_row(tmp_path)
    _assertion(tmp_path, _REPLACEMENT_ASSERTION_ID)
    h._insert_fact_row(
        tmp_path, _REPLACEMENT_ID, assertion_id=_REPLACEMENT_ASSERTION_ID
    )
    _assert_denied(
        tmp_path,
        supersede(h._authority(tmp_path), scope=None),
        "own_supersession_ingest_not_held",
    )


def test_invalidated_replacement_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(tmp_path)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO fact_invalidations (fact_id, invalidated_at, principal_id, "
            "superseded_by, reason) VALUES (?, ?, ?, NULL, 'withdrawn')",
            (str(_REPLACEMENT_ID), h._TS, str(h._AGENT_ID)),
        )
    result = supersede(h._authority(tmp_path))
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.INVALID_REQUEST
    assert _invalidations(tmp_path) == [(str(_REPLACEMENT_ID), None)]


@pytest.mark.parametrize("replay", [False, True])
def test_ingest_revocation_inside_the_writer_window_is_refused(
    catalogue: Catalogue, tmp_path: Path, replay: bool
) -> None:
    catalogue.extend(_RACES, _SITE)
    seed(tmp_path)
    if replay:
        assert isinstance(supersede(h._authority(tmp_path)), Committed)
    fires: list[int] = []
    revoke = _racing(
        catalogue, _REVOKE, (str(h._INGEST_GRANT_ID), h._TS, "superseded"), fires
    )
    transactions = h._GrantRaceTransactions(
        catalogue_store(tmp_path),
        writer_gate=threading.Lock(),
        clock=lambda: h._NOW,
        uuid_factory=uuid4,
        interfere=revoke,
        data_path=tmp_path,
    )
    result = supersede(h._authority(tmp_path, transactions=transactions))
    assert fires == _one_write(catalogue)
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.AUTHORISATION_DENIED
    assert len(_invalidations(tmp_path)) == int(replay)


def test_replacement_invalidated_inside_the_writer_window_is_refused(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    catalogue.extend(_RACES, _SITE)
    seed(tmp_path)
    fires: list[int] = []
    withdraw = _racing(
        catalogue, _WITHDRAW, (str(_REPLACEMENT_ID), h._TS, str(h._AGENT_ID)), fires
    )
    transactions = h._GrantRaceTransactions(
        catalogue_store(tmp_path),
        writer_gate=threading.Lock(),
        clock=lambda: h._NOW,
        uuid_factory=uuid4,
        interfere=withdraw,
        data_path=tmp_path,
    )
    result = supersede(h._authority(tmp_path, transactions=transactions))
    assert fires == _one_write(catalogue)
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.INVALID_REQUEST
    assert _invalidations(tmp_path) == [(str(_REPLACEMENT_ID), None)]


def test_denials_are_publicly_identical(catalogue: Catalogue, tmp_path: Path) -> None:
    """Foreign, validated, unscoped and unknown-replacement refusals share one
    public failure, with a replacement and without one (I-106); only the
    audit reason tells them apart."""
    failures: set[object] = set()
    named: tuple[dict[str, Any], ...] = (
        {"target_owner": h._OUTSIDER_ID},
        {"trust": TrustClass.VALIDATED},
        {"ingest_segments": (h._SIBLING_JOB,)},
    )
    replaced: tuple[dict[str, Any], ...] = (
        {"replacement_owner": h._OUTSIDER_ID},
        {"replacement_scope": h._SIBLING_SCOPE},
    )
    cases = [
        *((case, _REPLACEMENT_ID) for case in named + replaced),
        *((case, None) for case in named),
    ]
    for index, (case, replacement) in enumerate(cases):
        path = tmp_path / str(index)
        path.mkdir()
        seed(path, **case)
        result = supersede(h._authority(path), replacement=replacement, scope=None)
        assert isinstance(result, Rejected)
        assert _invalidations(path) == []
        failures.add(
            (
                result.failure.code,
                result.failure.safe_message,
                result.failure.retry,
                result.failure.detail,
            )
        )
    assert len(failures) == 1


@pytest.mark.parametrize("replacement", [_REPLACEMENT_ID, None])
@pytest.mark.parametrize("second", ["unknown", "foreign", "future", "malformed"])
def test_later_fact_without_standing_is_refused_alike(
    catalogue: Catalogue, tmp_path: Path, second: str, replacement: UUID | None
) -> None:
    """The ordinary check stops at the first fact lacking ``invalidate``, so
    the fallback is the first to look at the rest. An unknown, a foreign, a
    not-yet-recorded and a malformed-timestamp second fact must be refused
    identically."""
    seed(tmp_path)
    identity = uuid4()
    if second == "foreign":
        h._seed_outsider(tmp_path)
        assertion = uuid4()
        _assertion(tmp_path, assertion, principal_id=h._OUTSIDER_ID)
        h._insert_fact_row(tmp_path, identity, assertion_id=assertion)
    elif second in ("future", "malformed"):
        assertion = uuid4()
        _assertion(tmp_path, assertion)
        stamp = h._FUTURE_TS if second == "future" else "2026-13-45T99:99:99.000000Z"
        with pytest.MonkeyPatch.context() as changes:
            changes.setattr(h, "_TS", stamp)
            h._insert_fact_row(tmp_path, identity, assertion_id=assertion)
    result = supersede(
        h._authority(tmp_path),
        fact_ids=(h._SOURCE_FACT_ID, identity),
        replacement=replacement,
        scope=None,
    )
    _assert_denied(
        tmp_path,
        result,
        "own_supersession_not_source" if second == "foreign" else "fact_unknown",
    )
    assert isinstance(result, Rejected)
    assert (result.failure.code, result.failure.safe_message) == (
        FailureCode.AUTHORISATION_DENIED,
        AUTHORISATION_DENIED_MESSAGE,
    )


def test_replacement_classification_must_be_writable(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    seed(
        tmp_path,
        write_classifications=frozenset({Classification.INTERNAL}),
        replacement_classification=Classification.PUBLIC,
    )
    _assert_denied(
        tmp_path,
        supersede(h._authority(tmp_path), scope=None),
        "own_supersession_ingest_not_held",
    )


def test_replay_after_replacement_withdrawn_returns_the_original_receipt(
    catalogue: Catalogue,
    tmp_path: Path,
) -> None:
    """Replacement liveness is a fresh-write precondition, like
    ``fact_already_invalidated``: a replay writes no invalidation and returns
    the receipt of the correction that met it."""
    seed(tmp_path)
    authority = h._authority(tmp_path)
    first = supersede(authority)
    assert isinstance(first, Committed)
    with catalogue_rows.write(tmp_path) as connection:
        connection.execute(
            "INSERT INTO fact_invalidations (fact_id, invalidated_at, principal_id, "
            "superseded_by, reason) VALUES (?, ?, ?, NULL, 'withdrawn')",
            (str(_REPLACEMENT_ID), h._TS, str(h._AGENT_ID)),
        )
    replay = supersede(authority)
    assert isinstance(replay, Replayed)
    assert replay.value == first.value
    assert len(_invalidations(tmp_path)) == 2
