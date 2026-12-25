import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from cairn.authority.memory_page_types import QUESTION_REMEDY
from cairn.transports.memory.contracts import (
    LOCAL_FAILURES,
    MANIFEST_NAME,
    OPENAPI_NAME,
    manifest_document,
    openapi_document,
    packaged_bytes,
    render_document,
)

ROOT = Path(__file__).parents[3]


@pytest.mark.parametrize("operation", ["propose", "proposal-accept", "proposal-reject"])
def test_i27_proposal_key_schemas_match_variant_not_version(operation: str) -> None:
    document = openapi_document()
    header = next(
        p
        for p in document["paths"][f"/memory/v2/{operation}"]["post"]["parameters"]
        if p["name"] == "Idempotency-Key"
    )
    tool = next(t for t in manifest_document()["tools"] if t["name"] == operation)
    for schema in (
        header["schema"],
        tool["inputSchema"]["properties"]["idempotency_key"],
    ):
        validator = Draft202012Validator(schema)
        for version in "0123456789abcdef":
            for variant in "0123456789abcdef":
                key = f"22222222-2222-{version}222-{variant}222-222222222222"
                assert validator.is_valid(key) == (variant in "89ab"), key
        key = "abcdefab-cdef-5abc-8abc-abcdefabcdef"
        for bad in (
            key.upper(),
            "{" + key + "}",
            "urn:uuid:" + key,
            key.replace("-", ""),
            key + " ",
            key + "\n",
        ):
            assert not validator.is_valid(bad), bad


def test_i27_schema_specialisation_does_not_mutate_shared_v1_keys() -> None:
    from cairn.transports.mcp.server import build_tool
    from cairn.transports.memory.instructions import SCOPE_DESCRIPTION
    from cairn.transports.memory.operations import OPERATIONS
    from cairn.transports.memory.server import MUTATION_KEY_DESCRIPTION
    from cairn.transports.rest.v1.openapi import _path_item

    # Ordinary mutations keep the shared structure and use memory-specific
    # MCP prose for scope and retry keys.
    document = openapi_document()
    tools = {t["name"]: t for t in manifest_document()["tools"]}
    for entry in OPERATIONS:
        if entry.mutation and entry.tool not in {
            "propose",
            "proposal-accept",
            "proposal-reject",
        }:
            path = document["paths"][entry.path]
            if entry.tool in LOCAL_FAILURES:
                # The named data refusal sits beside the shared envelope.
                refusal = path["post"]["responses"]["400"]["content"]
                assert refusal["application/json"]["schema"] == {
                    "oneOf": [
                        {"$ref": f"#/components/schemas/{name}"}
                        for name in ("FailureEnvelope", *LOCAL_FAILURES[entry.tool])
                    ]
                }
                path = json.loads(json.dumps(path))
                legacy = json.loads(json.dumps(_path_item(entry)))
                path["post"]["responses"]["400"] = legacy["post"]["responses"]["400"]
            assert path == _path_item(entry)
            expected = build_tool(entry).inputSchema
            expected["properties"]["scope"]["description"] = SCOPE_DESCRIPTION
            expected["properties"]["idempotency_key"]["description"] = (
                MUTATION_KEY_DESCRIPTION
            )
            assert tools[entry.tool]["inputSchema"] == expected


@pytest.mark.parametrize("name,mcp", [(OPENAPI_NAME, False), (MANIFEST_NAME, True)])
def test_separate_contracts_are_packaged_and_pinned(name: str, mcp: bool) -> None:
    document = render_document(mcp=mcp).encode()
    assert (ROOT / "contracts" / name).read_bytes() == document
    assert packaged_bytes(name) == document
    assert (ROOT / "contracts" / (name + ".sha256")).read_text().split()[
        0
    ] == hashlib.sha256(document).hexdigest()


def test_published_supersedes_description_does_not_promise_complete_history() -> None:
    expected = "History can itself be incomplete."
    for name in (OPENAPI_NAME, MANIFEST_NAME):
        assert expected.encode() in packaged_bytes(name)
    for document in (openapi_document(), manifest_document()):
        assert expected in json.dumps(document)


def test_recall_says_what_its_score_is_relative_to() -> None:
    expected = (
        "relevance_score is relative to the best hits of this request, is not "
        "comparable between queries, and is no sign that an answer is stored"
    )
    (tool,) = (t for t in manifest_document()["tools"] if t["name"] == "recall")
    recall = openapi_document()["paths"]["/memory/v2/recall"]["post"]
    assert expected in tool["description"]
    assert expected in recall["summary"]


def test_the_recall_tool_points_to_a_shorter_answer() -> None:
    # Both halves: at an unchanged budget, brief hits only make room for more hits.
    expected = "For a shorter answer set detail=brief and budget=8192"
    (tool,) = (t for t in manifest_document()["tools"] if t["name"] == "recall")
    assert expected in tool["description"]


def test_operations_returning_other_principals_text_call_it_untrusted() -> None:
    from cairn.transports.memory.operations import OPERATIONS

    # The rest return IDs, receipts, grants or the caller's own session text.
    expected = {
        "suggest",
        "recall",
        "recall-page",
        "history",
        "evidence-window",
        "proposal-list",
        "proposal-read",
    }
    paths = openapi_document()["paths"]
    for described in (
        {e.tool: json.dumps(paths[e.path]["post"]) for e in OPERATIONS},
        {t["name"]: t["description"] for t in manifest_document()["tools"]},
    ):
        assert {n for n, text in described.items() if "untrusted data" in text} == (
            expected
        )


