"""remember with descriptors (recall v2, slice S2): ``subject``,
``questions`` and ``identifiers`` stored with a new fact on PostgreSQL in
its own transaction, screened like bodies, shown in history with their
author and never in a recall hit. A remember without
them is byte for byte what it was.
"""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, cast
from uuid import UUID

import pytest
from support.catalogue_fixture import Catalogue
from test_memory import _memory, _seed, _verify
from test_memory_pages import _page
from test_retrieval import (
    _CORRELATION_ID,
    _NOW,
    _SCOPE,
    _agent_actor,
    _authority,
    _insert_credential,
    _insert_principal,
    _outsider_actor,
    _rows,
)

from cairn.authority import memory, mutations
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.housekeeping_types import Suggest
from cairn.authority.memory_codec import memory_value
from cairn.authority.memory_page_types import RecallPage
from cairn.authority.mutations import (
    DESCRIPTORS_ABSENT,
    AssertionIngested,
    Descriptors,
    IngestAssertion,
    Supersede,
    SupersedingIngested,
    _ingest_digest,
)
from cairn.catalogue.audit import (
    ActionKind,
    ChainKind,
    Classification,
    Outcome,
    TrustClass,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.transactions import (
    Committed,
    FailureCode,
    MutationOutcome,
    Rejected,
    Replayed,
)
from cairn.client.validation import validate_history
from cairn.transports.memory.translation import history_result, remember_result

_KEY = UUID("77777777-aaaa-4777-8777-777777777777")
_SUBJECT = "the quartz oven's operating temperature"
_QUESTION = "How hot does the quartz oven run?"
_DESCRIBED = Descriptors(_SUBJECT, (_QUESTION,), ("PR 9104", "v0.12.0"))


def _command(bodies: tuple[str, ...]) -> IngestAssertion:
    return IngestAssertion(
        scope=_SCOPE,
        classification=Classification.INTERNAL,
        source_type=SourceType.AGENT_CLAIM,
        facts=tuple(FactDraft(body, None, None) for body in bodies),
    )


def _remember(
    path: Path,
    bodies: tuple[str, ...],
    descriptors: tuple[Descriptors | None, ...],
    *,
    key: UUID = _KEY,
    advise: bool = True,
    supersedes: tuple[Supersede | None, ...] = (),
) -> MutationOutcome[AssertionIngested]:
    """What the memory surface's remember hands the authority; with
    ``advise`` false, what v1 ingest does."""
    return _authority(path).ingest(
        _agent_actor(),
        _command(bodies),
        idempotency_key=key,
        correlation_id=_CORRELATION_ID,
        reauthorise_at_commit=True,
        supersedes=supersedes,
        descriptors=descriptors,
        advise=advise,
    )


def _stored(path: Path, catalogue: Catalogue) -> list[tuple[object, ...]]:

    return _rows(path, "SELECT fact_id, descriptor FROM fact_descriptors")


def _reason(path: Path, result: object) -> tuple[object, ...]:
    assert isinstance(result, Rejected)
    event = UUID(str(result.audit_receipt.event_id))
    (row,) = _rows(
        path,
        "SELECT chain_kind, action_code, reason_code FROM audit_events "
        f"WHERE event_id = '{event}'",
    )
    return (result.failure.code, *row)


def _facts(path: Path) -> int:
    return len(_rows(path, "SELECT fact_id FROM facts"))


# --- a plain remember is unchanged ---------------------------------------------


_PLAIN = {"assertion_id", "fact_ids", "evidence_id"}


def test_a_plain_remember_keeps_its_digest_and_is_advised_only_on_postgres(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    command = _command(("body",))
    assert _ingest_digest(command) == _ingest_digest(command, (), ())
    assert _ingest_digest(command) == _ingest_digest(command, (), (None,))
    assert _ingest_digest(command) != _ingest_digest(command, (), (_DESCRIBED,))
    _seed(tmp_path)
    result = _remember(tmp_path, ("body",), ())
    assert isinstance(result, Committed)
    (stored,) = _rows(
        tmp_path, "SELECT result_bytes, command_digest FROM idempotency_records"
    )
    assert bytes(cast(bytes, stored[1])) == _ingest_digest(command)
    document = json.loads(cast(bytes, stored[0]))
    wire = remember_result(result.value).model_dump()
    assert _stored(tmp_path, catalogue) == []

    (fact,) = result.value.fact_ids
    advice = [{"fact_id": str(fact), "codes": [DESCRIPTORS_ABSENT]}]
    assert document["result"]["advice"] == advice and wire["advice"] == advice
    assert "supersessions" not in document["result"]
    assert set(wire) == _PLAIN | {"advice", "fact_indexes"}


def test_v1_ingest_is_never_advised(catalogue: Catalogue, tmp_path: Path) -> None:
    _seed(tmp_path)
    result = _remember(tmp_path, ("body",), (), advise=False)
    assert isinstance(result, Committed)
    assert type(result.value) is AssertionIngested
    (stored,) = _rows(tmp_path, "SELECT result_bytes FROM idempotency_records")
    assert set(json.loads(cast(bytes, stored[0]))["result"]) == _PLAIN


def test_a_receipt_stored_without_advice_replays_without_it(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A receipt stored before advice existed (here: by a v1-shaped call
    under the same key and digest) replays exactly as stored."""
    _seed(tmp_path)
    assert isinstance(_remember(tmp_path, ("body",), (), advise=False), Committed)
    again = _remember(tmp_path, ("body",), ())
    assert isinstance(again, Replayed)
    assert type(again.value) is AssertionIngested
    wire = remember_result(again.value).model_dump()
    assert set(wire) == _PLAIN | {"fact_indexes"}


def test_well_formed_descriptors_are_committed(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    assert not _facts(tmp_path)
    result = _remember(
        tmp_path, ("body",), (Descriptors(identifiers=("manual-entry",)),)
    )
    assert isinstance(result, Committed)
    (fact_id,) = result.value.fact_ids
    assert _facts(tmp_path) == 1
    assert _rows(tmp_path, "SELECT fact_id FROM fact_descriptors") == [(str(fact_id),)]


# --- the shape ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "descriptors",
    [
        Descriptors(subject=""),
        Descriptors(subject="s" * 161),
        Descriptors(subject="é" * 81),
        Descriptors(questions=("too short",)[:0] + ("short",)),
        Descriptors(questions=("q" * 201,)),
        Descriptors(questions=tuple(f"Question number {n}?" for n in range(6))),
        Descriptors(questions=("Where is the oven?", "WHERE IS THE OVEN?")),
        Descriptors(identifiers=("",)),
        Descriptors(identifiers=("i" * 129,)),
        Descriptors(identifiers=("tab\there",)),
        Descriptors(identifiers=tuple(f"id-{n}" for n in range(17))),
        Descriptors(
            subject="s" * 160,
            questions=tuple(f"{n}" + "q" * 199 for n in range(5)),
            identifiers=tuple(f"{n:02}" + "i" * 126 for n in range(16)),
        ),
        Descriptors(),
        Descriptors(subject="lone \ud800 surrogate"),
    ],
    ids=[
        "empty-subject",
        "long-subject",
        "long-subject-bytes",
        "short-question",
        "long-question",
        "six-questions",
        "casefold-duplicate",
        "empty-identifier",
        "long-identifier",
        "control-character",
        "seventeen-identifiers",
        "over-2048-bytes",
        "nothing-given",
        "not-utf8",
    ],
)
def test_each_shape_limit_is_refused_before_standing_and_stores_nothing(
    catalogue: Catalogue, tmp_path: Path, descriptors: Descriptors
) -> None:
    _seed(tmp_path)
    facts = _facts(tmp_path)
    result = _remember(tmp_path, ("body",), (descriptors,))
    assert isinstance(result, Rejected)
    # The shape is decided before standing, so the denial is instance-chain.
    assert _reason(tmp_path, result) == (
        FailureCode.INVALID_REQUEST,
        "instance",
        "ingest",
        "invalid_descriptors",
    )
    assert _facts(tmp_path) == facts
    assert _stored(tmp_path, catalogue) == []


def test_the_limits_themselves_are_accepted(
    catalogue: Catalogue, tmp_path: Path
) -> None:

    _seed(tmp_path)
    widest = Descriptors(
        subject="s" * 160,
        questions=("q" * 8, *(f"{n}" + "q" * 100 for n in range(4))),
        identifiers=tuple(f"{n:02}" + "i" * 20 for n in range(16)),
    )
    assert isinstance(_remember(tmp_path, ("body",), (widest,)), Committed)


def test_a_shape_refusal_comes_before_ingest_standing(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A caller with no standing gets the shape refusal, as a bad
    supersedes shape does: it reads nothing stored."""
    _seed(tmp_path)
    result = _authority(tmp_path).ingest(
        _outsider_actor(),
        _command(("body",)),
        idempotency_key=_KEY,
        correlation_id=_CORRELATION_ID,
        reauthorise_at_commit=True,
        descriptors=(Descriptors(subject=""),),
        advise=True,
    )
    assert _reason(tmp_path, result) == (
        FailureCode.INVALID_REQUEST,
        "instance",
        "ingest",
        "invalid_descriptors",
    )
    assert isinstance(result, Rejected)
    (row,) = _rows(
        tmp_path,
        "SELECT canonical_event FROM audit_events "
        f"WHERE event_id = '{result.audit_receipt.event_id}'",
    )
    assert json.loads(cast(bytes, row[0]))["safe_request_fingerprint"] is None


@pytest.mark.parametrize(
    "descriptors",
    [
        _DESCRIBED,
        Descriptors(
            subject="-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge"
        ),
    ],
    ids=["well-formed", "secret-bearing"],
)
def test_descriptors_from_a_caller_without_ingest_standing_store_nothing(
    catalogue: Catalogue, tmp_path: Path, descriptors: Descriptors
) -> None:
    """Well-formed descriptors do not replace standing: the caller is denied
    before screening, so a secret in one is not even reported."""
    _seed(tmp_path)
    facts = _facts(tmp_path)
    result = _authority(tmp_path).ingest(
        _outsider_actor(),
        _command(("body",)),
        idempotency_key=_KEY,
        correlation_id=_CORRELATION_ID,
        reauthorise_at_commit=True,
        descriptors=(descriptors,),
        advise=True,
    )
    assert _reason(tmp_path, result) == (
        FailureCode.AUTHORISATION_DENIED,
        "instance",
        "ingest",
        "ingest_grant_not_held",
    )
    assert _facts(tmp_path) == facts
    assert _stored(tmp_path, catalogue) == []


def test_a_bad_supersedes_shape_is_refused_before_a_bad_descriptor_shape(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    result = _remember(
        tmp_path,
        ("body",),
        (Descriptors(subject=""),),
        supersedes=(Supersede((), "reason"),),
    )
    assert _reason(tmp_path, result) == (
        FailureCode.INVALID_REQUEST,
        "instance",
        "invalidate",
        "empty_batch",
    )


# --- screening ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("descriptors", "path"),
    [
        (
            Descriptors(
                subject="-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge"
            ),
            "facts[1].subject",
        ),
        (
            Descriptors(
                questions=(
                    _QUESTION,
                    "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge",
                )
            ),
            "facts[1].questions[1]",
        ),
        (
            Descriptors(
                identifiers=(
                    "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge",
                )
            ),
            "facts[1].identifiers[0]",
        ),
    ],
)
def test_a_secret_in_a_descriptor_is_refused_with_its_path_and_stores_nothing(
    catalogue: Catalogue, tmp_path: Path, descriptors: Descriptors, path: str
) -> None:

    _seed(tmp_path)
    facts = _facts(tmp_path)
    result = _remember(tmp_path, ("one", "two"), (None, descriptors))
    assert isinstance(result, Rejected)
    assert result.failure.code is FailureCode.SECRET_REJECTED
    assert result.failure.detail is not None
    assert result.failure.detail.field_path == path
    assert _facts(tmp_path) == facts
    assert _stored(tmp_path, catalogue) == []


# --- characters a body may not hold ----------------------------------------------


@pytest.mark.parametrize(
    ("descriptors", "path"),
    [
        *(
            (Descriptors(subject=f"the {character}kiln"), "facts[1].subject")
            for character in ("\x01", "\x1b", "\x7f", "\x9b", "\u202d", "\u202e")
        ),
        (
            Descriptors(questions=(_QUESTION, "Clear \x1b[2J the screen?")),
            "facts[1].questions[1]",
        ),
        (
            Descriptors(identifiers=("v0.12.0", "invoice \u202egnp.exe")),
            "facts[1].identifiers[1]",
        ),
        (
            Descriptors(identifiers=("left \u202dforced",)),
            "facts[1].identifiers[0]",
        ),
    ],
    ids=ascii,
)
def test_a_descriptor_character_a_body_may_not_hold_is_refused(
    catalogue: Catalogue, tmp_path: Path, descriptors: Descriptors, path: str
) -> None:
    _seed(tmp_path)
    facts = _facts(tmp_path)
    result = _remember(tmp_path, ("one", "two"), (None, descriptors))
    assert _reason(tmp_path, result) == (
        FailureCode.INVALID_REQUEST,
        "realm",
        "ingest",
        "invalid_descriptor_text",
    )
    assert isinstance(result, Rejected) and result.failure.detail is not None
    assert result.failure.detail.rule == "invalid_descriptor_text"
    assert result.failure.detail.field_path == path
    assert _facts(tmp_path) == facts
    assert _stored(tmp_path, catalogue) == []


def test_descriptor_text_a_body_may_hold_is_still_remembered(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Tab, line ends, U+0000, the marks and isolates of mixed-direction
    text, and blank text: a descriptor is optional, so it may say nothing."""
    _seed(tmp_path)
    described = Descriptors(
        "a\tb\r\n\x00c", ("\u05e9\u200f \u2067\u0645\u2069?", " " * 8), ("\u200b",)
    )
    result = _remember(
        tmp_path, ("one", "two"), (described, Descriptors(subject="\u200b "))
    )
    assert isinstance(result, Committed)
    assert len(_stored(tmp_path, catalogue)) == 2


@pytest.mark.parametrize(
    ("body", "observed_at", "reason"),
    [
        ("Clear \x1b[2J the screen.", None, "invalid_body"),
        ("body", _NOW + timedelta(days=2), "invalid_validity"),
        # Before the secret screen, as a body's characters are.
        (
            "-----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEAx7Rk2Pq9vT4mZc8LwYh1NbXs5Dfa0Ge",
            None,
            "invalid_descriptor_text",
        ),
    ],
)
def test_the_order_of_the_fresh_write_rules(
    catalogue: Catalogue,
    tmp_path: Path,
    body: str,
    observed_at: datetime | None,
    reason: str,
) -> None:
    _seed(tmp_path)
    result = _authority(tmp_path).ingest(
        _agent_actor(),
        replace(_command((body,)), observed_at=observed_at),
        idempotency_key=_KEY,
        correlation_id=_CORRELATION_ID,
        reauthorise_at_commit=True,
        descriptors=(Descriptors(subject="the \u202ekiln"),),
    )
    assert _reason(tmp_path, result)[-1] == reason


def test_descriptor_text_stored_before_the_rule_replays_reads_and_verifies(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path)
    described = Descriptors(
        "the \x1b[2Jkiln", ("Where is the \u202ekiln?",), ("PR \u202e9104",)
    )
    with monkeypatch.context() as before:
        before.setattr(mutations, "_unreadable_write_failure", lambda *_: None)
        first = _remember(tmp_path, ("body",), (described,))
    assert isinstance(first, Committed)

    again = _remember(tmp_path, ("body",), (described,))
    assert isinstance(again, Replayed)
    assert again.value == first.value

    (fact,) = first.value.fact_ids
    history = _memory(tmp_path, now=_NOW + timedelta(seconds=1)).history(
        _agent_actor(), memory.History(_SCOPE, fact), correlation_id=_CORRELATION_ID
    )
    assert isinstance(history, memory.MemoryHistory)
    (shown,) = history.descriptors
    assert (shown.subject, shown.questions, shown.identifiers) == (
        described.subject,
        described.questions,
        described.identifiers,
    )
    document = memory_value(history)
    assert validate_history(document, budget=16384) == document
    assert _verify(catalogue, tmp_path) is not None


# --- storage, receipt, history, recall ------------------------------------------


def test_descriptors_are_stored_advised_shown_in_history_and_never_recalled(
    catalogue: Catalogue, tmp_path: Path
) -> None:

    _seed(tmp_path)
    result = _remember(
        tmp_path,
        ("the quartz oven runs at 450 degrees", "the kiln is in hall B"),
        (_DESCRIBED, Descriptors(subject="the kiln's location")),
    )
    assert isinstance(result, Committed)
    value = result.value
    assert isinstance(value, SupersedingIngested) and value.supersessions == ()
    stored = {fact_id: raw for fact_id, raw in _stored(tmp_path, catalogue)}
    assert len(stored) == 2
    by_subject = {
        json.loads(cast(bytes, raw))["subject"]: UUID(cast(str, fact_id))
        for fact_id, raw in stored.items()
    }
    oven, kiln = by_subject[_SUBJECT], by_subject["the kiln's location"]
    assert json.loads(cast(bytes, stored[str(oven)])) == {
        "subject": _SUBJECT,
        "questions": [_QUESTION],
        "identifiers": ["PR 9104", "v0.12.0"],
    }
    # Only the fact without questions is advised.
    assert value.advice == ((kiln, (DESCRIPTORS_ABSENT,)),)
    wire = remember_result(value).model_dump()
    assert wire["advice"] == [{"fact_id": str(kiln), "codes": [DESCRIPTORS_ABSENT]}]
    assert "supersessions" not in wire

    later = _NOW + timedelta(seconds=1)
    history = _memory(tmp_path, now=later).history(
        _agent_actor(), memory.History(_SCOPE, oven), correlation_id=_CORRELATION_ID
    )
    assert isinstance(history, memory.MemoryHistory)
    (shown,) = history.descriptors
    assert (shown.fact_id, shown.principal_id) == (oven, _agent_actor().principal_id)
    assert (shown.subject, shown.questions) == (_SUBJECT, (_QUESTION,))
    body = history_result(history).model_dump()
    assert body["descriptors"][0]["identifiers"] == ["PR 9104", "v0.12.0"]
    document = memory_value(history)
    assert isinstance(document, dict)
    # The upgraded client accepts it, and refuses a descriptor entry for a
    # fact the response does not disclose.
    assert validate_history(document, budget=16384) == document
    forged = json.loads(json.dumps(document))
    forged["descriptors"][0]["fact_id"] = str(kiln)
    with pytest.raises(ValueError, match="^undisclosed_descriptor_fact$"):
        validate_history(forged, budget=16384)
    # Each changed alone (review I5): bounds and attribution.
    for key, replacement, error in (
        ("subject", "", "invalid_descriptors"),
        ("questions", ["short"], "invalid_descriptors"),
        (
            "principal_id",
            "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "inconsistent_descriptor_attribution",
        ),
        (
            "recorded_at",
            "2026-08-05T10:11:13.000000Z",
            "inconsistent_descriptor_attribution",
        ),
    ):
        changed = json.loads(json.dumps(document))
        entry = changed["descriptors"][0]

        def size(item: object) -> int:
            text = json.dumps(
                item, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            return len(text.encode())

        before = size(entry)
        entry[key] = replacement
        # Keep the byte accounting true, so only the changed field is wrong.
        changed["budget_consumed"] += size(entry) - before
        with pytest.raises(ValueError, match=f"^{error}$"):
            validate_history(changed, budget=10**6)
    assert history.budget_consumed == sum(
        len(
            json.dumps(
                item, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        )
        for key in (
            "facts",
            "corrections",
            "disagreements",
            "resolutions",
            "descriptors",
        )
        for item in cast(list[object], document[key])
    )

    outsider = _outsider_actor()
    _insert_principal(tmp_path, outsider.principal_id, label="outsider")
    _insert_credential(tmp_path, outsider.credential_id, outsider.principal_id)
    refused = _memory(tmp_path, now=later).history(
        outsider, memory.History(_SCOPE, oven), correlation_id=_CORRELATION_ID
    )
    assert isinstance(refused, Rejected)

    recalled = _memory(tmp_path, now=later).recall(
        _agent_actor(),
        memory.Recall(
            _SCOPE,
            "quartz oven kiln",
            trust_filters=frozenset({TrustClass.CANDIDATE}),
            relevant_only=False,
        ),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(recalled, memory.RecallResult)
    assert {hit.fact.fact_id for hit in recalled.hits} == {oven, kiln}
    page = _page(
        tmp_path,
        RecallPage(
            _SCOPE, "quartz oven kiln", trust_filters=frozenset({TrustClass.CANDIDATE})
        ),
        now=later,
    )
    assert {hit.memory.fact.fact_id for hit in page.hits} == {oven, kiln}
    suggested = _memory(tmp_path, now=later).suggest(
        _agent_actor(),
        Suggest(_SCOPE, observation="quartz oven kiln"),
        correlation_id=_CORRELATION_ID,
    )
    assert not isinstance(suggested, Rejected)
    assert {fact.fact.fact_id for item in suggested.items for fact in item.facts} & {
        oven,
        kiln,
    }
    for disclosed in (recalled, page, suggested):
        packet = json.dumps(memory_value(disclosed))
        for text in (_SUBJECT, _QUESTION, "PR 9104", "v0.12.0", "the kiln's location"):
            assert text not in packet
    assert _verify(catalogue, tmp_path) is not None


def test_a_history_without_descriptors_is_unchanged(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    result = _remember(tmp_path, ("plain body",), ())
    assert isinstance(result, Committed)
    (fact,) = result.value.fact_ids
    history = _memory(tmp_path, now=_NOW + timedelta(seconds=1)).history(
        _agent_actor(), memory.History(_SCOPE, fact), correlation_id=_CORRELATION_ID
    )
    assert isinstance(history, memory.MemoryHistory)
    document = memory_value(history)
    assert isinstance(document, dict) and "descriptors" not in document
    assert "descriptors" not in history_result(history).model_dump()


# --- idempotency -------------------------------------------------------------------


def test_a_replay_returns_the_same_receipt_and_a_changed_descriptor_conflicts(
    catalogue: Catalogue, tmp_path: Path
) -> None:

    _seed(tmp_path)
    no_questions = Descriptors(subject=_SUBJECT)
    first = _remember(tmp_path, ("body",), (no_questions,))
    assert isinstance(first, Committed)
    again = _remember(tmp_path, ("body",), (no_questions,))
    assert isinstance(again, Replayed)
    assert again.value == first.value
    assert remember_result(again.value) == remember_result(first.value)
    assert len(_stored(tmp_path, catalogue)) == 1
    for changed in (
        (Descriptors(subject="another subject"),),
        (Descriptors(_SUBJECT, (_QUESTION,)),),
        (),
    ):
        conflict = _remember(tmp_path, ("body",), changed)
        assert isinstance(conflict, Rejected)
        assert conflict.failure.code is FailureCode.IDEMPOTENCY_CONFLICT
    assert len(_stored(tmp_path, catalogue)) == 1


# --- review round 1: digests, boundaries, advice, binding, suggest -----------


def test_the_plain_digest_is_the_documented_canonical_command() -> None:
    """The plain digest pinned independently of the implementation: the
    SHA-256 of the canonical command document as it stood before S2."""
    import hashlib

    literal = (
        '{"classification":"internal","command":"ingest","facts":[{"body":"body",'
        '"valid_from":null,"valid_to":null}],"metadata":null,"observed_at":null,'
        '"payload_sha256":null,"requested_trust":"candidate","schema":'
        '"cairn.authority/v1","scope":{"realm":"acme","segments":[{"id":"job-1",'
        '"kind":"job"}]},"source_type":"agent-claim"}'
    )
    expected = hashlib.sha256(literal.encode()).digest()
    command = _command(("body",))
    assert _ingest_digest(command) == expected
    assert _ingest_digest(command, (), ()) == expected


_E = "é"  # two UTF-8 bytes


@pytest.mark.parametrize(
    ("descriptors", "legal"),
    [
        (Descriptors(subject=_E * 80), True),
        (Descriptors(subject=_E * 80 + "a"), False),
        (Descriptors(questions=(_E * 100,)), True),
        (Descriptors(questions=(_E * 100 + "a",)), False),
        (Descriptors(questions=("a" * 8,)), True),
        (Descriptors(questions=("a" * 7,)), False),
        (Descriptors(identifiers=("ü" * 64,)), True),
        (Descriptors(identifiers=("ü" * 64 + "a",)), False),
        # casefold, not lower: "straße" and "STRASSE" are one question.
        (
            Descriptors(questions=("Is it on the straße?", "IS IT ON THE STRASSE?")),
            False,
        ),
        (Descriptors(questions=("Is it on the straße?", "Is it on the street?")), True),
    ],
)
def test_byte_boundaries_exact_and_one_over(
    descriptors: Descriptors, legal: bool
) -> None:
    from cairn.authority.mutations import descriptor_shape_failure

    assert descriptor_shape_failure(descriptors) is not legal


def _sized(total: int) -> Descriptors:
    """Escaped text (a quote and a backslash take two bytes each in the
    canonical JSON) padded to exactly ``total`` canonical bytes."""
    from cairn.authority.mutations import descriptor_bytes

    identifiers = tuple(f"{n:02}" + "i" * 60 for n in range(16))
    for pad in range(150, 0, -1):
        questions = tuple(
            f'{n} "quoted" \\ question {_E}' + "q" * pad for n in range(5)
        )
        base = Descriptors("s", questions, identifiers)
        missing = total - len(descriptor_bytes(base))
        if 0 <= missing < 150:
            break
    assert 0 <= missing < 150
    result = Descriptors("s" * (1 + missing), questions, identifiers)
    assert len(descriptor_bytes(result)) == total
    return result


def test_the_canonical_2048_byte_bound_exact_and_one_over() -> None:
    from cairn.authority.mutations import descriptor_shape_failure

    assert descriptor_shape_failure(_sized(2048)) is False
    assert descriptor_shape_failure(_sized(2049)) is True


@pytest.mark.parametrize(
    "stored",
    [
        b'{"subject":""}',
        b'{"questions":["short"]}',
        b'{"identifiers":[]}',
        b'{"identifiers":["tab\\there"]}',
        b'{"questions":1}',
        b'{"questions":[]}',
        b'{"subject":null}',
        b'{"questions":["Where is it now?","WHERE IS IT NOW?"]}',
        b'{"subject":"' + b"s" * 161 + b'"}',
        b'{"subject": "spaced"}',
        b'{"subject":"x","other":"y"}',
        b"[]",
        b"{}",
        b"\xff",
    ],
)
def test_the_verifier_rule_refuses_every_value_the_writer_would(stored: bytes) -> None:
    from cairn.catalogue.descriptors import parse_stored

    assert parse_stored(stored) is None


def test_a_remember_with_questions_everywhere_is_advised_empty(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    result = _remember(tmp_path, ("body",), (_DESCRIBED,))

    assert isinstance(result, Committed)
    assert isinstance(result.value, SupersedingIngested)
    assert result.value.advice == ()
    assert remember_result(result.value).model_dump()["advice"] == []
    (stored,) = _rows(tmp_path, "SELECT result_bytes FROM idempotency_records")
    document = json.loads(cast(bytes, stored[0]))["result"]
    assert document["advice"] == []
    # Custody evidence, not part of the public receipt.
    (fact,) = result.value.fact_ids
    assert [entry["fact_id"] for entry in document["descriptor_sha256"]] == [str(fact)]
    assert "descriptor_sha256" not in remember_result(result.value).model_dump()
    again = _remember(tmp_path, ("body",), (_DESCRIBED,))
    assert isinstance(again, Replayed) and again.value == result.value


class _RolledBack(Exception):
    pass


def test_the_descriptor_tables_refuse_update_delete_and_truncate(
    catalogue: Catalogue, tmp_path: Path
) -> None:

    from test_retrieval import _seed_agent, _seed_catalogue

    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path, segments=())
    assert isinstance(_remember(tmp_path, ("body",), (_DESCRIBED,)), Committed)
    name = catalogue.name_of(tmp_path)
    assert name is not None
    from test_retrieval import _AGENT_ID

    seed = (
        "INSERT INTO fact_derived_descriptors (fact_id, recipe, principal_id, "
        "descriptor, recorded_at) SELECT fact_id, ?, ?, ?, recorded_at "
        "FROM fact_descriptors"
    )
    for statement in (
        "UPDATE fact_descriptors SET recorded_at = recorded_at",
        "DELETE FROM fact_descriptors",
        "TRUNCATE fact_descriptors",
        "UPDATE fact_derived_descriptors SET recipe = recipe",
        "DELETE FROM fact_derived_descriptors",
        "TRUNCATE fact_derived_descriptors",
    ):
        # As the schema's owner with every trigger in force (the data
        # block's trial), on a seeded derived row, then rolled back.
        with pytest.raises(_RolledBack):
            with catalogue.tamper(name, "data") as connection:
                connection.execute(
                    seed, ("recipe/v1", str(_AGENT_ID), b'{"subject":"x"}')
                )
                assert connection.refusals[-1] == ""
                assert (
                    len(
                        connection.execute(
                            "SELECT fact_id FROM fact_derived_descriptors"
                        ).rows
                    )
                    == 1
                )
                connection.execute(statement)
                assert connection.refusals[-1] == "refused:23Q01", statement
                raise _RolledBack
    assert len(_stored(tmp_path, catalogue)) == 1


@pytest.mark.parametrize(
    "tampering",
    [
        "derived-row",
        "row-without-evidence",
        "malformed-row",
        "evidence-without-row",
        "different-bytes",
    ],
)
def test_the_verifier_binds_rows_to_their_ingest_and_keeps_derived_empty(
    catalogue: Catalogue, tmp_path: Path, tampering: str
) -> None:

    from test_retrieval import _AGENT_ID, _seed_agent, _seed_catalogue

    from cairn.catalogue.verification import VerificationError

    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path, segments=())
    plain = _remember(tmp_path, ("an older fact",), ())
    assert isinstance(plain, Committed)
    (old,) = plain.value.fact_ids
    described = _remember(
        tmp_path, ("a described fact",), (_DESCRIBED,), key=UUID(int=_KEY.int + 1)
    )
    assert isinstance(described, Committed)
    (new,) = described.value.fact_ids
    assert _verify(catalogue, tmp_path) is not None
    (recorded,) = _rows(
        tmp_path, f"SELECT recorded_at FROM facts WHERE fact_id = '{old}'"
    )
    name = catalogue.name_of(tmp_path)
    assert name is not None
    mode: Literal["ordinary", "data"] = (
        "ordinary" if tampering == "row-without-evidence" else "data"
    )
    expected = {
        "derived-row": "custody_value_invalid",
        "row-without-evidence": "custody_reference_invalid",
        "malformed-row": "custody_value_invalid",
        "evidence-without-row": "custody_reference_invalid",
        # Canonical and legal, but not the bytes the ingest recorded.
        "different-bytes": "custody_reference_invalid",
    }[tampering]
    with catalogue.tamper(name, mode) as connection:
        if tampering == "derived-row":
            # The owner may insert; this refused no-op makes the block a
            # data block's, as the tamper rules require.
            connection.execute("UPDATE fact_descriptors SET recorded_at = recorded_at")
            connection.execute(
                "INSERT INTO fact_derived_descriptors (fact_id, recipe, principal_id, "
                "descriptor, recorded_at) VALUES (?, ?, ?, ?, ?)",
                (
                    str(old),
                    "recipe/v1",
                    str(_AGENT_ID),
                    b'{"subject":"x"}',
                    recorded[0],
                ),
            )
        elif tampering == "row-without-evidence":
            connection.execute(
                "INSERT INTO fact_descriptors (fact_id, descriptor, recorded_at) "
                "VALUES (?, ?, ?)",
                (str(old), b'{"subject":"a hand-written key"}', recorded[0]),
            )
        elif tampering == "malformed-row":
            connection.execute("DELETE FROM fact_descriptors")
            connection.execute(
                "INSERT INTO fact_descriptors (fact_id, descriptor, recorded_at) "
                "SELECT fact_id, ?, recorded_at FROM facts WHERE fact_id = ?",
                (b'{"questions":1}', str(new)),
            )
        elif tampering == "different-bytes":
            connection.execute("DELETE FROM fact_descriptors")
            connection.execute(
                "INSERT INTO fact_descriptors (fact_id, descriptor, recorded_at) "
                "SELECT fact_id, ?, recorded_at FROM facts WHERE fact_id = ?",
                (b'{"subject":"another legal subject"}', str(new)),
            )
        else:
            connection.execute("DELETE FROM fact_descriptors")
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, tmp_path)
    assert caught.value.code == expected


def test_fact_id_suggest_is_unchanged_by_descriptors(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Suggest reads history internally and discards descriptors, so they
    must not spend its budget (review I7): it issues no descriptor query at
    all, and its answer is the same with and without them."""

    def no_descriptor_read(*arguments: object) -> None:
        raise AssertionError("suggest read descriptors")

    monkeypatch.setattr(memory, "_fact_descriptors", no_descriptor_read)
    bodies = ("the quartz oven runs at 450 degrees " + "x" * 3000,)
    answers = []
    for described in (False, True):
        path = tmp_path / str(described)
        path.mkdir()
        _seed(path)
        wide = Descriptors(
            "s" * 160,
            tuple(f"{n} " + "q" * 100 for n in range(5)),
            tuple(f"{n:02}" + "i" * 50 for n in range(16)),
        )
        result = _remember(path, bodies, (wide,) if described else ())
        assert isinstance(result, Committed)
        (fact,) = result.value.fact_ids
        suggested = _memory(path, now=_NOW + timedelta(seconds=1)).suggest(
            _agent_actor(),
            Suggest(_SCOPE, fact_ids=(fact,)),
            correlation_id=_CORRELATION_ID,
        )
        assert not isinstance(suggested, Rejected)
        answers.append(
            (
                suggested.budget_consumed,
                suggested.budget_exhausted,
                len(suggested.items),
            )
        )
    assert answers[0] == answers[1]


def test_a_superseding_and_advised_remember_replays_both(
    catalogue: Catalogue, tmp_path: Path
) -> None:

    from cairn.authority.mutations import Supersede

    _seed(tmp_path)
    first = _remember(tmp_path, ("an old note",), (), key=UUID(int=_KEY.int + 2))
    assert isinstance(first, Committed)
    (old,) = first.value.fact_ids
    supersedes = (Supersede((old,), "Replaced."),)
    saved = _remember(
        tmp_path,
        ("the new note",),
        (Descriptors(subject="the note"),),
        supersedes=supersedes,
    )
    assert isinstance(saved, Committed)
    value = saved.value
    assert isinstance(value, SupersedingIngested)
    (new,) = value.fact_ids
    assert value.supersessions == ((new, (old,)),)
    assert value.advice == ((new, (DESCRIPTORS_ABSENT,)),)
    again = _remember(
        tmp_path,
        ("the new note",),
        (Descriptors(subject="the note"),),
        supersedes=supersedes,
    )
    assert isinstance(again, Replayed) and again.value == value
    wire = remember_result(again.value).model_dump()
    assert wire["supersessions"] and wire["advice"]
    assert _verify(catalogue, tmp_path) is not None


# --- review round 2 -------------------------------------------------------------


def test_a_plain_stored_result_keeps_its_canonical_bytes(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """The stored result's exact bytes, written out from the receipt's own
    identities in the encoding that predates S2; on PostgreSQL the only
    addition is advice."""
    _seed(tmp_path)
    result = _remember(tmp_path, ("body",), ())
    assert isinstance(result, Committed)
    (fact,) = result.value.fact_ids
    receipt = result.mutation_receipt
    advice = f'"advice":[{{"codes":["descriptors_absent"],"fact_id":"{fact}"}}],'
    expected = (
        '{"mutation_receipt":{"command_digest":"'
        + receipt.command_digest.hex()
        + '","mutation_id":"'
        + str(receipt.mutation_id)
        + '"},"result":{'
        + advice
        + '"assertion_id":"'
        + str(result.value.assertion_id)
        + '","evidence_id":null,"fact_ids":["'
        + str(fact)
        + '"]}}'
    ).encode()
    (stored,) = _rows(tmp_path, "SELECT result_bytes FROM idempotency_records")
    assert bytes(cast(bytes, stored[0])) == expected


_MALFORMED = pytest.mark.parametrize(
    "descriptors",
    [
        Descriptors("a legal subject", cast("tuple[str, ...]", None)),
        Descriptors("a legal subject", (), cast("tuple[str, ...]", None)),
        Descriptors("a legal subject", cast("tuple[str, ...]", ["Is it a list?"])),
        Descriptors(cast("str", 1)),
    ],
    ids=["questions-none", "identifiers-none", "questions-list", "subject-int"],
)


@_MALFORMED
def test_the_authority_refuses_a_malformed_internal_value(
    catalogue: Catalogue, tmp_path: Path, descriptors: Descriptors
) -> None:
    """Review D: a caller of the authority that bypasses translation gets
    the same pre-standing refusal, never a crash in screening."""
    _seed(tmp_path)
    facts = _facts(tmp_path)
    result = _remember(tmp_path, ("body",), (descriptors,))
    assert _reason(tmp_path, result) == (
        FailureCode.INVALID_REQUEST,
        "instance",
        "ingest",
        "invalid_descriptors",
    )
    assert _facts(tmp_path) == facts


@_MALFORMED
def test_the_authority_checks_a_descriptors_types_itself(
    monkeypatch: pytest.MonkeyPatch, descriptors: Descriptors
) -> None:
    """The types are the authority's own check, not left to the shared
    rules, which refuse some of these too: here they accept everything."""
    from cairn.authority.mutations import descriptor_shape_failure
    from cairn.catalogue import descriptors as rules

    monkeypatch.setattr(rules, "shape_failure", lambda *_: False)
    assert descriptor_shape_failure(descriptors)
    assert not descriptor_shape_failure(Descriptors("a legal subject"))


@pytest.mark.parametrize(
    "stored",
    [
        {},
        "",
        None,
        [1],
        # Iterated as a list, this object would give the one legal code.
        [{"fact_id": str(_KEY), "codes": {DESCRIPTORS_ABSENT: 1}}],
    ],
)
def test_stored_advice_that_is_not_a_list_is_a_corrupt_result(stored: object) -> None:
    from cairn.authority.mutations import _decode_assertion_ingested
    from cairn.catalogue.transactions import CatalogueTransactionError

    data = json.dumps(
        {
            "mutation_receipt": {"command_digest": "a" * 64, "mutation_id": str(_KEY)},
            "result": {
                "assertion_id": str(_KEY),
                "evidence_id": None,
                "fact_ids": [str(_KEY)],
                "advice": stored,
            },
        }
    ).encode()
    with pytest.raises(CatalogueTransactionError, match="idempotency_result_corrupt"):
        _decode_assertion_ingested(data)


def _rewrite_result(
    catalogue: Catalogue, path: Path, mutation_id: object, change: object
) -> None:
    """Rewrite one stored result and its digest, as a writer who can edit
    the idempotency table could (the stored result is not hash-chained)."""
    import hashlib

    (row,) = _rows(
        path,
        "SELECT result_bytes FROM idempotency_records "
        f"WHERE mutation_id = '{mutation_id}'",
    )
    document = json.loads(cast(bytes, row[0]))
    cast("Callable[[dict[str, object]], None]", change)(document["result"])
    data = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    name = catalogue.name_of(path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "UPDATE idempotency_records SET result_bytes = ?, result_digest = ? "
            "WHERE mutation_id = ?",
            (data, hashlib.sha256(data).digest(), str(mutation_id)),
        )


def test_descriptor_evidence_cannot_be_claimed_by_another_ingest(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """Review A: ingest A's stored result claims a descriptor for fact B,
    which ingest B wrote without one; A's hash-chained event names only A's
    fact, so the claim is refused."""

    from test_retrieval import _seed_agent, _seed_catalogue

    from cairn.catalogue import descriptors as rules
    from cairn.catalogue.verification import VerificationError

    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path, segments=())
    first = _remember(tmp_path, ("ingest A",), (_DESCRIBED,))
    second = _remember(tmp_path, ("ingest B",), (), key=UUID(int=_KEY.int + 3))
    assert isinstance(first, Committed) and isinstance(second, Committed)
    (fact_b,) = second.value.fact_ids
    forged = b'{"subject":"a key nobody wrote"}'
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "ordinary") as connection:
        connection.execute(
            "INSERT INTO fact_descriptors (fact_id, descriptor, recorded_at) "
            "SELECT fact_id, ?, recorded_at FROM facts WHERE fact_id = ?",
            (forged, str(fact_b)),
        )

    def claim_b(result: dict[str, object]) -> None:
        result["fact_ids"] = sorted([*cast(list[str], result["fact_ids"]), str(fact_b)])
        entries = cast(list[dict[str, str]], result["descriptor_sha256"])
        entries.append({"fact_id": str(fact_b), "sha256": rules.digest(forged)})
        entries.sort(key=lambda entry: entry["fact_id"])

    _rewrite_result(catalogue, tmp_path, first.mutation_receipt.mutation_id, claim_b)
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, tmp_path)
    assert caught.value.code == "idempotency_invalid"


def test_descriptor_evidence_without_a_row_is_refused(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    """A stored descriptor digest requires a descriptor row for its fact."""
    from test_retrieval import _seed_agent, _seed_catalogue

    from cairn.catalogue.verification import VerificationError

    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path, segments=())
    plain = _remember(tmp_path, ("plain",), ())
    assert isinstance(plain, Committed)
    (fact,) = plain.value.fact_ids
    assert _verify(catalogue, tmp_path) is not None

    def claim(result: dict[str, object]) -> None:
        result["descriptor_sha256"] = [{"fact_id": str(fact), "sha256": "0" * 64}]

    _rewrite_result(catalogue, tmp_path, plain.mutation_receipt.mutation_id, claim)
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, tmp_path)
    assert caught.value.code == ("custody_reference_invalid")


@pytest.mark.parametrize("fact", ["described", "plain"])
def test_an_ingest_whose_stored_result_was_deleted_is_refused(
    catalogue: Catalogue, tmp_path: Path, fact: str
) -> None:
    """The stored result is the only evidence that a fact had descriptors, so
    deleting it together with the rows must not pass for an ingest that
    wrote none. A replay has no result of its own and still verifies."""
    from test_retrieval import _seed_agent, _seed_catalogue

    from cairn.catalogue.verification import VerificationError

    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path, segments=())
    descriptors = (_DESCRIBED,) if fact == "described" else ()
    committed = _remember(tmp_path, ("a fact",), descriptors)
    assert isinstance(committed, Committed)
    assert isinstance(_remember(tmp_path, ("a fact",), descriptors), Replayed)
    assert _verify(catalogue, tmp_path) is not None
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "DELETE FROM idempotency_records WHERE mutation_id = ?",
            (str(committed.mutation_receipt.mutation_id),),
        )
        if fact == "described":
            connection.execute("DELETE FROM fact_descriptors")
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, tmp_path)
    assert caught.value.code == "idempotency_invalid"


