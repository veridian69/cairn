"""§6.6 conformance: exact-evidence custody (EVIDENCE-04) and audit
visibility, completeness, atomicity and hash-chain verification
(AUDIT-01–05).

EVIDENCE-01–03 require retrieval and live in
``test_retrieval_scenarios.py``; EVIDENCE-04 — rejection before any
durable Attic write — is proven here, through the wire.
"""

import hashlib
import re
from pathlib import Path

import pytest
from conftest import (
    OTHER_REPO,
    REALM,
    REPO,
    Instance,
    ingest_body,
    scenario,
    serve,
)
from support import catalogue_rows, catalogue_scan
from support.catalogue_fixture import Catalogue

from cairn.catalogue.audit import _HASH_DOMAIN
from cairn.catalogue.verification import VerificationError, verify_catalogue
from cairn.runtime.config import CairnConfig

AWS_EXAMPLE_KEY = "AKIAIOSFODNN7EXAMPLE"  # provenance: tests/transports/v1/test_auth.py
ATTIC_FILENAME = "attic.sqlite3"
# A write of custody, in the text either store sends: an INSERT into the
# assertion, its evidence record, the outbox or the Attic's table.
_CUSTODY_WRITE = re.compile(
    r"insert\s+into\s+(?:cairn\.)?"
    r"(?:assertions|evidence_records|evidence_outbox|attic_payloads|payloads)\b",
    re.IGNORECASE,
)
_AUDIT_INSERT = re.compile(r"insert\s+into\s+(?:cairn\.)?audit_events\b", re.IGNORECASE)


@scenario("EVIDENCE-04")
@pytest.mark.anyio
async def test_evidence_04_secret_material_never_reaches_the_attic(
    tmp_path: Path,
    transport: str,
    catalogue: Catalogue,
) -> None:
    """Suspected secret material in an exact-evidence payload is rejected
    before any durable Attic write: no assertion, no evidence record, no
    outbox row, no Attic payload, no secret bytes on disk, and nothing the
    server's store sent for the request, a statement or a bound value,
    carries it. The recording runs inside the started server, around the
    ingest alone, and must hold the request's own denial: the audit
    insert whose bound values carry its reason code. None of what it heard
    writes custody."""
    instance = Instance(tmp_path, "EVIDENCE-04", catalogue=catalogue, attic=True)
    token = instance.add_actor(segments=[REPO], operations=["ingest"])

    async with serve(instance, transport) as running:
        with catalogue_scan.recording(instance.data_path) as sent:
            outcome = await running.client.ingest(
                ingest_body(
                    evidence_payload=f"deploy log: export AWS_KEY={AWS_EXAMPLE_KEY}"
                ),
                credential=token,
            )

    assert outcome.failure_code == "secret_rejected"
    assert outcome.detail is not None
    assert outcome.detail["field_path"] == "evidence_payload"
    denial = instance.events("realm")[-1]
    assert denial["outcome"] == "deny"
    reason = str(denial["reason_code"])
    assert reason.startswith("secret_")
    # The request's own traffic was heard: its denial's audit insert.
    assert [
        text for text in sent.carrying(reason.encode()) if _AUDIT_INSERT.search(text)
    ], reason
    assert sent.find(AWS_EXAMPLE_KEY.encode()) == []
    assert [text for text, _ in sent.statements if _CUSTODY_WRITE.search(text)] == []
    assert instance.count("assertions") == 0
    assert instance.count("evidence_records") == 0
    assert instance.count("evidence_outbox") == 0
    assert instance.attic_rows() == 0
    instance.assert_absent(AWS_EXAMPLE_KEY.encode())
    attic_path = instance.data_path / ATTIC_FILENAME
    if attic_path.exists():
        assert AWS_EXAMPLE_KEY.encode() not in attic_path.read_bytes()


@scenario("AUDIT-01")
@pytest.mark.anyio
async def test_audit_01_allowed_denied_and_failed_attempts_all_record(
    tmp_path: Path,
    transport: str,
    catalogue: Catalogue,
) -> None:
    """An allowed request, an authorisation denial and a failed
    (unauthenticated) attempt each create their required audit event,
    durable by the time the response has returned."""
    instance = Instance(tmp_path, "AUDIT-01", catalogue=catalogue)
    token = instance.add_actor(segments=[REPO], operations=["ingest"])

    async with serve(instance, transport) as running:
        client = running.client
        allowed = await client.ingest(ingest_body(), credential=token)
        denied = await client.ingest(
            ingest_body(segments=[OTHER_REPO]), credential=token
        )
        unauthenticated = await client.ingest({}, credential=None)

    assert allowed.outcome == "committed"
    assert denied.failure_code == "authorisation_denied"
    assert unauthenticated.failure_code == "authentication_failed"
    realm_outcomes = [event["outcome"] for event in instance.events("realm")]
    assert realm_outcomes == ["allow"]
    instance_events = instance.events("instance")
    assert [event["outcome"] for event in instance_events] == ["deny", "deny"]
    assert instance_events[0]["reason_code"] == "ingest_grant_not_held"