def _refs(node: Any, root: Any) -> None:
    if isinstance(node, dict):
        if "$ref" in node:
            pointer = node["$ref"]
            assert pointer.startswith("#/")
            target = root
            for component in pointer[2:].split("/"):
                target = target[component]
        for value in node.values():
            _refs(value, root)
    elif isinstance(node, list):
        for value in node:
            _refs(value, root)


def test_all_contract_references_resolve_and_tool_schemas_are_closed() -> None:
    document = openapi_document()
    _refs(document, document)
    assert set(document["paths"]) == {
        f"/memory/v2/{name}"
        for name in (
            "diagnose",
            "remember",
            "recall",
            "recall-page",
            "evidence-window",
            "history",
            "suggest",
            "propose",
            "proposal-list",
            "proposal-read",
            "proposal-accept",
            "proposal-reject",
            "disagree",
            "resolve",
            "correct",
            "session-open",
            "turn-begin",
            "turn-prepare",
            "turn-commit",
            "turn-abandon",
            "session-read",
            "visit-issue",
            "visit-acknowledge",
        )
    }
    for tool in manifest_document()["tools"]:
        for schema in ("inputSchema", "outputSchema"):
            value = tool[schema]
            Draft202012Validator.check_schema(value)
            _refs(value, value)
            assert value["additionalProperties"] is False
    recall = next(t for t in manifest_document()["tools"] if t["name"] == "recall")
    # Three closed hit forms: the whole fact (recall's own, which may carry
    # superseded_by), its excerpt, or the brief record of a detail request.
    forms = recall["outputSchema"]["properties"]["hits"]["items"]["anyOf"]
    assert [form["$ref"].rsplit("/", 1)[-1] for form in forms] == [
        "RecallFactBody",
        "RecallExcerptHitBody",
        "RecallBriefHitBody",
    ]
    assert "omitted" in recall["outputSchema"]["required"]
    assert "cairn.memory/v2" in json.dumps(document)


@pytest.mark.parametrize("missing", [OPENAPI_NAME, MANIFEST_NAME])
def test_missing_packaged_memory_contract_refuses_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    from memory_support import Instance

    from cairn.runtime import composition

    instance = Instance(tmp_path)
    original = packaged_bytes

    def unavailable(name: str) -> bytes:
        if name == missing:
            raise FileNotFoundError("Missing packaged memory contract")
        return original(name)

    monkeypatch.setattr(composition, "packaged_bytes", unavailable)
    with pytest.raises(FileNotFoundError):
        instance.application()


def _failure_schema(document: dict[str, Any], path: str) -> dict[str, Any]:
    schema: dict[str, Any] = document["paths"][path]["post"]["responses"]["400"][
        "content"
    ]["application/json"]["schema"]
    return schema


def test_new_operations_describe_their_operation_local_failure() -> None:
    document = openapi_document()
    # Wire rejections and authority invalid_request refusals keep the legacy
    # envelope; each operation lists only the local packets it can return.
    expected = {
        "/memory/v2/recall": ["QuestionFailureEnvelope"],
        "/memory/v2/recall-page": ["PageFailureEnvelope", "QuestionFailureEnvelope"],
        "/memory/v2/evidence-window": ["PageFailureEnvelope"],
    }
    for path, local in expected.items():
        assert _failure_schema(document, path) == {
            "oneOf": [
                {"$ref": f"#/components/schemas/{name}"}
                for name in ("FailureEnvelope", *local)
            ]
        }, path
    assert _failure_schema(document, "/memory/v2/history") == {
        "$ref": "#/components/schemas/FailureEnvelope"
    }
    schemas = document["components"]["schemas"]
    # The page packet carries only the two page details; the question packet
    # only the question detail, with its fixed remedy.
    assert schemas["PageFailureBody"]["properties"]["detail"]["anyOf"] == [
        {"$ref": "#/components/schemas/PageBudgetDetailBody"},
        {"$ref": "#/components/schemas/ContinuationDetailBody"},
    ]
    assert schemas["QuestionFailureBody"]["properties"]["detail"] == {
        "$ref": "#/components/schemas/QuestionShapedDetailBody"
    }
    question = schemas["QuestionShapedDetailBody"]["properties"]
    assert question["reason"]["const"] == "question_shaped_query"
    assert question["remedy"]["const"] == QUESTION_REMEDY
    # The question packet is only ever invalid_request with retry never.
    body = schemas["QuestionFailureBody"]["properties"]
    assert body["code"]["const"] == "invalid_request"
    assert body["retry"]["const"] == "never"
    assert document["info"]["version"] == "cairn.memory/v2"


def test_question_envelope_refuses_any_other_code_or_retry() -> None:
    document = openapi_document()
    packet = {
        "failure": {
            "code": "invalid_request",
            "message": "The recall query is worded as a question.",
            "retry": "never",
            "correlation_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "detail": {"reason": "question_shaped_query", "remedy": QUESTION_REMEDY},
        }
    }
    for path in ("/memory/v2/recall", "/memory/v2/recall-page"):
        validator = Draft202012Validator(
            {**_failure_schema(document, path), "components": document["components"]}
        )
        assert validator.is_valid(packet), path
        for change in (
            {"code": "authentication_failed"},
            {"code": "dependency_unavailable", "retry": "after-delay"},
            {"retry": "after-delay"},
            {"retry": "same-request"},
        ):
            wrong = {"failure": {**packet["failure"], **change}}
            assert not validator.is_valid(wrong), (path, change)
