"""Strict validation for decoded memory/v2 success documents."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from typing import cast
from uuid import RFC_4122, UUID

from cairn.authority.credentials import CLEARANCE_ORDER
from cairn.authority.custody import SourceType
from cairn.authority.memory_types import (
    BODY_MAX_BYTES,
    MAX_FACT_SUPERSEDES,
    MAX_OMITTED_FOLDED,
)
from cairn.catalogue import descriptors as descriptor_rules
from cairn.catalogue.audit import (
    AuditValueError,
    Classification,
    Scope,
    ScopeSegment,
    TrustClass,
)
from cairn.catalogue.errors import CatalogueStorageError
from cairn.catalogue.timestamps import parse_timestamp

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_FACT_FIELDS = frozenset(
    {
        "assertion_id",
        "body",
        "classification",
        "derived_from",
        "disagreement_context_incomplete",
        "evidence_id",
        "fact_id",
        "has_disagreement",
        "invalidated_at",
        "promoted_by",
        "recorded_at",
        "relevance_score",
        "scope",
        "source_principal_id",
        "source_type",
        "trust",
        "valid_from",
        "valid_to",
    }
)
_DISAGREEMENT_FIELDS = frozenset(
    {
        "classification",
        "left_fact_id",
        "principal_id",
        "reason",
        "recorded_at",
        "relationship_id",
        "right_fact_id",
        "scope",
    }
)
_RESOLUTION_FIELDS = frozenset(
    {
        "classification",
        "disagreement_id",
        "evidence_id",
        "principal_id",
        "reason",
        "recorded_at",
        "relationship_id",
        "scope",
        "selected_fact_id",
    }
)
_RECALL_FIELDS = frozenset(
    {
        "budget_consumed",
        "budget_exhausted",
        "disagreements",
        "hits",
        "policy",
        "resolutions",
        "semantic_degraded",
    }
)

_PAGED_FACT_FIELDS = _FACT_FIELDS | frozenset(
    {"observed_at", "source_time_status", "ordering_time_basis", "source_evidence_id"}
)
_PAGE_FIELDS = _RECALL_FIELDS | frozenset(
    {
        "ordering",
        "snapshot_created_at",
        "snapshot_expires_at",
        "next_cursor",
        "facts_remaining",
        "context_incomplete",
        "selection_complete",
    }
)
_ORDERING_FIELDS = frozenset({"order", "time_basis", "policy"})
_EXCERPT_FIELDS = frozenset({"text", "start", "end"})
_HISTORY_FIELDS = frozenset(
    {
        "facts",
        "corrections",
        "disagreements",
        "resolutions",
        "budget_consumed",
        "budget_exhausted",
    }
)
_CORRECTION_FIELDS = frozenset(
    {"fact_id", "superseded_by", "principal_id", "reason", "invalidated_at"}
)
_DESCRIPTOR_FIELDS = frozenset(
    {
        "fact_id",
        "principal_id",
        "subject",
        "questions",
        "identifiers",
        "recorded_at",
    }
)
# Recall-page vocabulary, shared with the client methods and the CLI.
ORDERS = frozenset({"relevance", "newest", "oldest"})
TIME_BASES = frozenset({"source", "recorded"})
CURSOR = re.compile(r"[A-Za-z0-9_-]{43}\Z")


def _canonical_size(value: object) -> int:
    return len(
        json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    )


def _object(value: object, fields: frozenset[str]) -> dict[str, object]:
    if type(value) is not dict:
        raise ValueError("not_object")
    result = cast(dict[str, object], value)
    if frozenset(result) != fields:
        raise ValueError("object_fields")
    return result


def _fact_object(
    value: object,
    fields: frozenset[str],
    max_hit_bytes: int | None = None,
    *,
    flagged: bool = False,
) -> dict[str, object]:
    """A disclosed fact: exactly ``fields``, and ``supersedes`` only when the
    fact replaced others (a server older than the field never sends it).

    With ``max_hit_bytes``, which only a recall that sent it passes, a body
    longer than the cap may instead arrive as ``excerpt`` and ``body_bytes``.
    With ``flagged``, which only recall passes, ``superseded_by`` may mark a
    predecessor shown in history intent.
    """
    if type(value) is not dict:
        raise ValueError("not_object")
    result = cast(dict[str, object], value)
    if max_hit_bytes is not None and "excerpt" in result:
        fields = (fields - {"body"}) | {"excerpt", "body_bytes"}
        _excerpt(result, max_hit_bytes)
    optional = {"supersedes", "superseded_by"} if flagged else {"supersedes"}
    if frozenset(result) - optional != fields:
        raise ValueError("object_fields")
    if "supersedes" in result:
        identities = [_uuid(item) for item in _list(result["supersedes"])]
        if (
            not 1 <= len(identities) <= MAX_FACT_SUPERSEDES
            or len(set(identities)) != len(identities)
            or result["fact_id"] in identities
        ):
            raise ValueError("invalid_supersedes")
    return result


def _excerpt(fact: dict[str, object], max_hit_bytes: int) -> None:
    """An excerpt is whole UTF-8 text of at most the cap, inside the body."""
    excerpt = _object(fact["excerpt"], _EXCERPT_FIELDS)
    total, start, end = fact.get("body_bytes"), excerpt["start"], excerpt["end"]
    text = _text(excerpt["text"])
    assert text is not None
    if (
        type(total) is not int
        or type(start) is not int
        or type(end) is not int
        or not max_hit_bytes < total <= BODY_MAX_BYTES
        or not 0 <= start < end <= total
        or end - start > max_hit_bytes
        or len(text.encode("utf-8")) != end - start
    ):
        raise ValueError("invalid_excerpt")


_OMITTED_FIELDS = frozenset({"not_returned", "budget_skipped", "skipped_higher_ranked"})
_OMITTED_SELECTION = frozenset({"folded", "subject_capped", "best_skipped_score"})
# From v3.2.0, on a fused packet and only when some were; absent means none.
_OMITTED_EXCERPT = frozenset({"excerpt_skipped"})
# From v3.3.0, on a fused packet and only when some were; absent means none.
_OMITTED_UNREADABLE = frozenset({"unreadable"})


def _omitted(
    value: object,
    *,
    returned: int,
    exhausted: bool,
    hit_ids: frozenset[str],
    selection: bool,
    capped_hits: bool = False,
    lowest: float | None = None,
) -> None:
    """What the server's budget loop can produce: skips are a subset of
    the eligible facts not returned; a skip sets budget_exhausted; a skipped
    higher-ranked fact needs a skip and a returned hit below it. ``returned``
    counts eligible hits only: a predecessor shown in history intent is not
    an eligible fact.

    Public recall has no other cause of exhaustion but relationship context
    cut to fit, and context exists only for returned hits: with no hit,
    budget_exhausted true needs a skip.

    With ``selection`` (a fused packet) ``folded``, ``subject_capped`` and
    ``best_skipped_score`` are required, and without it (a legacy packet)
    refused. Folded facts are distinct, are not hits, and are counted in
    ``not_returned`` apart from the budget skips. ``subject_capped`` is 0:
    this server assigns no subjects, so its subject cap never moves a fact.
    ``excerpt_skipped``, absent when there are none, counts further facts not returned, needs
    a request that sent ``max_hit_bytes`` (``capped_hits``) and does not exhaust the budget.
    ``best_skipped_score`` is null exactly when nothing was skipped, else a
    score in [0, 1]. Displayed scores never rise down the ranking and a
    predecessor shows its successor's score, so with a hit and no
    higher-ranked skip it is at most ``lowest``, the lowest score among the
    hits (None when there is no hit)."""
    fields = _OMITTED_FIELDS
    if selection:
        fields |= _OMITTED_SELECTION
        if type(value) is dict and "excerpt_skipped" in value:
            fields |= _OMITTED_EXCERPT
        if type(value) is dict and "unreadable" in value:
            fields |= _OMITTED_UNREADABLE
    omitted = _object(value, fields)
    # Facts whose stored body is damaged: tied to no other count.
    damaged = omitted.get("unreadable", 1)
    if type(damaged) is not int or damaged < 1:
        raise ValueError("invalid_omitted")
    not_returned = omitted["not_returned"]
    skipped = omitted["budget_skipped"]
    higher = omitted["skipped_higher_ranked"]
    unsearched = omitted.get("excerpt_skipped", 0)
    if (
        type(not_returned) is not int
        or type(skipped) is not int
        or type(higher) is not bool
        or type(unsearched) is not int
        or skipped < 0
        or unsearched < 0
        or (unsearched > 0 and not capped_hits)
        or skipped + unsearched > not_returned
        or (skipped > 0 and not exhausted)
        or (exhausted and returned == 0 and skipped == 0)
        or (higher and (skipped + unsearched == 0 or returned == 0))
    ):
        raise ValueError("invalid_omitted")
    if selection:
        folded = [_uuid(item) for item in _list(omitted["folded"])]
        capped = omitted["subject_capped"]
        if (
            len(folded) > MAX_OMITTED_FOLDED
            or len(set(folded)) != len(folded)
            or not hit_ids.isdisjoint(folded)
            or len(folded) + skipped + unsearched > not_returned
            or (folded and not hit_ids)
            or type(capped) is not int
            or capped != 0
        ):
            raise ValueError("invalid_omitted")
        best = omitted["best_skipped_score"]
        if best is None:
            if skipped + unsearched > 0:
                raise ValueError("invalid_omitted")
            return
        if type(best) not in {int, float}:
            raise ValueError("invalid_omitted")
        try:
            number = float(cast(int | float, best))
        except OverflowError:
            raise ValueError("invalid_omitted") from None
        if (
            skipped + unsearched == 0
            or not 0 <= number <= 1
            or (not higher and lowest is not None and number > lowest)
        ):
            raise ValueError("invalid_omitted")


_PREDECESSOR_HITS = 3
_NO_PREDECESSOR_INTENTS = frozenset({"current", "lookup"})


def _fused_hits(hits: list[object], *, intent: str | None) -> int:
    """A fused packet's hits: every ``relevance_score`` in [0, 1] and never
    higher than the hit above it. A hit with ``superseded_by`` is an
    invalidated fact that directly follows its successor or another
    predecessor of the same successor, shows the successor's score, and
    names one of the first three unflagged hits, whose ``supersedes`` must
    name it unless that list holds 16 ids (it may then be truncated); with
    an explicit ``current`` or ``lookup`` intent there is none. At most 16
    follow one successor, newest first and, on equal ``recorded_at``, by
    fact id ascending. Returns the unflagged (eligible) hits."""
    eligible = 0
    successor: tuple[str, object, list[object]] | None = None
    # The successor's predecessors so far, and the last one's order key.
    group = 0
    last: tuple[datetime, str] | None = None
    above: float | None = None
    for raw in hits:
        hit = cast(dict[str, object], raw)
        score = float(cast(int | float, hit["relevance_score"]))
        if score > 1 or (above is not None and score > above):
            raise ValueError("invalid_relevance_score")
        above = score
        if "superseded_by" in hit:
            named = _uuid(hit["superseded_by"])
            # The timestamp validator accepts either separator case, so
            # compare instants; ids are canonical lower case, so text order
            # is id order.
            key = (
                parse_timestamp(cast(str, hit["recorded_at"])),
                cast(str, hit["fact_id"]),
            )
            group += 1
            if (
                intent in _NO_PREDECESSOR_INTENTS
                or successor is None
                or named != successor[0]
                or hit["relevance_score"] != successor[1]
                or hit["invalidated_at"] is None
                or (
                    len(successor[2]) < MAX_FACT_SUPERSEDES
                    and hit["fact_id"] not in successor[2]
                )
                or group > MAX_FACT_SUPERSEDES
                or (
                    last is not None
                    and (key[0] > last[0] or (key[0] == last[0] and key[1] < last[1]))
                )
            ):
                raise ValueError("invalid_superseded_by")
            last = key
        else:
            group = 0
            last = None
            eligible += 1
            successor = (
                (
                    cast(str, hit["fact_id"]),
                    hit["relevance_score"],
                    _list(hit.get("supersedes", [])),
                )
                if eligible <= _PREDECESSOR_HITS
                else None
            )
    return eligible


def _fused(policy: object) -> bool:
    """The fused/v1 and fused/v2 families; every other policy is a legacy
    one."""
    return type(policy) is str and policy.startswith(("fused/v1", "fused/v2"))


def _list(value: object) -> list[object]:
    if type(value) is not list:
        raise ValueError("not_list")
    return cast(list[object], value)


def _text(value: object, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if type(value) is not str:
        raise ValueError("not_text")
    text = value
    text.encode("utf-8")
    return text


def _uuid(value: object, *, nullable: bool = False) -> str | None:
    text = _text(value, nullable=nullable)
    if text is None:
        return None
    try:
        parsed = UUID(text)
    except ValueError:
        raise ValueError("invalid_uuid") from None
    if parsed.version != 4 or parsed.variant != RFC_4122 or str(parsed) != text:
        raise ValueError("invalid_uuid")
    return text


def _timestamp(value: object, *, nullable: bool = False) -> str | None:
    text = _text(value, nullable=nullable)
    if text is None:
        return None
    if len(text) != 27 or not text.endswith("Z"):
        raise ValueError("invalid_timestamp")
    try:
        parse_timestamp(text)
    except CatalogueStorageError:
        raise ValueError("invalid_timestamp") from None
    return text


def _scope(value: object) -> None:
    document = _object(value, frozenset({"realm", "segments"}))
    realm = _text(document["realm"])
    segments: list[ScopeSegment] = []
    for raw in _list(document["segments"]):
        segment = _object(raw, frozenset({"identifier", "kind"}))
        kind = _text(segment["kind"])
        identifier = _text(segment["identifier"])
        assert kind is not None and identifier is not None
        segments.append(ScopeSegment(kind, identifier))
    assert realm is not None
    try:
        Scope(realm, tuple(segments))
    except AuditValueError:
        raise ValueError("invalid_scope") from None


def _member(value: object, members: type[Classification] | type[TrustClass]) -> str:
    text = _text(value)
    assert text is not None
    try:
        members(text)
    except ValueError:
        raise ValueError("invalid_vocabulary") from None
    return text


def _source_type(value: object) -> str | None:
    text = _text(value, nullable=True)
    if text is None:
        return None
    try:
        SourceType(text)
    except ValueError:
        raise ValueError("invalid_source_type") from None
    return text


def _fact(
    value: object,
    fields: frozenset[str] = _FACT_FIELDS,
    max_hit_bytes: int | None = None,
    *,
    flagged: bool = False,
) -> tuple[str, bool, bool]:
    fact = _fact_object(value, fields, max_hit_bytes, flagged=flagged)
    identity = _uuid(fact["fact_id"])
    assert identity is not None
    if "body" in fact:
        body = _text(fact["body"])
        assert body is not None
        # A capped request gets every longer body as an excerpt.
        if max_hit_bytes is not None and len(body.encode("utf-8")) > max_hit_bytes:
            raise ValueError("body_over_cap")
    _scope(fact["scope"])
    _member(fact["classification"], Classification)
    _member(fact["trust"], TrustClass)

    assertion = _uuid(fact["assertion_id"], nullable=True)
    promoted = tuple(
        _uuid(fact[field], nullable=True)
        for field in ("derived_from", "promoted_by", "evidence_id")
    )
    if assertion is not None and any(item is not None for item in promoted):
        raise ValueError("mixed_provenance")
    if (
        assertion is None
        and any(item is not None for item in promoted)
        and any(item is None for item in promoted)
    ):
        raise ValueError("partial_provenance")

    _timestamp(fact["valid_from"], nullable=True)
    _timestamp(fact["valid_to"], nullable=True)
    _timestamp(fact["recorded_at"])
    _timestamp(fact["invalidated_at"], nullable=True)
    principal = _uuid(fact["source_principal_id"], nullable=True)
    source_type = _source_type(fact["source_type"])
    if (principal is None) != (source_type is None):
        raise ValueError("partial_source")

    score = fact["relevance_score"]
    if type(score) not in {int, float}:
        raise ValueError("invalid_relevance_score")
    try:
        number = float(cast(int | float, score))
    except OverflowError:
        raise ValueError("invalid_relevance_score") from None
    if not math.isfinite(number) or number < 0:
        raise ValueError("invalid_relevance_score")
    has_disagreement = fact["has_disagreement"]
    context_incomplete = fact["disagreement_context_incomplete"]
    if type(has_disagreement) is not bool or type(context_incomplete) is not bool:
        raise ValueError("invalid_disagreement_flags")
    if context_incomplete and not has_disagreement:
        raise ValueError("invalid_disagreement_flags")
    return identity, has_disagreement, context_incomplete


def _disagreement(value: object) -> tuple[str, str, str]:
    link = _object(value, _DISAGREEMENT_FIELDS)
    identity = _uuid(link["relationship_id"])
    left = _uuid(link["left_fact_id"])
    right = _uuid(link["right_fact_id"])
    _scope(link["scope"])
    _member(link["classification"], Classification)
    _uuid(link["principal_id"])
    _text(link["reason"])
    _timestamp(link["recorded_at"])
    assert identity is not None and left is not None and right is not None
    if left == right:
        raise ValueError("self_disagreement")
    return identity, left, right


def _resolution(value: object) -> tuple[str, str, str | None]:
    resolution = _object(value, _RESOLUTION_FIELDS)
    identity = _uuid(resolution["relationship_id"])
    disagreement = _uuid(resolution["disagreement_id"])
    selected = _uuid(resolution["selected_fact_id"], nullable=True)
    _uuid(resolution["evidence_id"])
    _scope(resolution["scope"])
    _member(resolution["classification"], Classification)
    _uuid(resolution["principal_id"])
    _text(resolution["reason"])
    _timestamp(resolution["recorded_at"])
    assert identity is not None and disagreement is not None
    return identity, disagreement, selected


def validate_recall(
    value: object,
    *,
    budget: int,
    max_hit_bytes: int | None = None,
    intent: str | None = None,
    detail: str | None = None,
) -> dict[str, object]:
    """Validate the complete current recall packet without discarding fields.

    A packet whose policy is of the fused family must carry ``omitted``
    with all its keys (``excerpt_skipped`` is absent when there are none) and meets ``_fused_hits``; ``intent`` is the one the request
    sent, if any. A legacy packet keeps the legacy rules: ``omitted``
    is checked when present and accepted when absent, from a server older
    than the field, and neither ``superseded_by`` nor ``omitted``'s
    ``folded``, ``subject_capped``, ``best_skipped_score`` and
    ``excerpt_skipped`` may appear. Excerpts are accepted only when the request sent ``max_hit_bytes``.
    A request that sent ``detail`` "brief" gets brief hits and no other,
    always from a server of the fused family.
    """
    fused = type(value) is dict and _fused(value.get("policy"))
    reported = type(value) is dict and "omitted" in value
    if (fused or detail is not None) and not reported:
        raise ValueError("invalid_omitted")
    # ``intent`` (how the server read the query) is checked when present and
    # accepted when absent, from a server older than the field.
    read = type(value) is dict and "intent" in value
    fields = _RECALL_FIELDS | {"omitted"} if reported else _RECALL_FIELDS
    document = _object(value, fields | {"intent"} if read else fields)
    if read and (
        document["intent"] not in ("current", "history", "lookup")
        or (intent is not None and document["intent"] != intent)
    ):
        raise ValueError("invalid_intent")
    if detail is not None:
        if not fused:
            raise ValueError("invalid_policy")
        returned, identities = _brief_packet(
            document, budget=budget, max_hit_bytes=max_hit_bytes, intent=intent
        )
        _omitted(
            document["omitted"],
            returned=returned,
            exhausted=document["budget_exhausted"] is True,
            hit_ids=identities,
            selection=True,
            capped_hits=max_hit_bytes is not None,
            lowest=None,
        )
        return document
    _validate_packet(
        document,
        budget=budget,
        fact_fields=_FACT_FIELDS,
        max_hit_bytes=max_hit_bytes,
        flagged=fused,
    )
    hits = _list(document["hits"])
    returned = _fused_hits(hits, intent=intent) if fused else len(hits)
    if reported:
        # Every hit's score is a finite number by now (``_fact``).
        scores = [
            float(cast(int | float, cast(dict[str, object], hit)["relevance_score"]))
            for hit in hits
        ]
        _omitted(
            document["omitted"],
            returned=returned,
            exhausted=document["budget_exhausted"] is True,
            hit_ids=frozenset(
                cast(str, cast(dict[str, object], hit)["fact_id"]) for hit in hits
            ),
            selection=fused,
            capped_hits=max_hit_bytes is not None,
            lowest=min(scores, default=None),
        )
    return document


_BRIEF_MARKERS = frozenset(
    {
        "classification",
        "has_disagreement",
        "superseded_by",
        "valid_from",
        "valid_to",
        "invalidated_at",
    }
)


def _brief_packet(
    document: dict[str, object],
    *,
    budget: int,
    max_hit_bytes: int | None,
    intent: str | None,
) -> tuple[int, frozenset[str]]:
    """A brief recall's hits: ``fact_id``, ``trust`` and the body or its
    excerpt, and a marker only when it applies. A withdrawn fact is always a
    predecessor directly below the hit that replaced it, among the first
    three. Returns the count of eligible hits, and every hit's ID."""
    _packet_head(document, budget=budget)
    hits = _list(document["hits"])
    if document["disagreements"] != [] or document["resolutions"] != []:
        raise ValueError("unexpected_relationships")
    identities: set[str] = set()
    eligible = group = 0
    successor: str | None = None
    for raw in hits:
        if type(raw) is not dict:
            raise ValueError("not_object")
        hit = cast(dict[str, object], raw)
        fields = {"fact_id", "trust", "body"}
        if max_hit_bytes is not None and "excerpt" in hit:
            fields = {"fact_id", "trust", "excerpt", "body_bytes"}
            _excerpt(hit, max_hit_bytes)
        if hit.keys() - _BRIEF_MARKERS != fields:
            raise ValueError("object_fields")
        identity = _uuid(hit["fact_id"])
        assert identity is not None
        if identity in identities:
            raise ValueError("duplicate_fact")
        identities.add(identity)
        _member(hit["trust"], TrustClass)
        if "body" in hit:
            body = _text(hit["body"])
            assert body is not None
            if max_hit_bytes is not None and len(body.encode("utf-8")) > max_hit_bytes:
                raise ValueError("body_over_cap")
        if hit.get("has_disagreement", True) is not True:
            raise ValueError("invalid_disagreement_flags")
        if hit.get("classification", "restricted") != "restricted":
            raise ValueError("invalid_classification")
        for name in ("valid_from", "valid_to", "invalidated_at"):
            if name in hit:
                _timestamp(hit[name])
        if ("superseded_by" in hit) != ("invalidated_at" in hit):
            raise ValueError("invalid_superseded_by")
        if "superseded_by" in hit:
            group += 1
            if (
                intent in _NO_PREDECESSOR_INTENTS
                or successor is None
                or hit["superseded_by"] != successor
                or eligible > _PREDECESSOR_HITS
                or group > MAX_FACT_SUPERSEDES
            ):
                raise ValueError("invalid_superseded_by")
        else:
            eligible += 1
            group = 0
            successor = identity
    if document["budget_consumed"] != sum(_canonical_size(hit) for hit in hits):
        raise ValueError("invalid_budget_consumed")
    return eligible, frozenset(identities)


