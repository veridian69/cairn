"""Per-route ``/v1`` response wire models (I-72, P-33).

Result shapes mirror the application receipt values and are content-free.
Nullable fields serialise as explicit ``null`` — the success envelope is
dumped without ``exclude_none``, matching I-54's every-key-present
discipline for the audit document.

Task 6 seeds ``IngestResult``; Tasks 7-9 add their route groups' models.
Task 10 attaches the published enumerations and the audit-event reference,
so the artefact it generates describes these shapes fully.
"""

from enum import StrEnum
from typing import Any

from pydantic import Field, JsonValue
from pydantic.json_schema import SkipJsonSchema

from cairn.authority.credentials import PrincipalKind
from cairn.catalogue.audit import (
    AUDIT_SCHEMA,
    AUDIT_SCHEMA_V2,
    AUDIT_SCHEMA_V3,
    CUSTODY_ACTIONS,
    CUSTODY_CHECKPOINT_ACTION,
    MAX_SCOPE_SEGMENTS,
    REFERENCE_ACTIONS,
    ZERO_HASH,
    ActionKind,
    ChainKind,
    Classification,
    Outcome,
    TrustClass,
)
from cairn.transports.v1.requests import ScopeBody
from cairn.transports.v1.wire import WireModel, vocabulary

# The audit document is referenced in JSON Schema's own ``$defs``
# namespace rather than OpenAPI's ``components/schemas``: this model is
# shared by both transports, and one of them has no components section.
# The REST generator translates the reference into its document's layout,
# which is the generator's job rather than the model's.
AUDIT_EVENT_SCHEMA_NAME = "AuditEvent"
AUDIT_EVENT_REF = f"#/$defs/{AUDIT_EVENT_SCHEMA_NAME}"

_AUDIT_EVENT_ITEMS: dict[str, JsonValue] = {"items": {"$ref": AUDIT_EVENT_REF}}


def _drop_default(schema: dict[str, Any]) -> None:
    """Removes the ``default: null`` Pydantic writes for a defaulted
    field. Used with ``SkipJsonSchema[None]``, which strips the null
    *type* but not the null default — and a string-typed property whose
    default is null is a schema at war with itself."""
    schema.pop("default", None)


_TIMESTAMP: dict[str, object] = {
    "type": "string",
    "format": "date-time",
    "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$",
}
_DIGEST: dict[str, object] = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
# Cairn's own identities are lowercase version-four UUIDs. A caller's
# idempotency key may be any version.
_UUID: dict[str, object] = {
    "type": "string",
    "format": "uuid",
    "pattern": "^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
}
_IDEMPOTENCY_UUID: dict[str, object] = {
    **_UUID,
    "pattern": "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
}
# A realm, a segment kind and an action code share one syntax.
_LABEL: dict[str, object] = {
    "type": "string",
    "pattern": "^[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$",
}
_REASON_CODE: dict[str, object] = {
    "type": "string",
    "pattern": "^[a-z](?:[a-z0-9_]{0,61}[a-z0-9])?$",
}
_SEGMENT_ID: dict[str, object] = {
    "type": "string",
    "pattern": r"^[A-Za-z0-9][A-Za-z0-9._~:/@+%\-]{0,254}$",
}
_NULL: dict[str, object] = {"type": "null"}
_NOT_NULL: dict[str, object] = {"type": "string"}


def _nullable(schema: dict[str, object]) -> dict[str, object]:
    """The 2020-12 nullable form — a type union, not the 3.0 ``nullable``
    keyword OpenAPI 3.1 dropped. One form for scalars and objects alike, so
    a reader never has to ask which of two spellings a null wears."""
    return {**schema, "type": [schema["type"], "null"]}


def _uuid_array() -> dict[str, object]:
    return {"type": "array", "items": dict(_UUID), "uniqueItems": True}


def _transition(members: type[StrEnum]) -> dict[str, object]:
    values = [member.value for member in members]
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "from": {"type": ["string", "null"], "enum": [*values, None]},
            "to": {"type": "string", "enum": values},
        },
        "required": ["from", "to"],
    }


