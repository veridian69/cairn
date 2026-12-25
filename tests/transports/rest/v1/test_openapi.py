"""Task 10: the contract artefact, its digest and the proofs P-30 and
P-32 name.

The artefact is checked three ways that cannot all pass by accident: the
render is deterministic, the two committed copies and the digest file
agree with it, and the document's own claims are compared against the
running application and the real canonical audit bytes rather than
against a second transcription of them.
"""

import hashlib
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from starlette.routing import Route

import cairn.runtime.composition as composition_module
from cairn import __version__
from cairn.authority.credentials import GrantOperation, PrincipalKind
from cairn.authority.custody import SourceType
from cairn.catalogue.audit import (
    ActionKind,
    AuditDraft,
    AuditEvent,
    AuditValueError,
    ChainKind,
    Classification,
    ClassificationTransition,
    Outcome,
    Scope,
    ScopeSegment,
    TrustClass,
    TrustTransition,
    canonical_audit_bytes,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.transactions import FailureCode, RetryClass
from cairn.runtime.composition import build_application
from cairn.runtime.config import CairnConfig, HttpConfig, PathConfig, StoreConfig
from cairn.runtime.logging import Operation, configure_logging
from cairn.transports.rest.v1.errors import STATUS_BY_FAILURE_CODE
from cairn.transports.rest.v1.openapi import (
    CONTRACT_VERSION,
    OPENAPI_VERSION,
    PACKAGED_ARTEFACT,
    packaged_contract_bytes,
    render_document,
)
from cairn.transports.v1.wire import CONTRACT_IDENTITY, WIRE_RULES

# tests/transports/rest/v1/test_openapi.py -> repository root is four
# parents up (v1 -> rest -> transports -> tests -> root); P-50's Task 1
# move added the "rest" directory level, so this was parents[3] before it.
REPOSITORY_ROOT = Path(__file__).parents[4]
ARTEFACT = REPOSITORY_ROOT / "contracts" / "cairn-openapi-v1.json"
DIGEST_FILE = ARTEFACT.with_suffix(".json.sha256")
PACKAGED = REPOSITORY_ROOT / "src" / "cairn" / PACKAGED_ARTEFACT

INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOW = datetime(2026, 8, 7, 12, 0, 0, tzinfo=UTC)

# The I-70 map, written out rather than imported from the generator's own
# route table: a test that reads the table it is checking proves only that
# the table equals itself.
ROUTE_MAP = {
    ("post", "/v1/ingest"),
    ("post", "/v1/promote"),
    ("post", "/v1/invalidate"),
    ("post", "/v1/create-principal"),
    ("post", "/v1/issue-credential"),
    ("post", "/v1/revoke-credential"),
    ("post", "/v1/create-grant"),
    ("post", "/v1/revoke-grant"),
    ("post", "/v1/read-audit-events"),
    ("post", "/v1/read-evidence"),
    ("post", "/v1/retrieve"),
    ("get", "/v1/instance"),
}
MUTATION_PATHS = {path for method, path in ROUTE_MAP} - {
    "/v1/read-audit-events",
    "/v1/read-evidence",
    "/v1/retrieve",
    "/v1/instance",
}
# Written out for the same reason as ROUTE_MAP above: deriving these by
# re-implementing the generator's naming convention would agree with a
# misnamed model rather than catching it.
SUCCESS_SCHEMAS = {
    "/v1/ingest": "IngestResultEnvelope",
    "/v1/promote": "PromoteResultEnvelope",
    "/v1/invalidate": "InvalidateResultEnvelope",
    "/v1/create-principal": "CreatePrincipalResultEnvelope",
    "/v1/issue-credential": "IssueCredentialResultEnvelope",
    "/v1/revoke-credential": "RevokeCredentialResultEnvelope",
    "/v1/create-grant": "CreateGrantResultEnvelope",
    "/v1/revoke-grant": "RevokeGrantResultEnvelope",
    "/v1/read-audit-events": "ReadAuditEventsResult",
    "/v1/read-evidence": "ReadEvidenceResult",
    "/v1/retrieve": "RetrieveResult",
    "/v1/instance": "InstanceResult",
}
FOUNDATION_PATHS = {
    "/health/live",
    "/health/startup",
    "/health/ready",
    "/metrics",
}


def document() -> Any:
    """The committed artefact, parsed. ``Any`` for the same reason the
    sibling route tests read ``response.json()`` that way: this is
    arbitrary JSON being asserted against, not a typed value."""
    return json.loads(ARTEFACT.read_text(encoding="utf-8"))


def schemas() -> Any:
    return document()["components"]["schemas"]


def make_config(data_path: Path) -> CairnConfig:
    data = data_path / "data"
    credentials = data_path / "credentials"
    data.mkdir(exist_ok=True)
    credentials.mkdir(exist_ok=True)
    password_file = credentials / "pg-password"
    password_file.touch(mode=0o600)
    password_file.write_text("test-only\n", encoding="utf-8")
    return CairnConfig(
        schema_version="cairn.config/v1",
        instance_id=INSTANCE_ID,
        mode="test",
        http=HttpConfig(host="127.0.0.1", port=8000),
        paths=PathConfig(data=data, credentials=credentials),
        store=StoreConfig(
            host="127.0.0.1",
            port=5432,
            database="cairn",
            user="cairn_app",
            password_file=password_file,
            sslmode="disable",
        ),
    )


def operations(path_item: Any) -> Any:
    method, operation = next(iter(path_item.items()))
    assert method in {"get", "post"}
    return operation


def test_generation_is_deterministic() -> None:
    """I-76's first requirement: nothing in the document varies between
    two renders, so a regeneration can only differ when the models did."""
    assert render_document() == render_document()


def test_the_committed_artefact_is_the_rendered_document() -> None:
    """P-30: the committed document is never hand-maintained. This is the
    same comparison ``make check``'s dirty-diff gate makes, held here as
    well so a failure names the artefact rather than the git index."""
    assert ARTEFACT.read_text(encoding="utf-8") == render_document()


def test_the_packaged_artefact_is_byte_identical_to_the_repository_copy() -> None:
    """P-30: the two copies exist because a wheel cannot reach outside the
    package and a container has no repository. Neither may drift."""
    assert PACKAGED.read_bytes() == ARTEFACT.read_bytes()
    assert packaged_contract_bytes() == ARTEFACT.read_bytes()


def test_the_committed_digest_names_the_artefact_in_sha256sum_format() -> None:
    expected = hashlib.sha256(ARTEFACT.read_bytes()).hexdigest()

    assert DIGEST_FILE.read_text(encoding="utf-8") == (f"{expected}  {ARTEFACT.name}\n")


@pytest.mark.parametrize(
    ("surface", "name"),
    [
        ("REST", "cairn-openapi-v1.json"),
        ("MCP", "cairn-mcp-tools-v1.json"),
    ],
)
def test_client_guide_pins_the_generated_contract_digest(
    surface: str, name: str
) -> None:
    guide = (REPOSITORY_ROOT / "docs/clients.md").read_text(encoding="utf-8")
    digest = (ARTEFACT.parent / f"{name}.sha256").read_text(encoding="utf-8").split()[0]
    (row,) = [line for line in guide.splitlines() if line.startswith(f"| {surface} |")]
    assert row.split("|")[3].strip() == f"`{digest}`"


def test_the_document_carries_no_environment_derived_content() -> None:
    """I-76: no timestamps, hostnames or environment-derived content. The
    product version is the live case — it comes from ``git describe``, so
    embedding it would make the artefact dirty on every commit — and
    ``info.version`` carries the contract's own version instead."""
    text = ARTEFACT.read_text(encoding="utf-8")
    info = document()["info"]

    # The OpenAPI specification version can equal the product version
    # (both 3.1.0 at the v3.1.0 release); only the product version is
    # environment-derived, so the spec field is left out of the search.
    spec = f'"openapi": "{OPENAPI_VERSION}"'
    assert text.count(spec) == 1
    assert __version__ not in text.replace(spec, "")
    assert str(REPOSITORY_ROOT) not in text
    assert info["version"] == CONTRACT_VERSION
    assert info["summary"] == f"The {CONTRACT_IDENTITY} contract."
    assert document()["openapi"] == OPENAPI_VERSION
    # No "servers": a server URL is environment by definition.
    assert "servers" not in document()


def test_the_documented_routes_are_exactly_the_i70_map() -> None:
    paths = document()["paths"]

    documented = {(method, path) for path, item in paths.items() for method in item}

    assert documented == ROUTE_MAP


def test_the_documented_routes_are_exactly_the_applications_v1_routes(
    tmp_path: Path,
) -> None:
    """The frozen v1 inventory and foundation routes remain unchanged.

    The separately versioned memory namespace has its own contract test.
    Neither v1 side is derived from the other.
    """
    application = build_application(make_config(tmp_path))
    registered = {
        (method.lower(), route.path)
        for route in application.routes
        if isinstance(route, Route)
        if not route.path.startswith("/memory/v2/")
        for method in (route.methods or set())
        if method not in {"HEAD", "OPTIONS"}
    }
    paths = document()["paths"]

    assert registered == ROUTE_MAP | {("get", path) for path in FOUNDATION_PATHS}
    assert set(paths) == {path for _, path in ROUTE_MAP}


def test_every_operation_id_is_an_operation_member() -> None:
    """P-32: the ``Operation`` enum has one member per ``/v1`` route, and
    the document names the same vocabulary, so a route's artefact entry
    and its metric label can never disagree."""
    paths = document()["paths"]

    documented = {operations(item)["operationId"] for item in paths.values()}
    members = {member.value for member in Operation}

    assert documented <= members
    assert len(documented) == len(paths)


def test_the_mcp_digest_is_optional_and_not_nullable() -> None:
    """I-89's field, in I-89's shape: optional — I-29 licenses an added
    response field, so a consumer of the previous document is unaffected —
    but a plain string, never null and defaulting to nothing. The first
    publication was ``string | null`` with a ``default: null``, which
    licenses an explicitly null digest no instance can honestly serve: an
    instance that cannot read its packaged manifest refuses to start."""
    instance = schemas()["InstanceResult"]
    digest = instance["properties"]["mcp_contract_digest"]

    assert digest == {"title": "Mcp Contract Digest", "type": "string"}
    assert "mcp_contract_digest" not in instance["required"]
    assert "contract_digest" in instance["required"]


def test_only_the_mutation_routes_require_the_idempotency_key() -> None:
    """I-27 and P-28 at the boundary: required on the eight mutations,
    absent on the two reads, which forbid it outright."""
    paths = document()["paths"]

    for path, item in paths.items():
        parameters = operations(item)["parameters"]
        named = {parameter["name"]: parameter["required"] for parameter in parameters}
        assert named["X-Correlation-ID"] is False
        assert named.get("Idempotency-Key") == (
            True if path in MUTATION_PATHS else None
        )
        # A parameter list cannot say "forbidden", so an absent
        # Idempotency-Key would read as "not used" rather than "refused".
        # The two reads state the prohibition in prose instead.
        description = operations(item).get("description", "")
        if path in MUTATION_PATHS:
            assert "Idempotency-Key" not in description
        else:
            assert "Idempotency-Key" in description
            assert "invalid_request" in description


def test_every_route_publishes_the_whole_failure_table() -> None:
    """I-73 never varies by operation, so neither does the document. The
    three admission refinements ride only where a body is admitted."""
    paths = document()["paths"]
    table = {str(status) for status in STATUS_BY_FAILURE_CODE.values()}

    for path, item in paths.items():
        operation = operations(item)
        responses = operation["responses"]
        admission = {"408", "413", "415"} if "requestBody" in operation else set()

        assert set(responses) == {"200"} | table | admission
        assert set(responses["401"]["headers"]) == {
            "WWW-Authenticate",
            "X-Correlation-ID",
        }
        assert set(responses["503"]["headers"]) == {"Retry-After", "X-Correlation-ID"}
        assert responses["200"]["content"]["application/json"]["schema"]["$ref"] == (
            f"#/components/schemas/{SUCCESS_SCHEMAS[path]}"
        )


def test_every_reference_resolves() -> None:
    """A dangling ``$ref`` makes the document unusable to a generator, and
    the schema renaming is where one would come from."""
    references = set(_references(document()))
    defined = {f"#/components/schemas/{name}" for name in schemas()}

    assert references
    assert references <= defined


def _references(node: object) -> list[str]:
    if type(node) is dict:
        found = [str(value) for key, value in node.items() if key == "$ref"]
        for value in node.values():
            found.extend(_references(value))
        return found
    if type(node) is list:
        return [reference for item in node for reference in _references(item)]
    return []


def test_the_failure_body_publishes_the_closed_vocabularies() -> None:
    """I-76 names the closed failure-code enumeration explicitly; the
    retry classes and the adapter's own wire rules travel with it."""
    failure = schemas()["FailureBody"]["properties"]

    assert failure["code"]["enum"] == [member.value for member in FailureCode]
    assert failure["retry"]["enum"] == [member.value for member in RetryClass]
    assert schemas()["InvalidRequestDetail"]["properties"]["rule"]["enum"] == sorted(
        WIRE_RULES
    )
    # I-31 versions the secret policy apart from the API, so its rule
    # vocabulary is deliberately not pinned into this contract.
    assert "enum" not in schemas()["SecretRejectedDetail"]["properties"]["rule"]


def test_the_published_vocabularies_are_the_closed_vocabularies() -> None:
    """Every enumeration in the document is sourced from the vocabulary it
    describes, so this is a parity check rather than a transcription."""
    ingest = schemas()["IngestRequest"]["properties"]
    grant = schemas()["GrantBody"]["properties"]

    assert ingest["classification"]["enum"] == [c.value for c in Classification]
    assert ingest["source_type"]["enum"] == [s.value for s in SourceType]
    assert ingest["requested_trust"]["enum"] == [t.value for t in TrustClass]
    assert grant["operations"]["items"]["enum"] == [g.value for g in GrantOperation]
    assert grant["read_clearance"]["enum"] == [c.value for c in Classification]
    assert grant["write_classifications"]["items"]["enum"] == [
        c.value for c in Classification
    ]
    assert schemas()["CreatePrincipalRequest"]["properties"]["kind"]["enum"] == [
        k.value for k in PrincipalKind
    ]
    assert schemas()["AuditReceiptBody"]["properties"]["chain_kind"]["enum"] == [
        k.value for k in ChainKind
    ]


def test_every_request_schema_forbids_unknown_fields() -> None:
    """P-33's ``extra='forbid'`` reaching the published contract, so a
    generated client cannot offer a field Cairn will reject."""
    request_names = [name for name in schemas() if name.endswith("Request")]

    assert len(request_names) == 11
    for name in request_names:
        assert schemas()[name]["additionalProperties"] is False


def test_the_audit_event_schema_matches_the_canonical_document() -> None:
    """The audit-event schema is hand-authored because the adapter passes
    the authoritative bytes through verbatim rather than re-modelling
    them. Its fidelity is held here, against a real event's canonical
    bytes — the only thing that can catch the schema drifting from the
    document it claims to describe."""
    event_schema = schemas()["AuditEvent"]
    canonical = json.loads(canonical_audit_bytes(_event()))
    memory_read = json.loads(canonical_audit_bytes(_memory_read_event()))
    bound = json.loads(canonical_audit_bytes(_custody_checkpoint_event()))

    assert set(event_schema["properties"]) == set(bound)
    assert event_schema["additionalProperties"] is False
    assert event_schema["properties"]["schema"]["enum"] == [
        canonical["schema"],
        memory_read["schema"],
        bound["schema"],
    ]
    assert event_schema["properties"]["action_kind"]["enum"] == [
        kind.value for kind in ActionKind
    ]
    assert event_schema["properties"]["outcome"]["enum"] == [
        outcome.value for outcome in Outcome
    ]
    # Every key for each version is required, with a closed schema.
    assert event_schema["required"] == sorted(canonical)
    extra = sorted(set(memory_read) - set(canonical))
    assert extra == ["parent_mutation_id", "referenced_fact_ids"]
    assert sorted(set(bound) - set(memory_read)) == ["custody_digest"]
    assert event_schema["if"] == {
        "properties": {"schema": {"const": memory_read["schema"]}}
    }
    assert event_schema["then"]["required"] == extra
    assert event_schema["then"]["not"] == {"required": ["custody_digest"]}
    otherwise = event_schema["else"]
    assert otherwise["if"] == {"properties": {"schema": {"const": bound["schema"]}}}
    assert otherwise["then"]["required"] == ["custody_digest", *extra]
    assert otherwise["else"] == {
        "not": {"anyOf": [{"required": [key]} for key in ["custody_digest", *extra]]}
    }
    assert event_schema["properties"]["parent_mutation_id"]["type"] == [
        "string",
        "null",
    ]
    assert event_schema["properties"]["custody_digest"]["type"] == "string"


def test_the_audit_event_schema_reads_the_documents_own_null_form() -> None:
    """A value that does not apply is null rather than absent, and the
    schema says so through a 2020-12 type union rather than the 3.0
    ``nullable`` keyword OpenAPI 3.1 dropped — one spelling for scalars
    and objects alike, so a reader never has to learn two."""
    properties = schemas()["AuditEvent"]["properties"]
    canonical = json.loads(canonical_audit_bytes(_event()))

    assert canonical["mutation_id"] is None
    assert canonical["source_scope"] is None
    assert properties["mutation_id"]["type"] == ["string", "null"]
    assert properties["source_scope"]["type"] == ["object", "null"]
    assert properties["source_scope"]["properties"]["segments"]["type"] == "array"
    assert "nullable" not in json.dumps(schemas())
    assert "oneOf" not in json.dumps(schemas())


def test_an_instance_without_its_packaged_contract_refuses_to_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A package built without its own contract is a broken build, not a
    runtime condition, so it fails like the lease and catalogue failures
    beside it rather than serving a null digest (Operator, 7 August 2026)."""
    log_stream = StringIO()
    test_logger = configure_logging(log_stream)
    monkeypatch.setattr(
        composition_module, "configure_logging", lambda stream: test_logger
    )

    def unreadable() -> bytes:
        raise FileNotFoundError(str(tmp_path / "cairn-openapi-v1.json"))

    monkeypatch.setattr(composition_module, "packaged_contract_bytes", unreadable)

    with pytest.raises(FileNotFoundError):
        build_application(make_config(tmp_path))

    records = [json.loads(line) for line in log_stream.getvalue().splitlines()]
    assert records == [
        {
            "event": "runtime_start_failed",
            "failure_code": "contract_unavailable",
            "instance_id": str(INSTANCE_ID),
            "time": records[0]["time"],
        }
    ]
    # I-32: the path the failure named never reaches the log.
    assert str(tmp_path) not in log_stream.getvalue()


def test_real_audit_documents_satisfy_the_published_schema() -> None:
    """The property-set check above catches a renamed or dropped field but
    not a lying one — a nullability, enum or pattern the real bytes do not
    honour. This validates every value of a fully-null and a fully-
    populated event against what the artefact declares, which is the only
    check that would catch the schema being confidently wrong about a
    type it was hand-authored to describe.
    """
    event_schema = schemas()["AuditEvent"]

    for event in (
        _event(),
        _populated_event(),
        _memory_read_event(),
        _bound_correction_event(),
        _custody_checkpoint_event(),
    ):
        document = json.loads(canonical_audit_bytes(event))

        expected = set(event_schema["required"])
        if document["schema"] == "cairn.audit/v2":
            expected.update(event_schema["then"]["required"])
        if document["schema"] == "cairn.audit/v3":
            expected.update(event_schema["else"]["then"]["required"])
        assert set(document) == expected
        for name, value in document.items():
            _satisfies(value, event_schema["properties"][name], name)


def _child_correction_event() -> AuditEvent:
    event = _populated_event()
    return replace(
        event,
        draft=replace(
            event.draft,
            action_code="invalidate",
            reason_code="facts_invalidated",
            evidence_reference=None,
            evidence_digest=None,
            replay_of_mutation_id=None,
            parent_mutation_id=UUID("16161616-1616-4161-8161-161616161616"),
        ),
    )


def test_the_schema_refuses_the_linked_corrections_the_parser_refuses() -> None:
    """A linked correction is a realm data allow ``invalidate`` with its own
    mutation and no replay. The published schema says as much as a schema
    can, so a reader validating against it is not told that a denied or
    replayed event may name a parent."""
    validator = Draft202012Validator(schemas()["AuditEvent"])
    child = json.loads(canonical_audit_bytes(_child_correction_event()))
    for event in (_event(), _populated_event(), _memory_read_event()):
        validator.validate(json.loads(canonical_audit_bytes(event)))
    validator.validate(child)
    assert child["schema"] == "cairn.audit/v2"
    assert child["referenced_fact_ids"] == []

    read = json.loads(canonical_audit_bytes(_memory_read_event()))
    for document in (
        {**child, "outcome": "deny"},
        {**child, "action_code": "ingest"},
        {**child, "action_kind": "administration"},
        {**child, "chain_kind": "instance"},
        {**child, "mutation_id": None},
        {**child, "replay_of_mutation_id": child["mutation_id"]},
        {**child, "referenced_fact_ids": read["referenced_fact_ids"]},
        {**child, "parent_mutation_id": None},
        {**child, "schema": "cairn.audit/v1"},
        {**read, "referenced_fact_ids": []},
    ):
        assert not validator.is_valid(document), document
        with pytest.raises(AuditValueError):
            parse_canonical_audit_bytes(
                json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
            )


def _bound_correction_event() -> AuditEvent:
    event = _child_correction_event()
    return replace(event, draft=replace(event.draft, custody_digest=bytes(range(32))))


def _custody_checkpoint_event() -> AuditEvent:
    event = _event()
    return replace(
        event,
        sequence=2,
        previous_hash=bytes(range(32)),
        draft=replace(
            event.draft,
            chain_kind=ChainKind.REALM,
            chain_identity="acme",
            action_code="bind-custody",
            target_scope=Scope(realm="acme", segments=()),
            outcome=Outcome.ALLOW,
            reason_code="custody_bound",
            custody_digest=bytes(range(32)),
        ),
    )


def _parser_accepts(document: dict[str, Any]) -> bool:
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    try:
        parse_canonical_audit_bytes(encoded)
    except AuditValueError:
        return False
    return True


def test_a_page_mixing_the_three_audit_versions_satisfies_the_published_schema() -> (
    None
):
    """An upgrade leaves older events in the chain, so one page holds all
    three versions."""
    events = [
        json.loads(canonical_audit_bytes(event))
        for event in (
            _populated_event(),
            _memory_read_event(),
            _child_correction_event(),
            _bound_correction_event(),
            _custody_checkpoint_event(),
        )
    ]
    assert {event["schema"] for event in events} == {
        "cairn.audit/v1",
        "cairn.audit/v2",
        "cairn.audit/v3",
    }
    validator = Draft202012Validator(
        {
            "$ref": "#/components/schemas/ReadAuditEventsResult",
            "components": {"schemas": schemas()},
        }
    )
    validator.validate({"events": events, "next_after_sequence": None})


def test_the_schema_refuses_the_custody_digests_the_parser_refuses() -> None:
    validator = Draft202012Validator(schemas()["AuditEvent"])
    correction = json.loads(canonical_audit_bytes(_bound_correction_event()))
    checkpoint = json.loads(canonical_audit_bytes(_custody_checkpoint_event()))
    plain = json.loads(canonical_audit_bytes(_event()))
    linked = json.loads(canonical_audit_bytes(_child_correction_event()))
    identity = [correction["mutation_id"]]
    digest = correction["custody_digest"]
    root = checkpoint["target_scope"]
    own = {**correction, "parent_mutation_id": None}
    for document in (correction, own, checkpoint):
        validator.validate(document)
        assert _parser_accepts(document)

    for document in (
        {**plain, "custody_digest": digest},
        {**linked, "custody_digest": digest},
        {**correction, "custody_digest": None},
        {**correction, "schema": "cairn.audit/v2"},
        {**correction, "schema": "cairn.audit/v1"},
        {key: correction[key] for key in correction if key != "custody_digest"},
        {**correction, "action_code": "ingest"},
        {**own, "outcome": "deny"},
        {**own, "mutation_id": None},
        {**own, "replay_of_mutation_id": identity[0]},
        {**own, "action_kind": "administration"},
        {**own, "action_code": "derive-descriptors"},
        {**own, "referenced_fact_ids": identity},
        {**checkpoint, "action_code": "realm-genesis"},
        {**checkpoint, "action_kind": "administration"},
        {**checkpoint, "target_scope": None},
        {**checkpoint, "target_scope": correction["target_scope"]},
        {**checkpoint, "source_scope": root},
        {**checkpoint, "requested_scope": root},
        {**checkpoint, "affected_fact_ids": identity},
        {**checkpoint, "affected_assertion_ids": identity},
        {**checkpoint, "affected_evidence_ids": identity},
        {**checkpoint, "affected_grant_ids": identity},
        {**checkpoint, "parent_mutation_id": identity[0]},
        {**plain, "action_kind": "system", "action_code": "bind-custody"},
    ):
        assert not validator.is_valid(document), document
        assert not _parser_accepts(document), document


def test_the_schema_refuses_the_inherited_fields_the_parser_refuses() -> None:
    validator = Draft202012Validator(schemas()["AuditEvent"])
    promote = json.loads(canonical_audit_bytes(_populated_event()))
    linked = json.loads(canonical_audit_bytes(_child_correction_event()))
    read = json.loads(canonical_audit_bytes(_memory_read_event()))
    instance = json.loads(canonical_audit_bytes(_event()))
    ingest = {**promote, "action_code": "ingest"}
    bare = {**ingest, "evidence_reference": None, "evidence_digest": None}
    zero = "0" * 64
    segment = {"id": "acme-repo", "kind": "repository"}
    genesis = {**promote, "sequence": 1, "previous_hash": zero}
    # Any RFC 4122 version, for a caller's idempotency key alone.
    caller_key = "aaaaaaaa-aaaa-5aaa-8aaa-aaaaaaaaaaaa"
    keyed = {**promote, "idempotency_key": caller_key}
    deepest = {**promote, "source_scope": {"realm": "acme", "segments": [segment] * 16}}
    for document in (ingest, bare, genesis, keyed, deepest, read, instance):
        validator.validate(document)
        assert _parser_accepts(document)

    for document in (
        # Evidence on an event whose action forbids it, or half of a pair.
        {**linked, "evidence_reference": promote["evidence_reference"]},
        {**linked, "evidence_digest": promote["evidence_digest"]},
        {**promote, "outcome": "deny"},
        {**promote, "action_kind": "administration"},
        {**promote, "evidence_digest": None},
        {**promote, "evidence_reference": None},
        {**ingest, "evidence_digest": None},
        {**ingest, "evidence_reference": None},
        # Identities.
        {**promote, "grant_id": promote["idempotency_key"].upper()},
        {**promote, "principal_id": caller_key},
        {**promote, "idempotency_key": caller_key.upper()},
        *(
            {**promote, name: promote[name] * 2}
            for name in promote
            if name.startswith("affected_")
        ),
        # The first event of a chain.
        {**promote, "sequence": 1},
        # Labels, codes and scopes.
        {**promote, "action_code": "Promote"},
        {**promote, "reason_code": "promote-committed"},
        {**promote, "chain_identity": "Acme"},
        {**promote, "target_scope": {"realm": "Acme", "segments": []}},
        {
            **promote,
            "target_scope": {"realm": "acme", "segments": [{**segment, "id": "a b"}]},
        },
        {
            **promote,
            "target_scope": {"realm": "acme", "segments": [{**segment, "kind": "R"}]},
        },
        {**promote, "source_scope": {"realm": "acme", "segments": [segment] * 17}},
        {**instance, "chain_identity": "acme"},
        {**instance, "target_scope": {"realm": "acme", "segments": []}},
        # What a memory read must be to name referenced facts.
        {**read, "action_code": "retrieve"},
        {**read, "outcome": "deny"},
        {**read, "action_kind": "system"},
        {**read, "affected_fact_ids": []},
    ):
        assert not validator.is_valid(document), document
        assert not _parser_accepts(document), document


def test_the_contract_names_the_checks_a_schema_leaves_to_the_parser() -> None:
    """Each document here satisfies the schema and is no canonical event, so
    the contract's list of parser-only checks has to name it."""
    validator = Draft202012Validator(schemas()["AuditEvent"])
    promote = json.loads(canonical_audit_bytes(_populated_event()))
    linked = json.loads(canonical_audit_bytes(_child_correction_event()))
    checkpoint = json.loads(canonical_audit_bytes(_custody_checkpoint_event()))
    unsorted = [promote["mutation_id"], promote["principal_id"]]
    for document in (
        {**promote, "affected_fact_ids": unsorted},
        {**promote, "recorded_at": "2026-02-30T12:00:00.000000Z"},
        {**linked, "parent_mutation_id": linked["mutation_id"]},
        {**checkpoint, "target_scope": {"realm": "other", "segments": []}},
        {**promote, "sequence": 2.0},
    ):
        validator.validate(document)
        assert not _parser_accepts(document), document

    contract = " ".join(
        (REPOSITORY_ROOT / "docs/specs/cairn-v0.1-contract.md").read_text().split()
    )
    for check in (
        "each identity array is sorted",
        "`recorded_at` is a real date and time",
        "`parent_mutation_id` differs from the event's own `mutation_id`",
        "a checkpoint's `target_scope` names its own chain's realm",
        "the bytes are the canonical form",
    ):
        assert check in contract, check


def _satisfies(value: object, spec: Any, where: str) -> None:
    declared = spec.get("type")
    allowed = {declared} if type(declared) is str else set(declared or [])
    actual = _JSON_TYPES[type(value)]

    assert actual in allowed, f"{where}: {actual} not in {sorted(allowed)}"
    if "enum" in spec:
        assert value in spec["enum"], f"{where}: {value!r} not enumerated"
    if "const" in spec:
        assert value == spec["const"], f"{where}: {value!r} is not the const"
    if "pattern" in spec and type(value) is str:
        assert re.fullmatch(spec["pattern"].strip("^$"), value), f"{where}: pattern"
    if "minimum" in spec and type(value) is int:
        assert value >= spec["minimum"], f"{where}: below minimum"
    if type(value) is list:
        for index, item in enumerate(value):
            _satisfies(item, spec["items"], f"{where}[{index}]")
    if type(value) is dict:
        assert set(value) == set(spec["properties"]), f"{where}: property set"
        for name, item in value.items():
            _satisfies(item, spec["properties"][name], f"{where}.{name}")


_JSON_TYPES = {
    str: "string",
    bool: "boolean",
    int: "integer",
    list: "array",
    dict: "object",
    type(None): "null",
}


def _populated_event() -> AuditEvent:
    """The opposite extreme: a realm-chain promote with every nullable
    member carrying a value, so the schema is checked against populated
    scopes, both transitions and all three digests as well as nulls."""
    scope = Scope(
        realm="acme",
        segments=(ScopeSegment(kind="repository", identifier="acme-repo"),),
    )
    return AuditEvent(
        draft=AuditDraft(
            chain_kind=ChainKind.REALM,
            chain_identity="acme",
            principal_id=UUID("66666666-6666-4666-8666-666666666666"),
            credential_verifier_id=UUID("77777777-7777-4777-8777-777777777777"),
            grant_id=UUID("88888888-8888-4888-8888-888888888888"),
            action_kind=ActionKind.DATA,
            action_code="promote",
            source_scope=scope,
            requested_scope=scope,
            target_scope=scope,
            outcome=Outcome.ALLOW,
            reason_code="promote_committed",
            affected_assertion_ids=(UUID("99999999-9999-4999-8999-999999999999"),),
            affected_fact_ids=(UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),),
            affected_evidence_ids=(UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"),),
            affected_grant_ids=(UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc"),),
            classification_transition=ClassificationTransition(
                previous=Classification.PUBLIC, current=Classification.INTERNAL
            ),
            trust_transition=TrustTransition(
                previous=TrustClass.CANDIDATE, current=TrustClass.VALIDATED
            ),
            evidence_reference=UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"),
            evidence_digest=bytes(range(32)),
            correlation_id=UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"),
            idempotency_key=UUID("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"),
            mutation_id=UUID("ffffffff-ffff-4fff-8fff-ffffffffffff"),
            command_digest=bytes(range(32)),
            replay_of_mutation_id=UUID("12121212-1212-4121-8121-121212121212"),
            safe_request_fingerprint=bytes(range(32)),
        ),
        sequence=2,
        event_id=UUID("13131313-1313-4131-8131-131313131313"),
        recorded_at=NOW,
        previous_hash=bytes(range(32)),
    )


def _memory_read_event() -> AuditEvent:
    event = _populated_event()
    return replace(
        event,
        draft=replace(
            event.draft,
            action_code="memory-recall",
            reason_code="memory_read_completed",
            evidence_reference=None,
            evidence_digest=None,
            referenced_fact_ids=(UUID("15151515-1515-4151-8151-151515151515"),),
        ),
    )


def _event() -> AuditEvent:
    """A minimal real event: an instance-chain denial, which is the shape
    carrying the fewest populated fields, so every nullable member of the
    canonical document is exercised as null."""
    return AuditEvent(
        draft=AuditDraft(
            chain_kind=ChainKind.INSTANCE,
            chain_identity=str(INSTANCE_ID),
            principal_id=None,
            credential_verifier_id=None,
            grant_id=None,
            action_kind=ActionKind.SYSTEM,
            action_code="instance",
            source_scope=None,
            requested_scope=None,
            target_scope=None,
            outcome=Outcome.DENY,
            reason_code="authentication_failed",
            affected_assertion_ids=(),
            affected_fact_ids=(),
            affected_evidence_ids=(),
            affected_grant_ids=(),
            classification_transition=None,
            trust_transition=None,
            evidence_reference=None,
            evidence_digest=None,
            correlation_id=UUID("44444444-4444-4444-8444-444444444444"),
            idempotency_key=None,
            mutation_id=None,
            command_digest=None,
            replay_of_mutation_id=None,
            safe_request_fingerprint=None,
        ),
        sequence=1,
        event_id=UUID("55555555-5555-4555-8555-555555555555"),
        recorded_at=NOW,
        previous_hash=bytes(32),
    )