@pytest.mark.parametrize("row", ["kept", "deleted"])
@pytest.mark.parametrize("operation", ["promote", "invalidate", "session-commit"])
def test_a_relabelled_result_does_not_skip_its_descriptor_evidence(
    catalogue: Catalogue, tmp_path: Path, operation: str, row: str
) -> None:
    """Only an ingest records descriptor digests, so a result that bears them
    under another label disagrees with its chained event. With the label
    deciding whether to look, deleting the row as well left no trace."""
    from test_retrieval import _seed_agent, _seed_catalogue

    from cairn.catalogue.verification import VerificationError

    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path, segments=())
    described = _remember(tmp_path, ("a described fact",), (_DESCRIBED,))
    assert isinstance(described, Committed)
    assert _verify(catalogue, tmp_path) is not None
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "UPDATE idempotency_records SET operation = ? WHERE mutation_id = ?",
            (operation, str(described.mutation_receipt.mutation_id)),
        )
        if row == "deleted":
            connection.execute("DELETE FROM fact_descriptors")
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, tmp_path)
    assert caught.value.code == "idempotency_invalid"


@pytest.mark.parametrize(
    "changes",
    [
        {"chain_kind": ChainKind.INSTANCE},
        {"action_kind": ActionKind.ADMINISTRATION},
        {"action_code": "promote"},
        {"outcome": Outcome.ERROR},
        {"reason_code": "idempotent_replay"},
        {"affected_assertion_ids": (UUID(int=1),)},
        {"affected_fact_ids": (UUID(int=1),)},
    ],
    ids=lambda changes: next(iter(changes)),
)
def test_descriptor_evidence_must_agree_with_its_chained_ingest(
    catalogue: Catalogue, tmp_path: Path, changes: dict[str, object]
) -> None:
    from types import SimpleNamespace

    from test_retrieval import _seed_agent, _seed_catalogue

    from cairn.catalogue.verification import (
        VerificationError,
        _collect_descriptor_evidence,
    )

    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path, segments=())
    described = _remember(tmp_path, ("a described fact",), (_DESCRIBED,))
    assert isinstance(described, Committed)
    ((data, schema, raw),) = _rows(
        tmp_path,
        "SELECT i.result_bytes, i.result_schema, e.canonical_event "
        "FROM idempotency_records i "
        "JOIN audit_events e ON e.event_id = i.original_event_id",
    )
    result = json.loads(cast(bytes, data))["result"]
    draft = parse_canonical_audit_bytes(cast(bytes, raw)).draft
    fields = {name: getattr(draft, name) for name in draft.__dataclass_fields__}

    def collect(schema: object, **changed: object) -> dict[str, str]:
        evidence: dict[str, str] = {}
        event = SimpleNamespace(draft=SimpleNamespace(**{**fields, **changed}))
        _collect_descriptor_evidence(result, schema, event, evidence)  # type: ignore[arg-type]
        return evidence

    assert list(collect(schema)) == [str(described.value.fact_ids[0])]
    with pytest.raises(VerificationError, match="idempotency_invalid"):
        collect(schema, **changes)
    with pytest.raises(VerificationError, match="idempotency_invalid"):
        collect("cairn.authority.promotion/v1")