@scenario("AUDIT-02")
@pytest.mark.anyio
async def test_audit_02_audit_read_is_prefix_confined(
    tmp_path: Path,
    transport: str,
    catalogue: Catalogue,
) -> None:
    """audit-read exposes only events at its prefix and descendants:
    traffic in a sibling scope is invisible to a prefix-scoped reader."""
    instance = Instance(tmp_path, "AUDIT-02", catalogue=catalogue)
    principal_id = instance.add_principal()
    writer = instance.add_credential(principal_id)
    instance.add_grant(principal_id, segments=[], operations=["ingest"])
    reader = instance.add_actor(segments=[REPO], operations=["audit-read"])

    async with serve(instance, transport) as running:
        client = running.client
        in_prefix = await client.ingest(ingest_body(segments=[REPO]), credential=writer)
        sibling = await client.ingest(
            ingest_body(segments=[OTHER_REPO]), credential=writer
        )
        page = await client.read_audit_events(
            {"realm_id": REALM, "scope_prefix": [REPO]}, credential=reader
        )

    assert in_prefix.outcome == "committed"
    assert sibling.outcome == "committed"
    assert page.result is not None, page.text
    events = page.result["events"]
    assert isinstance(events, list)
    assert events, "the prefix-scoped ingest must be visible"
    scoped = [event for event in events if event["requested_scope"] is not None]
    assert scoped, "at least the prefix-scoped ingest carries its scope"
    for event in scoped:
        assert event["requested_scope"]["segments"][0] == {
            "kind": "repository",
            "id": "acme-repo",
        }
    identifiers = {
        segment["id"]
        for event in scoped
        for segment in event["requested_scope"]["segments"]
    }
    assert "other-repo" not in identifiers


@scenario("AUDIT-03")
@pytest.mark.anyio
async def test_audit_03_events_omit_all_prohibited_content(
    tmp_path: Path,
    transport: str,
    catalogue: Catalogue,
) -> None:
    """Audit events omit prohibited content: fact bodies, bearer tokens
    and screened secret material never appear in any stored event."""
    instance = Instance(tmp_path, "AUDIT-03", catalogue=catalogue)
    token = instance.add_actor(segments=[REPO], operations=["ingest"])
    fact_body = "The deploy pipeline uses kaniko."

    async with serve(instance, transport) as running:
        client = running.client
        allowed = await client.ingest(
            ingest_body(facts=[{"body": fact_body}]), credential=token
        )
        secret_attempt = await client.ingest(
            ingest_body(facts=[{"body": f"key {AWS_EXAMPLE_KEY}"}]), credential=token
        )

    assert allowed.outcome == "committed"
    assert secret_attempt.failure_code == "secret_rejected"
    stored_events = [
        bytes(canonical).decode("utf-8")
        for (canonical,) in catalogue_rows.rows(
            instance.data_path, "SELECT canonical_event FROM audit_events"
        )
    ]
    assert stored_events
    for canonical in stored_events:
        assert fact_body not in canonical
        assert token not in canonical
        assert AWS_EXAMPLE_KEY not in canonical


@scenario("AUDIT-04")
@pytest.mark.anyio
async def test_audit_04_failed_mutation_leaves_no_orphan(
    tmp_path: Path,
    transport: str,
    catalogue: Catalogue,
) -> None:
    """A failed authorised mutation leaves neither a mutation nor an
    orphan audit event: the refusal's denial event is appended, nothing
    else is written, and the chain still verifies."""
    instance = Instance(tmp_path, "AUDIT-04", catalogue=catalogue)
    token = instance.add_actor(
        segments=[REPO], operations=["ingest", "retrieve", "promote"]
    )
    unknown_fact = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"

    async with serve(instance, transport) as running:
        outcome = await running.client.promote(
            {
                "fact_ids": [unknown_fact],
                "evidence": {
                    "external_uri": "https://ci.example.org/run/9",
                    "payload_digest": "0" * 64,
                },
                "target_scope": {"realm": REALM, "segments": [REPO]},
                "reason": "promotion of a fact that does not exist",
            },
            credential=token,
        )

    # An unknown fact is answered with the same coarse denial as a
    # forbidden one — existence-hiding per I-67 — while the durable
    # denial event records the precise reason.
    assert outcome.failure_code == "authorisation_denied"
    assert instance.count("assertions") == 0
    assert instance.count("facts") == 0
    assert instance.count("idempotency_records") == 0
    denials = [
        event
        for chain in ("realm", "instance")
        for event in instance.events(chain)
        if event["outcome"] == "deny"
    ]
    assert len(denials) == 1
    assert denials[0]["reason_code"] == "fact_unknown"
    report = verify_catalogue(instance.config)
    assert report is not None