# The canonical audit documents of I-42 and I-54, authored by
# hand because it is not a Pydantic model anywhere: both adapters pass the
# authoritative bytes through verbatim rather than re-modelling them, which
# is exactly the drift I-72 wanted avoided. Fidelity is held by a test that
# compares this property set against a real event's canonical bytes, not by
# this literal being read carefully. Unlike the wire models, the shape is
# stated to the character — the canonical form is normative here.
#
# It lives beside the model that references it, and therefore in the shared
# package, because both transports publish it: the OpenAPI artefact as a
# component and the I-89 MCP manifest as a tool's output ``$defs`` entry.
# A copy per transport is precisely the second transcription I-72 forbids.
_AUDIT_SCOPE = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "realm": dict(_LABEL),
        "segments": {
            "type": "array",
            "maxItems": MAX_SCOPE_SEGMENTS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": dict(_SEGMENT_ID),
                    "kind": dict(_LABEL),
                },
                "required": ["id", "kind"],
            },
        },
    },
    "required": ["realm", "segments"],
}

_AUDIT_EVENT_PROPERTIES: dict[str, object] = {
    "action_code": dict(_LABEL),
    "action_kind": {"type": "string", **vocabulary(ActionKind)},
    "affected_assertion_ids": _uuid_array(),
    "affected_evidence_ids": _uuid_array(),
    "affected_fact_ids": _uuid_array(),
    "affected_grant_ids": _uuid_array(),
    "chain_identity": {"type": "string"},
    "chain_kind": {"type": "string", **vocabulary(ChainKind)},
    "classification_transition": _nullable(_transition(Classification)),
    "command_digest": _nullable(_DIGEST),
    "correlation_id": dict(_UUID),
    "credential_verifier_id": _nullable(_UUID),
    "event_id": dict(_UUID),
    "evidence_digest": _nullable(_DIGEST),
    "evidence_reference": _nullable(_UUID),
    "grant_id": _nullable(_UUID),
    "idempotency_key": _nullable(_IDEMPOTENCY_UUID),
    "mutation_id": _nullable(_UUID),
    "outcome": {"type": "string", **vocabulary(Outcome)},
    "previous_hash": dict(_DIGEST),
    "principal_id": _nullable(_UUID),
    "reason_code": dict(_REASON_CODE),
    "recorded_at": dict(_TIMESTAMP),
    "replay_of_mutation_id": _nullable(_UUID),
    "requested_scope": _nullable(_AUDIT_SCOPE),
    "safe_request_fingerprint": _nullable(_DIGEST),
    "schema": {
        "type": "string",
        "enum": [AUDIT_SCHEMA, AUDIT_SCHEMA_V2, AUDIT_SCHEMA_V3],
    },
    "sequence": {"type": "integer", "minimum": 1},
    "source_scope": _nullable(_AUDIT_SCOPE),
    "target_scope": _nullable(_AUDIT_SCOPE),
    "trust_transition": _nullable(_transition(TrustClass)),
}