def test_an_oversized_timestamp_is_refused_before_any_descriptor_bytes(
    catalogue: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review B: the metadata page compares the row's timestamp with the
    fact's in SQL and returns a flag, so a megabyte of timestamp is never
    transferred, and the whole page is judged before any range is fetched:
    the corrupt row sorts after a valid one, whose bytes stay unread too."""

    from test_retrieval import _seed_agent, _seed_catalogue

    from cairn.catalogue import verification
    from cairn.catalogue.verification import VerificationError

    _seed_catalogue(tmp_path, catalogue=catalogue)
    _seed_agent(tmp_path, segments=())
    saved = _remember(tmp_path, ("one", "two"), (_DESCRIBED, _DESCRIBED))
    assert isinstance(saved, Committed)
    valid, corrupt = sorted(map(str, saved.value.fact_ids))
    name = catalogue.name_of(tmp_path)
    assert name is not None
    with catalogue.tamper(name, "data") as connection:
        connection.execute(
            "UPDATE fact_descriptors SET recorded_at = ? WHERE fact_id = ?",
            ("9" * (1 << 20), corrupt),
        )
    pages: list[list[object]] = []
    original = verification._descriptor_page

    def page(connection: object, after: object) -> list[object]:
        rows = original(connection, after)  # type: ignore[arg-type]
        pages.append(rows)
        return rows

    def no_range(*arguments: object) -> None:
        raise AssertionError("descriptor bytes fetched")

    monkeypatch.setattr(verification, "_descriptor_page", page)
    monkeypatch.setattr(verification, "_descriptor_range", no_range)
    with pytest.raises(VerificationError) as caught:
        _verify(catalogue, tmp_path)
    assert caught.value.code == "custody_reference_invalid"
    (page_rows,) = pages
    rows = [cast("tuple[object, ...]", row) for row in page_rows]
    assert all(len(repr(value)) < 64 for row in rows for value in row)
    assert [(row[0], row[2]) for row in rows] == [(valid, 1), (corrupt, 0)]


def test_both_contracts_publish_advice_as_an_optional_non_null_array() -> None:
    """Review C: omission and [] are the two wire forms; null is neither.
    The request's descriptor fields, and history's subject, are nullable on
    purpose (null means "not given"); history's descriptors list is not."""
    from cairn.transports.memory.contracts import openapi_document

    def plain(schema: dict[str, object]) -> dict[str, object]:
        return {k: v for k, v in schema.items() if k != "description"}

    root = Path(__file__).resolve().parents[2]
    openapi = json.loads((root / "contracts/cairn-memory-openapi-v2.json").read_text())
    assert openapi == openapi_document()
    schemas = openapi["components"]["schemas"]
    assert plain(schemas["RememberResult"]["properties"]["advice"]) == {
        "items": {"$ref": "#/components/schemas/AdviceBody"},
        "title": "Advice",
        "type": "array",
    }
    assert "advice" not in schemas["RememberResult"]["required"]
    assert plain(schemas["HistoryBody"]["properties"]["descriptors"]) == {
        "items": {"$ref": "#/components/schemas/DescriptorsBody"},
        "title": "Descriptors",
        "type": "array",
    }
    assert plain(schemas["DescriptorsBody"]["properties"]["subject"]) == {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "title": "Subject",
    }
    for field in ("subject", "questions", "identifiers"):
        branches = schemas["RememberFactBody"]["properties"][field]["anyOf"]
        assert {"type": "null"} in branches
    tools = json.loads((root / "contracts/cairn-memory-mcp-tools-v2.json").read_text())
    (remember,) = [tool for tool in tools["tools"] if tool["name"] == "remember"]
    result = remember["outputSchema"]["$defs"]["RememberResult"]
    assert "advice" not in result["required"]
    assert plain(result["properties"]["advice"]) == {
        "items": {"$ref": "#/$defs/AdviceBody"},
        "title": "Advice",
        "type": "array",
    }