def _packet_head(document: dict[str, object], *, budget: int) -> int:
    """The checks of a packet's own fields; returns ``budget_consumed``."""
    consumed = document["budget_consumed"]
    if type(consumed) is not int or not 0 <= consumed <= budget:
        raise ValueError("invalid_budget_consumed")
    if type(document["budget_exhausted"]) is not bool:
        raise ValueError("invalid_budget_exhausted")
    policy = _text(document["policy"])
    if policy == "":
        raise ValueError("invalid_policy")
    if type(document["semantic_degraded"]) is not bool:
        raise ValueError("invalid_semantic_degraded")
    return consumed


def _validate_packet(
    document: dict[str, object],
    *,
    budget: int,
    fact_fields: frozenset[str],
    max_hit_bytes: int | None = None,
    flagged: bool = False,
) -> dict[str, object]:
    """Recall-packet checks shared by legacy recall and ordered pages."""
    consumed = _packet_head(document, budget=budget)

    facts = [
        _fact(item, fact_fields, max_hit_bytes, flagged=flagged)
        for item in _list(document["hits"])
    ]
    fact_ids = {identity for identity, _, _ in facts}
    if len(fact_ids) != len(facts):
        raise ValueError("duplicate_fact")

    disagreement_values = _list(document["disagreements"])
    disagreements = [_disagreement(item) for item in disagreement_values]
    disagreement_ids = {identity for identity, _, _ in disagreements}
    if len(disagreement_ids) != len(disagreements):
        raise ValueError("duplicate_disagreement")
    displayed_by_fact: set[str] = set()
    for _, left, right in disagreements:
        if left not in fact_ids or right not in fact_ids:
            raise ValueError("undisclosed_disagreement_endpoint")
        displayed_by_fact.update((left, right))

    resolution_values = _list(document["resolutions"])
    resolutions = [_resolution(item) for item in resolution_values]
    resolution_ids = {identity for identity, _, _ in resolutions}
    if len(resolution_ids) != len(resolutions):
        raise ValueError("duplicate_resolution")
    if disagreement_ids & resolution_ids:
        raise ValueError("duplicate_relationship")
    disagreement_endpoints = {
        identity: frozenset((left, right)) for identity, left, right in disagreements
    }
    for _, disagreement, selected in resolutions:
        if disagreement not in disagreement_ids:
            raise ValueError("undisclosed_resolution_disagreement")
        if (
            selected is not None
            and selected not in disagreement_endpoints[disagreement]
        ):
            raise ValueError("undisclosed_selected_fact")

    for identity, has_disagreement, context_incomplete in facts:
        displayed = identity in displayed_by_fact
        if displayed and not has_disagreement:
            raise ValueError("missing_disagreement_flag")
        if has_disagreement and not displayed and not context_incomplete:
            raise ValueError("unexplained_disagreement_flag")
    disclosed_size = sum(_canonical_size(item) for item in _list(document["hits"]))
    disclosed_size += sum(_canonical_size(item) for item in disagreement_values)
    disclosed_size += sum(_canonical_size(item) for item in resolution_values)
    if consumed != disclosed_size:
        raise ValueError("invalid_budget_consumed")
    return document