_DATA_ALLOWED: dict[str, object] = {
    "action_kind": {"const": ActionKind.DATA.value},
    "outcome": {"const": Outcome.ALLOW.value},
}
# What the parser requires of a linked correction and a schema can state.
# That the two mutation IDs differ stays with the parser.
_LINKED_CORRECTION: dict[str, object] = {
    **_DATA_ALLOWED,
    "referenced_fact_ids": {"maxItems": 0},
    "chain_kind": {"const": ChainKind.REALM.value},
    "action_code": {"const": "invalidate"},
    "mutation_id": _NOT_NULL,
    "replay_of_mutation_id": _NULL,
}
_MEMORY_READ: dict[str, object] = {
    **_DATA_ALLOWED,
    "referenced_fact_ids": {"minItems": 1},
    "chain_kind": {"const": ChainKind.REALM.value},
    "action_code": {"enum": sorted(REFERENCE_ACTIONS)},
    "affected_fact_ids": {"minItems": 1},
}
# That the checkpoint's target is its own realm stays with the parser.
_CUSTODY_CHECKPOINT: dict[str, object] = {
    "action_kind": {"const": ActionKind.SYSTEM.value},
    "action_code": {"const": CUSTODY_CHECKPOINT_ACTION},
    "parent_mutation_id": _NULL,
    "source_scope": _NULL,
    "requested_scope": _NULL,
    "target_scope": {"type": "object", "properties": {"segments": {"maxItems": 0}}},
    "affected_assertion_ids": {"maxItems": 0},
    "affected_evidence_ids": {"maxItems": 0},
    "affected_fact_ids": {"maxItems": 0},
    "affected_grant_ids": {"maxItems": 0},
}
_CUSTODY_EVENT: dict[str, object] = {
    "required": ["custody_digest", "parent_mutation_id", "referenced_fact_ids"],
    "properties": {
        "referenced_fact_ids": {"maxItems": 0},
        "chain_kind": {"const": ChainKind.REALM.value},
        "outcome": {"const": Outcome.ALLOW.value},
        "replay_of_mutation_id": _NULL,
    },
    "if": {"properties": {"action_kind": {"const": ActionKind.DATA.value}}},
    "then": {
        "properties": {
            "action_code": {"enum": sorted(CUSTODY_ACTIONS)},
            "mutation_id": _NOT_NULL,
        },
        "if": {"properties": {"parent_mutation_id": _NOT_NULL}},
        "then": {"properties": _LINKED_CORRECTION},
    },
    "else": {"properties": _CUSTODY_CHECKPOINT},
}
# The rules that hold in every version.
_EVERY_VERSION: list[dict[str, object]] = [
    # A promotion names its evidence, an ingest may, and nothing else does.
    {
        "if": {"properties": {**_DATA_ALLOWED, "action_code": {"const": "promote"}}},
        "then": {
            "properties": {
                "evidence_reference": _NOT_NULL,
                "evidence_digest": _NOT_NULL,
            }
        },
        "else": {
            "if": {
                "properties": {
                    **_DATA_ALLOWED,
                    "action_code": {"const": "ingest"},
                    "evidence_reference": _NOT_NULL,
                }
            },
            "then": {"properties": {"evidence_digest": _NOT_NULL}},
            "else": {
                "properties": {"evidence_reference": _NULL, "evidence_digest": _NULL}
            },
        },
    },
    {
        "if": {"properties": {"chain_kind": {"const": ChainKind.INSTANCE.value}}},
        "then": {
            "properties": {
                "chain_identity": dict(_UUID),
                "source_scope": _NULL,
                "requested_scope": _NULL,
                "target_scope": _NULL,
            }
        },
        "else": {"properties": {"chain_identity": dict(_LABEL)}},
    },
    {
        "if": {"properties": {"sequence": {"const": 1}}},
        "then": {"properties": {"previous_hash": {"const": ZERO_HASH.hex()}}},
    },
    # A checkpoint without a digest would claim to bind rows and bind none.
    {
        "if": {
            "properties": {
                "action_kind": {"const": ActionKind.SYSTEM.value},
                "action_code": {"const": CUSTODY_CHECKPOINT_ACTION},
            }
        },
        "then": {"required": ["custody_digest"]},
    },
]

AUDIT_EVENT_SCHEMA: dict[str, object] = {
    "type": "object",
    "additionalProperties": False,
    "description": (
        "The canonical audit event. Every key for its schema version is present; "
        "a value that does not apply is null. The hash chain covers its canonical bytes. "
        "The contract lists the rules of the canonical form that a schema cannot state."
    ),
    "properties": {
        **_AUDIT_EVENT_PROPERTIES,
        "parent_mutation_id": {
            **_nullable(_UUID),
            "description": "On a correction recorded by a superseding ingest, that ingest's mutation_id. Null on a memory read.",
        },
        "referenced_fact_ids": {
            **_uuid_array(),
            "description": "Predecessor IDs emitted in supersedes fields and, on a recall, the IDs named in omitted.folded. The IDs of returned fact bodies are in affected_fact_ids. Empty on a correction.",
        },
        "custody_digest": {
            **_DIGEST,
            "description": "SHA-256 over the assertion, fact and invalidation rows the mutation wrote and its stored result. On a bind-custody event, over the realm's earlier writes that no event binds. Version three only.",
        },
    },
    "required": sorted(_AUDIT_EVENT_PROPERTIES),
    "allOf": _EVERY_VERSION,
    # A version-two event carries both keys and uses exactly one of them.
    "if": {"properties": {"schema": {"const": AUDIT_SCHEMA_V2}}},
    "then": {
        "required": ["parent_mutation_id", "referenced_fact_ids"],
        "not": {"required": ["custody_digest"]},
        "if": {"properties": {"parent_mutation_id": _NULL}},
        "then": {"properties": _MEMORY_READ},
        "else": {"properties": _LINKED_CORRECTION},
    },
    "else": {
        "if": {"properties": {"schema": {"const": AUDIT_SCHEMA_V3}}},
        "then": _CUSTODY_EVENT,
        "else": {
            "not": {
                "anyOf": [
                    {"required": ["custody_digest"]},
                    {"required": ["parent_mutation_id"]},
                    {"required": ["referenced_fact_ids"]},
                ]
            }
        },
    },
}


class IngestResult(WireModel):
    assertion_id: str
    fact_ids: list[str]
    evidence_id: str | None


