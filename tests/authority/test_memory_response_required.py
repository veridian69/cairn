"""The published /memory/v2 response schemas require exactly the keys the
server always sends and the client requires. A key that is always sent but
may be null is required and nullable; only a key the server leaves out when
it has nothing to say is optional.

Checked two ways: each schema's required set against the field sets the
client validators enforce, and every object of documents the server's own
translation renders from real recall, recall-page, history and suggest
results against the schema that describes it.
The routes send exactly ``model_dump(mode="json")`` of these models."""

from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from support.catalogue_fixture import Catalogue
from test_memory import _disagree, _memory, _seed
from test_memory_pages import _page
from test_remember_descriptors import _DESCRIBED, _remember
from test_retrieval import (
    _CORRELATION_ID,
    _NOW,
    _SCOPE,
    _agent_actor,
    _authority,
    _ingest_facts,
)

from cairn.authority import memory
from cairn.authority.housekeeping_types import Suggest, SuggestionResult
from cairn.authority.memory_page_types import Order, RecallPage
from cairn.authority.mutations import InvalidateFacts
from cairn.catalogue.transactions import Committed
from cairn.client import session_validation, suggestion_validation, validation
from cairn.client.suggestion_validation import validate_suggestions
from cairn.client.validation import (
    validate_history,
    validate_recall,
    validate_recall_page,
)
from cairn.transports.memory.contracts import openapi_document
from cairn.transports.memory.models import DiagnoseBody, EmbeddingDriftBody
from cairn.transports.memory.session_models import SessionSnapshotBody
from cairn.transports.memory.suggestion_translation import suggestion_result
from cairn.transports.memory.translation import (
    history_result,
    recall_page_result,
    recall_result,
)

_SCHEMAS: dict[str, Any] = openapi_document()["components"]["schemas"]
_FACT_OPTIONAL = {"supersedes"}
_RECALL_HIT_OPTIONAL = {"supersedes", "superseded_by"}
_LONG = "The quartz furnace log records every firing. " + "Filler words pad it. " * 40


def _required(name: str) -> set[str]:
    return set(_SCHEMAS[name].get("required", []))


def _optional(name: str) -> set[str]:
    return set(_SCHEMAS[name]["properties"]) - _required(name)


def test_each_response_schema_requires_what_the_client_requires() -> None:
    fact = set(validation._FACT_FIELDS)
    # The client's own sets, or for diagnose and sessions its rule that the
    # document carries every field of the model.
    expected = {
        # A fused packet, which is all this server sends: omitted required.
        # intent too (v2.0.2); the client accepts an older server's packet
        # without it.
        "RecallBody": set(validation._RECALL_FIELDS) | {"omitted", "intent"},
        "OmittedBody": set(validation._OMITTED_FIELDS | validation._OMITTED_SELECTION),
        "RecallFactBody": fact,
        "RecallExcerptHitBody": (fact - {"body"}) | {"excerpt", "body_bytes"},
        "ExcerptBody": set(validation._EXCERPT_FIELDS),
        "MemoryFactBody": fact,
        "RecallPageBody": set(validation._PAGE_FIELDS),
        "PagedMemoryFactBody": set(validation._PAGED_FACT_FIELDS),
        "OrderingBody": set(validation._ORDERING_FIELDS),
        "HistoryBody": set(validation._HISTORY_FIELDS),
        "CorrectionBody": set(validation._CORRECTION_FIELDS),
        "DescriptorsBody": set(validation._DESCRIPTOR_FIELDS),
        "DisagreementBody": set(validation._DISAGREEMENT_FIELDS),
        "ResolutionBody": set(validation._RESOLUTION_FIELDS),
        "SuggestionResultBody": set(suggestion_validation._RESULT_FIELDS),
        "SuggestionBody": set(suggestion_validation._ITEM_FIELDS),
        "DiagnoseBody": set(DiagnoseBody.model_fields) - {"embedding_drift"},
        "EmbeddingDriftBody": set(EmbeddingDriftBody.model_fields),
        "SessionSnapshotBody": set(SessionSnapshotBody.model_fields),
        "SessionObservationRecordBody": set(session_validation._OBSERVATION_FIELDS),
    }
    for name, keys in expected.items():
        assert _required(name) == keys, name
    # What stays optional is what the server leaves out when empty or not
    # applicable, and what the client accepts either way.
    optional = {
        "OmittedBody": set(
            validation._OMITTED_EXCERPT | validation._OMITTED_UNREADABLE
        ),
        "RecallFactBody": _RECALL_HIT_OPTIONAL,
        "RecallExcerptHitBody": _RECALL_HIT_OPTIONAL,
        "MemoryFactBody": _FACT_OPTIONAL,
        "PagedMemoryFactBody": _FACT_OPTIONAL,
        "HistoryBody": {"descriptors"},
        # Present exactly when the request asked for it.
        "DiagnoseBody": {"embedding_drift"},
    }
    for name in expected:
        assert _optional(name) == optional.get(name, set()), name