def _choice(value: object, choices: frozenset[str], *, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if type(value) is not str or value not in choices:
        raise ValueError("invalid_choice")


def validate_recall_page(
    value: object, *, budget: int, limit: int
) -> dict[str, object]:
    """Validate a complete recall-page packet, including whole paged records.

    Budget accounting is the legacy rule over the paged record: canonical
    hits (with their time fields), disagreements and resolutions.
    """
    document = _object(value, _PAGE_FIELDS)
    ordering = _object(document["ordering"], _ORDERING_FIELDS)
    _choice(ordering["order"], ORDERS)
    _choice(ordering["time_basis"], TIME_BASES, nullable=True)
    if ordering["policy"] != "memory-order/v1" or (
        ordering["order"] == "relevance"
    ) != (ordering["time_basis"] is None):
        raise ValueError("invalid_ordering")
    for name in ("facts_remaining", "context_incomplete", "selection_complete"):
        if type(document[name]) is not bool:
            raise ValueError(f"invalid_{name}")
    _timestamp(document["snapshot_created_at"])
    expires = _timestamp(document["snapshot_expires_at"], nullable=True)
    cursor = document["next_cursor"]
    if cursor is not None:
        if type(cursor) is not str or CURSOR.match(cursor) is None:
            raise ValueError("invalid_next_cursor")
        if document["facts_remaining"] is not True:
            raise ValueError("cursor_without_remaining_facts")
        if expires is None:
            raise ValueError("cursor_without_snapshot")
    hits = _list(document["hits"])
    if len(hits) > limit:
        raise ValueError("page_limit_exceeded")
    for hit in hits:
        item = _fact_object(hit, _PAGED_FACT_FIELDS)
        observed = _timestamp(item["observed_at"], nullable=True)
        _choice(item["source_time_status"], frozenset({"available", "unavailable"}))
        if (item["source_time_status"] == "available") != (observed is not None):
            raise ValueError("inconsistent_source_time")
        if item["ordering_time_basis"] != ordering["time_basis"]:
            raise ValueError("inconsistent_time_basis")
        _uuid(item["source_evidence_id"], nullable=True)
    return _validate_packet(document, budget=budget, fact_fields=_PAGED_FACT_FIELDS)


_WINDOW_FIELDS = frozenset(
    {
        "evidence_id",
        "mode",
        "text",
        "start_byte",
        "end_byte",
        "sha256",
        "byte_length",
        "match_found",
        "match_start_byte",
        "match_end_byte",
        "prefix_omitted",
        "suffix_omitted",
        "next_start_byte",
        "budget_consumed",
    }
)
# Null in the query no-match variant; also null match fields in offset mode.
_WINDOW_EXTENT = (
    "text",
    "start_byte",
    "end_byte",
    "prefix_omitted",
    "suffix_omitted",
    "next_start_byte",
)


def _count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("invalid_count")
    return value


def validate_evidence_window(value: object, *, budget: int) -> dict[str, object]:
    """Validate one evidence-window record: exact keys, variant shape, byte
    arithmetic and the canonical cost of the record without budget_consumed."""
    document = _object(value, _WINDOW_FIELDS)
    _uuid(document["evidence_id"])
    _choice(document["mode"], frozenset({"query", "offset"}))
    digest = document["sha256"]
    if type(digest) is not str or _DIGEST.match(digest) is None:
        raise ValueError("invalid_sha256")
    length = _count(document["byte_length"])
    found = document["match_found"]
    query = document["mode"] == "query"
    if query and found is False:
        if any(
            document[name] is not None
            for name in (*_WINDOW_EXTENT, "match_start_byte", "match_end_byte")
        ):
            raise ValueError("invalid_no_match")
    else:
        if found is not (True if query else None):
            raise ValueError("invalid_match_found")
        text = _text(document["text"])
        assert text is not None
        start = _count(document["start_byte"])
        end = _count(document["end_byte"])
        if not start <= end <= length or len(text.encode("utf-8")) != end - start:
            raise ValueError("invalid_window")
        if document["prefix_omitted"] is not (start > 0):
            raise ValueError("invalid_prefix_omitted")
        suffix = document["suffix_omitted"]
        if suffix is not (end < length):
            raise ValueError("invalid_suffix_omitted")
        following = document["next_start_byte"]
        # Continuation must make progress; only the end of payload has none.
        if (
            type(following) is not int or following != end or end == start
            if suffix
            else following is not None
        ):
            raise ValueError("invalid_next_start_byte")
        if query:
            match_start = _count(document["match_start_byte"])
            match_end = _count(document["match_end_byte"])
            if not start <= match_start < match_end <= end:
                raise ValueError("match_outside_window")
        elif (
            document["match_start_byte"] is not None
            or document["match_end_byte"] is not None
        ):
            raise ValueError("offset_match_span")
    consumed = document["budget_consumed"]
    record = {key: item for key, item in document.items() if key != "budget_consumed"}
    if (
        type(consumed) is not int
        or consumed != _canonical_size(record)
        or consumed > budget
    ):
        raise ValueError("invalid_budget_consumed")
    return document


def validate_history(value: object, *, budget: int) -> dict[str, object]:
    """Validate all disclosed history, including reasons and their endpoints.

    An invalidated fact need not have a correction record: current authority
    can withhold its replacement and reason, and the byte budget can omit it.
    A disclosed correction, however, must name only disclosed endpoints.
    """
    # Older servers can omit descriptors.
    described = type(value) is dict and "descriptors" in cast(dict[str, object], value)
    document = _object(
        value, _HISTORY_FIELDS | {"descriptors"} if described else _HISTORY_FIELDS
    )
    consumed = document["budget_consumed"]
    if type(consumed) is not int or not 0 <= consumed <= budget:
        raise ValueError("invalid_budget_consumed")
    corrections = _list(document["corrections"])
    checked = [_object(item, _CORRECTION_FIELDS) for item in corrections]
    correction_size = sum(_canonical_size(item) for item in checked)
    descriptors = [
        _object(item, _DESCRIPTOR_FIELDS)
        for item in (_list(document["descriptors"]) if described else [])
    ]
    if described and not descriptors:
        raise ValueError("invalid_descriptors")
    correction_size += sum(_canonical_size(item) for item in descriptors)
    # Recall's primitives also enforce duplicate identities, relationship
    # endpoints, provenance, flags and canonical disclosed-record accounting.
    validate_recall(
        {
            "hits": document["facts"],
            "disagreements": document["disagreements"],
            "resolutions": document["resolutions"],
            "budget_consumed": consumed - correction_size,
            "budget_exhausted": document["budget_exhausted"],
            "policy": "history",
            "semantic_degraded": False,
        },
        budget=budget,
    )
    facts = {
        item["fact_id"]: item
        for raw in _list(document["facts"])
        for item in [_fact_object(raw, _FACT_FIELDS)]
    }
    disagreements = {
        item["relationship_id"]: item
        for raw in _list(document["disagreements"])
        for item in [_object(raw, _DISAGREEMENT_FIELDS)]
    }
    for link in disagreements.values():
        for endpoint in ("left_fact_id", "right_fact_id"):
            fact = facts[link[endpoint]]
            if link["scope"] != fact["scope"]:
                raise ValueError("inconsistent_disagreement_scope")
            if (
                CLEARANCE_ORDER[Classification(cast(str, link["classification"]))]
                < (CLEARANCE_ORDER[Classification(cast(str, fact["classification"]))])
            ):
                raise ValueError("inconsistent_disagreement_classification")
    for raw in _list(document["resolutions"]):
        resolution = _object(raw, _RESOLUTION_FIELDS)
        link = disagreements[resolution["disagreement_id"]]
        if resolution["scope"] != link["scope"]:
            raise ValueError("inconsistent_resolution_scope")
        if (
            CLEARANCE_ORDER[Classification(cast(str, resolution["classification"]))]
            < (CLEARANCE_ORDER[Classification(cast(str, link["classification"]))])
        ):
            raise ValueError("inconsistent_resolution_classification")
    corrected: set[str] = set()
    for correction in checked:
        identity = _uuid(correction["fact_id"])
        replacement = _uuid(correction["superseded_by"], nullable=True)
        _uuid(correction["principal_id"])
        _text(correction["reason"])
        invalidated_at = _timestamp(correction["invalidated_at"])
        assert identity is not None
        if identity in corrected:
            raise ValueError("duplicate_correction")
        corrected.add(identity)
        if identity not in facts or (
            replacement is not None and replacement not in facts
        ):
            raise ValueError("undisclosed_correction_endpoint")
        if facts[identity]["invalidated_at"] != invalidated_at:
            raise ValueError("inconsistent_correction_timestamp")
    described_ids: set[str] = set()
    for entry in descriptors:
        identity = _uuid(entry["fact_id"])
        principal = _uuid(entry["principal_id"])
        recorded_at = _timestamp(entry["recorded_at"])
        if descriptor_rules.shape_failure(
            entry["subject"], _list(entry["questions"]), _list(entry["identifiers"])
        ):
            raise ValueError("invalid_descriptors")
        if identity not in facts or identity in described_ids:
            raise ValueError("undisclosed_descriptor_fact")
        assert identity is not None
        described_ids.add(identity)
        # Written in the fact's own transaction by its own writer: the
        # author is the fact's ingesting principal, at its recorded time.
        fact = facts[identity]
        if (
            fact["assertion_id"] is None
            or principal != fact["source_principal_id"]
            or recorded_at != fact["recorded_at"]
        ):
            raise ValueError("inconsistent_descriptor_attribution")
    return document


def validate_remember_success(
    value: object,
    *,
    fact_count: int,
    realm: str,
    evidence_supplied: bool = False,
    supersedes: tuple[tuple[UUID, ...], ...] = (),
) -> dict[str, object]:
    """Validate a remember receipt strongly enough to claim persistence.

    ``supersedes`` is what the request's superseding facts named, in order:
    the receipt must pair a distinct saved fact with exactly each."""
    document = _object(
        value,
        frozenset({"audit_receipt", "mutation_receipt", "outcome", "result"}),
    )
    if document["outcome"] not in {"committed", "replayed"}:
        raise ValueError("invalid_outcome")

    fields = frozenset({"assertion_id", "evidence_id", "fact_ids"})
    if supersedes:
        fields |= {"supersessions"}
    # Older servers and replays of earlier receipts can omit advice.
    raw = document["result"]
    if type(raw) is dict and "advice" in cast(dict[str, object], raw):
        fields |= {"advice"}
    # Older servers, and a durable turn's custody result, omit the indexes.
    if type(raw) is dict and "fact_indexes" in cast(dict[str, object], raw):
        fields |= {"fact_indexes"}
    result = _object(raw, fields)
    _uuid(result["assertion_id"])
    facts = [_uuid(item) for item in _list(result["fact_ids"])]
    if len(facts) != fact_count or len(set(facts)) != len(facts):
        raise ValueError("invalid_fact_receipts")
    if "fact_indexes" in result:
        indexes = _list(result["fact_indexes"])
        known = [index for index in indexes if index is not None]
        if (
            len(indexes) != fact_count
            or any(
                type(index) is not int or not 0 <= index < fact_count for index in known
            )
            or len(set(known)) != len(known)
        ):
            raise ValueError("invalid_fact_indexes")
    if supersedes:
        pairs = _list(result["supersessions"])
        replacements: list[str | None] = []
        for raw, asked in zip(pairs, supersedes, strict=False):
            pair = _object(raw, frozenset({"fact_id", "supersedes"}))
            replacements.append(_uuid(pair["fact_id"]))
            named = [_uuid(item) for item in _list(pair["supersedes"])]
            if named != sorted(str(identity) for identity in asked):
                raise ValueError("invalid_supersessions")
        if (
            len(pairs) != len(supersedes)
            or len(set(replacements)) != len(replacements)
            or not set(replacements) <= set(facts)
        ):
            raise ValueError("invalid_supersessions")
    if "advice" in result:
        advised = [
            _object(item, frozenset({"fact_id", "codes"}))
            for item in _list(result["advice"])
        ]
        identities = [_uuid(item["fact_id"]) for item in advised]
        # [] from a PostgreSQL server when every new fact has questions.
        if (
            len(set(identities)) != len(identities)
            or not set(identities) <= set(facts)
            or any(
                item["codes"] != [descriptor_rules.DESCRIPTORS_ABSENT]
                for item in advised
            )
        ):
            raise ValueError("invalid_advice")
    if evidence_supplied:
        _uuid(result["evidence_id"])
    elif result["evidence_id"] is not None:
        raise ValueError("unexpected_evidence")

    return _validate_receipts(document, realm)


def validate_correction_success(
    value: object,
    *,
    fact_ids: tuple[UUID, ...],
    realm: str,
) -> dict[str, object]:
    document = _object(
        value, frozenset({"audit_receipt", "mutation_receipt", "outcome", "result"})
    )
    if document["outcome"] not in {"committed", "replayed"}:
        raise ValueError("invalid_outcome")
    result = _object(document["result"], frozenset({"fact_ids", "invalidated_at"}))
    identities = [_uuid(item) for item in _list(result["fact_ids"])]
    if len(identities) != len(fact_ids) or set(identities) != {
        str(identity) for identity in fact_ids
    }:
        raise ValueError("invalid_fact_receipts")
    _timestamp(result["invalidated_at"])
    return _validate_receipts(document, realm)


def _validate_receipts(document: dict[str, object], realm: str) -> dict[str, object]:

    mutation = _object(
        document["mutation_receipt"],
        frozenset({"command_digest", "mutation_id"}),
    )
    _uuid(mutation["mutation_id"])
    command_digest = _text(mutation["command_digest"])
    if command_digest is None or _DIGEST.fullmatch(command_digest) is None:
        raise ValueError("invalid_command_digest")

    audit = _object(
        document["audit_receipt"],
        frozenset(
            {
                "chain_identity",
                "chain_kind",
                "event_hash",
                "event_id",
                "recorded_at",
                "sequence",
            }
        ),
    )
    _uuid(audit["event_id"])
    if audit["chain_kind"] != "realm" or audit["chain_identity"] != realm:
        raise ValueError("invalid_audit_chain")
    sequence = audit["sequence"]
    if type(sequence) is not int or sequence < 1:
        raise ValueError("invalid_audit_sequence")
    _timestamp(audit["recorded_at"])
    event_hash = _text(audit["event_hash"])
    if event_hash is None or _DIGEST.fullmatch(event_hash) is None:
        raise ValueError("invalid_event_hash")
    return document