class PromotionPairBody(WireModel):
    source_fact_id: str
    derived_fact_id: str


class PromoteResult(WireModel):
    # Pairs in command order per I-72 — deliberately not the sorted order
    # the audit event's affected_fact_ids uses.
    promotions: list[PromotionPairBody]
    evidence_id: str


class InvalidateResult(WireModel):
    fact_ids: list[str]
    invalidated_at: str


class CreatePrincipalResult(WireModel):
    principal_id: str
    kind: str = Field(json_schema_extra=vocabulary(PrincipalKind))
    label: str
    created_at: str


class IssueCredentialResult(WireModel):
    # I-72: plaintext is the token string exactly when the outcome is
    # committed and null exactly when it is replayed — the wire form of
    # I-60's plaintext-once discipline and amended I-24's single emission.
    credential_id: str
    principal_id: str
    expires_at: str | None
    created_at: str
    plaintext: str | None


class RevokeCredentialResult(WireModel):
    credential_id: str
    revoked_at: str


class CreateGrantResult(WireModel):
    grant_id: str
    created_at: str


class RevokeGrantResult(WireModel):
    grant_id: str
    revoked_at: str


class ReadAuditEventsResult(WireModel):
    # I-72: each event is the parsed canonical audit document
    # verbatim, so no REST re-modelling exists to drift from the
    # authoritative bytes. The items reference the audit-event schema
    # ``openapi.py`` publishes, whose fidelity a test pins against real
    # canonical bytes.
    events: list[dict[str, object]] = Field(json_schema_extra=_AUDIT_EVENT_ITEMS)
    next_after_sequence: int | None


class RetrievedFactBody(WireModel):
    """I-77: exactly the I-67 stored fields, nothing invented for the wire.

    The provenance columns appear in their two lawful forms — ``assertion_id``
    for an ingested fact, or ``derived_from``/``promoted_by``/``evidence_id``
    for a promoted one — so the shape mirrors the catalogue's own
    ``ck_facts_provenance_form`` rather than flattening the distinction.
    ``invalidated_at`` carries an invalidation only where this ``as_of``
    can see it (P-42), which in v0.1 means it is always null: I-79 withholds
    the fact entirely once its invalidation is visible, so any hit's
    invalidation necessarily lies in the caller's future. The field remains
    part of the closed I-77 hit shape regardless.
    """

    fact_id: str
    body: str
    scope: ScopeBody
    classification: str = Field(json_schema_extra=vocabulary(Classification))
    trust: str = Field(json_schema_extra=vocabulary(TrustClass))
    assertion_id: str | None = None
    derived_from: str | None = None
    promoted_by: str | None = None
    evidence_id: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None
    recorded_at: str
    invalidated_at: str | None = None


class ReadEvidenceResult(WireModel):
    evidence_id: str
    payload: str
    sha256: str
    byte_length: int
    media_type: str


class RetrieveResult(WireModel):
    """I-77's bare result: a read returns no mutation envelope, as on the
    other two read routes. ``budget_exhausted`` distinguishes "that is
    everything" from "there was more" (I-82)."""

    hits: list[RetrievedFactBody]
    budget_consumed: int
    budget_exhausted: bool


class InstanceResult(WireModel):
    # I-72 marks nullable what is nullable and marks nothing here: the
    # digest is always present, because an instance whose packaged
    # contract cannot be read refuses to start rather than serving a null
    # (Operator, 7 August 2026). Task 9's ``str | None`` was the placeholder
    # for the artefact this task generates.
    instance_id: str
    product_version: str
    contract_identity: str
    contract_digest: str
    # I-89's added field, and the exception to the paragraph above. It is
    # optional in the *schema* because I-29 only licenses an added
    # response field that existing clients may not know about — a
    # required one would be a breaking change to the same document — and
    # never absent in practice, for the identical reason ``contract_digest``
    # is never null: an instance that cannot read its packaged manifest
    # refuses to start. ``contract_digest`` keeps its I-76 meaning, the
    # OpenAPI artefact alone, because redefining it as a digest of the
    # pair would silently break every consumer that pinned it.
    #
    # Optional is not nullable, and the published schema must say only
    # the former: I-89
    # licenses a field carrying a SHA-256 digest, so the null the Python
    # default needs is kept out of the schema by ``SkipJsonSchema`` and
    # the contradictory ``default: null`` a string-typed property cannot
    # honour is dropped with it.
    mcp_contract_digest: str | SkipJsonSchema[None] = Field(
        default=None, json_schema_extra=_drop_default
    )