def _branch(value: dict[str, Any], branches: list[dict[str, Any]]) -> dict[str, Any]:
    """The one object branch of an anyOf whose properties hold every key."""
    (chosen,) = [
        branch
        for branch in branches
        if "$ref" in branch
        and set(value) <= set(_SCHEMAS[branch["$ref"].rsplit("/", 1)[1]]["properties"])
    ]
    return chosen


def _walk(value: object, schema: dict[str, Any], seen: set[str]) -> None:
    """Every object in ``value`` holds each key its schema requires."""
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[1]
        target = _SCHEMAS[name]
        if isinstance(value, dict):
            seen.add(name)
            missing = set(target.get("required", [])) - set(value)
            assert not missing, (name, missing)
            assert set(value) <= set(target["properties"]), name
            for key, item in value.items():
                _walk(item, target["properties"][key], seen)
        return
    if "anyOf" in schema:
        if value is None:
            return
        branches = schema["anyOf"]
        if isinstance(value, dict):
            _walk(value, _branch(value, branches), seen)
        else:
            for branch in branches:
                if branch.get("type") == "array" and isinstance(value, list):
                    _walk(value, branch, seen)
        return
    if schema.get("type") == "array" and isinstance(value, list):
        for item in value:
            _walk(item, schema["items"], seen)


def _rendered(model: Any, name: str, seen: set[str]) -> dict[str, Any]:
    document = model.model_dump(mode="json")
    assert isinstance(document, dict)
    _walk(document, {"$ref": f"#/components/schemas/{name}"}, seen)
    return document


def test_every_rendered_response_carries_each_required_key(
    catalogue: Catalogue, tmp_path: Path
) -> None:
    _seed(tmp_path)
    old, replacement, left, right, _ = _ingest_facts(
        tmp_path,
        bodies=(
            "quartz kiln temperature is 400 degrees",
            "quartz kiln temperature is 450 degrees",
            "the quartz kiln is in hall A",
            "the quartz kiln is in hall B",
            _LONG,
        ),
    )
    corrected = _authority(tmp_path).invalidate(
        _agent_actor(),
        InvalidateFacts((old,), "Corrected the temperature.", replacement),
        idempotency_key=uuid4(),
        correlation_id=_CORRELATION_ID,
    )
    assert isinstance(corrected, Committed)
    assert isinstance(_disagree(tmp_path, left, right), Committed)
    targets = [replacement, left, old]
    described = _remember(tmp_path, ("the quartz oven runs hot",), (_DESCRIBED,))
    assert isinstance(described, Committed)
    targets.extend(described.value.fact_ids)
    service = _memory(tmp_path, now=_NOW + timedelta(seconds=1))
    actor, seen = _agent_actor(), set[str]()

    flagged = False
    for relevant_only in (True, False):
        for intent in (None, "current", "history", "lookup"):
            for cap in (None, 256):
                result = service.recall(
                    actor,
                    memory.Recall(
                        _SCOPE,
                        "quartz kiln furnace",
                        relevant_only=relevant_only,
                        max_hit_bytes=cap,
                        intent=intent,
                    ),
                    correlation_id=_CORRELATION_ID,
                )
                assert isinstance(result, memory.RecallResult)
                document = _rendered(recall_result(result), "RecallBody", seen)
                validate_recall(
                    document, budget=16384, max_hit_bytes=cap, intent=intent
                )
                flagged |= any("superseded_by" in hit for hit in document["hits"])
    assert flagged

    for relevant_only in (True, False):
        for order in Order:
            page = _page(
                tmp_path,
                RecallPage(
                    _SCOPE, "quartz kiln", order=order, relevant_only=relevant_only
                ),
            )
            document = _rendered(recall_page_result(page), "RecallPageBody", seen)
            validate_recall_page(document, budget=16384, limit=20)

    for target in targets:
        history = service.history(
            actor, memory.History(_SCOPE, target), correlation_id=_CORRELATION_ID
        )
        assert isinstance(history, memory.MemoryHistory)
        document = _rendered(history_result(history), "HistoryBody", seen)
        validate_history(document, budget=16384)

    observation = "the quartz kiln is in hall A"
    for observed, fact_ids in (
        (observation, ()),
        (None, (replacement,)),
        (None, (left,)),
    ):
        suggested = service.suggest(
            actor,
            Suggest(_SCOPE, observation=observed, fact_ids=fact_ids),
            correlation_id=_CORRELATION_ID,
        )
        assert isinstance(suggested, SuggestionResult)
        document = _rendered(suggestion_result(suggested), "SuggestionResultBody", seen)
        validate_suggestions(
            document,
            scope=_SCOPE,
            observation=observed,
            fact_ids=fact_ids,
            budget=16384,
            limit=8,
        )

    reached = {
        "RecallBody",
        "OmittedBody",
        "RecallFactBody",
        "RecallExcerptHitBody",
        "ExcerptBody",
        "RecallPageBody",
        "PagedMemoryFactBody",
        "OrderingBody",
        "HistoryBody",
        "MemoryFactBody",
        "CorrectionBody",
        "DisagreementBody",
        "SuggestionResultBody",
        "SuggestionBody",
    }
    reached.add("DescriptorsBody")
    assert reached <= seen, reached - seen