def _copy(instance: Instance, label: str) -> tuple[str, CairnConfig]:
    """A copy of the instance's catalogue, and the configuration that
    names it: the file copied on SQLite, the database on PostgreSQL. The
    forgeries below are written through the fixture's ``data`` tampering,
    which sets the append-only triggers aside for the one statement and
    puts them back, so that the copy's definition is the original's and
    what verification then refuses is the history, not the schema."""
    name = f"audit-05-{label}"
    instance.catalogue.copy(instance.name, name)
    return name, instance.config_for(name)


def _refused(instance: Instance, name: str, config: CairnConfig) -> str:
    """The code verification by configuration refuses the copy with. A
    catalogue that could not be opened or owned is not a detection."""
    instance.catalogue.hand_over(name)
    with pytest.raises(VerificationError) as refused:
        verify_catalogue(config)
    instance.catalogue.hand_over(name)
    assert refused.value.code != "catalogue_unavailable", refused.value.detail
    return refused.value.code


@scenario("AUDIT-05")
@pytest.mark.anyio
async def test_audit_05_chain_verifies_and_tampering_is_detected(
    tmp_path: Path,
    transport: str,
    catalogue: Catalogue,
) -> None:
    """The intact hash chain verifies; a modified, a removed and a
    reordered event are each detected."""
    instance = Instance(tmp_path, "AUDIT-05", catalogue=catalogue)
    token = instance.add_actor(segments=[REPO], operations=["ingest"])

    async with serve(instance, transport) as running:
        for index in range(3):
            body = ingest_body(facts=[{"body": f"observation number {index}"}])
            committed = await running.client.ingest(body, credential=token)
            assert committed.outcome == "committed"

    # Intact: the full offline verification passes, by configuration: on
    # PostgreSQL as an owner of the database, with a lease of its own.
    instance.catalogue.hand_over(instance.name)
    verify_catalogue(instance.config)
    instance.catalogue.hand_over(instance.name)

    # Modified: flip a recorded outcome from allow to deny. The fact
    # body itself is deliberately absent from events (AUDIT-03), so the
    # forgery targets a field every event does carry.
    modified, modified_config = _copy(instance, "modified")
    with instance.catalogue.tamper(modified, "data") as connection:
        (original,) = connection.execute(
            "SELECT canonical_event FROM audit_events "
            "WHERE chain_kind = 'realm' AND chain_identity = ? AND sequence = 1",
            (REALM,),
        ).fetchone()
        original = bytes(original)
        assert b'"outcome":"allow"' in original
        connection.execute(
            "UPDATE audit_events SET canonical_event = ? "
            "WHERE chain_kind = 'realm' AND chain_identity = ? AND sequence = 1",
            (original.replace(b'"outcome":"allow"', b'"outcome":"deny"'), REALM),
        )
    assert _refused(instance, modified, modified_config) == "audit_projection_invalid"

    removed, removed_config = _copy(instance, "removed")
    with instance.catalogue.tamper(removed, "data") as connection:
        connection.execute(
            "DELETE FROM audit_events "
            "WHERE chain_kind = 'realm' AND chain_identity = ? AND sequence = 2",
            (REALM,),
        )
    # The event is referenced by the receipt of the mutation it records,
    # and that reference is what verification meets first.
    assert _refused(instance, removed, removed_config) == "foreign_key_failed"

    reordered, reordered_config = _copy(instance, "reordered")
    with instance.catalogue.tamper(reordered, "data") as connection:
        events = [
            bytes(
                connection.execute(
                    "SELECT canonical_event FROM audit_events "
                    "WHERE chain_kind = 'realm' AND chain_identity = ? "
                    "AND sequence = ?",
                    (REALM, sequence),
                ).fetchone()[0]
            )
            for sequence in (1, 2)
        ]
        for sequence, event in zip((1, 2), reversed(events), strict=True):
            connection.execute(
                "UPDATE audit_events SET canonical_event = ? "
                "WHERE chain_kind = 'realm' AND chain_identity = ? AND sequence = ?",
                (event, REALM, sequence),
            )
    assert _refused(instance, reordered, reordered_config) == "audit_projection_invalid"

    # Rehashed: the careful forger. The same flip, with the event's own
    # hash recomputed and its projected column changed to match, so that
    # the event is consistent with itself and with its row. Only the chain
    # is left to object: the next event still names the hash the first one
    # had.
    rehashed, rehashed_config = _copy(instance, "rehashed")
    forged = original.replace(b'"outcome":"allow"', b'"outcome":"deny"')
    with instance.catalogue.tamper(rehashed, "data") as connection:
        connection.execute(
            "UPDATE audit_events SET canonical_event = ?, outcome = 'deny', "
            "event_hash = ? "
            "WHERE chain_kind = 'realm' AND chain_identity = ? AND sequence = 1",
            (forged, hashlib.sha256(_HASH_DOMAIN + forged).digest(), REALM),
        )
    assert _refused(instance, rehashed, rehashed_config) == "audit_chain_invalid"
