"""Facts and invalidations by every writer whose text the verifier's
stored-text check counts, for the tests that damage those texts."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from itertools import count
from typing import Any
from uuid import UUID, uuid4

from cairn.authority import session_types
from cairn.authority.custody import FactDraft, SourceType
from cairn.authority.gate import Actor
from cairn.authority.mutations import (
    CairnAuthority,
    IngestAssertion,
    InvalidateFacts,
    PromoteFacts,
    Supersede,
)
from cairn.authority.proposal_types import AcceptProposal, ProposeMemory
from cairn.authority.proposals import CairnProposals
from cairn.authority.sessions import CairnSessions
from cairn.catalogue.audit import (
    Classification,
    Scope,
    ScopeSegment,
    parse_canonical_audit_bytes,
)
from cairn.catalogue.custody_binding import covered_rows
from cairn.catalogue.store import CatalogueStore
from cairn.catalogue.transactions import CatalogueTransactions, Committed
from cairn.screening import SecretScreen

# Each text: the column that holds it. The value of ``write_every_text`` for
# the same name is the fact it belongs to.
STORED_TEXTS = {
    "ingested": "body",
    "promoted": "body",
    "session": "body",
    "session-second": "body",
    "proposal-source": "body",
    "proposal-publication": "body",
    "replacement": "body",
    "withdrawn": "reason",
    "superseded": "reason",
    "superseded-second": "reason",
}
DAMAGE = {
    "body": "UPDATE facts SET body = ? WHERE fact_id = ?",
    "reason": "UPDATE fact_invalidations SET reason = ? WHERE fact_id = ?",
}


def require_bound(connection: Any, fact: str, text: str) -> None:
    """That a version-three event covers this text and its hash is kept, on a
    psycopg connection. Before a test damages the text: without it, a writer
    that binds nothing would pass every test that expects the damage to be
    excused."""
    table = {"body": "facts", "reason": "fact_invalidations"}[text]
    events = connection.execute(
        "SELECT canonical_event FROM cairn.audit_events"
    ).fetchall()
    drafts = [parse_canonical_audit_bytes(raw).draft for (raw,) in events]
    assert any(
        draft.schema == "cairn.audit/v3" and (table, fact) in covered_rows(draft)
        for draft in drafts
    ), (fact, text)
    kept = connection.execute(
        f"SELECT k.sha256 = sha256(t.{text}) FROM cairn.text_hashes k "
        f"JOIN cairn.{table} t USING (fact_id) WHERE k.fact_id = %s AND k.text = %s",
        (fact, text),
    ).fetchall()
    assert kept == [(True,)], (fact, text)


def write_every_text(
    store: CatalogueStore,
    actor: Actor,
    realm: str,
    now: datetime,
    *,
    step: timedelta = timedelta(0),
) -> dict[str, UUID]:
    """Through the product's own commands. ``actor`` may ingest, retrieve,
    invalidate and promote at the realm's root. Each clock reading is ``step``
    after the one before."""
    readings = count()

    def clock() -> datetime:
        return now + next(readings) * step

    root = Scope(realm, ())
    job = Scope(realm, (ScopeSegment("job", "stored-texts"),))
    internal = Classification.INTERNAL
    transactions = CatalogueTransactions(
        store, writer_gate=threading.Lock(), clock=clock, uuid_factory=uuid4
    )
    screen = SecretScreen()
    authority = CairnAuthority(store, transactions, clock, uuid4, True, screen)
    proposals = CairnProposals(store, transactions, clock, screen, authority)
    sessions = CairnSessions(store, transactions, clock, uuid4, screen, authority)

    def call(service: Any, method: str, command: Any, **options: Any) -> Any:
        result = getattr(service, method)(
            actor, command, idempotency_key=uuid4(), correlation_id=uuid4(), **options
        )
        assert isinstance(result, Committed), result
        return result.value

    def ingest(*bodies: str, evidence: bytes | None = None, **options: Any) -> Any:
        command = IngestAssertion(
            job,
            internal,
            SourceType.AGENT_CLAIM,
            tuple(FactDraft(body, None, None) for body in bodies),
            evidence_payload=evidence,
        )
        return call(authority, "ingest", command, **options)

    facts: dict[str, UUID] = {}
    first = ingest("ingested", "to be withdrawn", evidence=b"evidence")
    facts["ingested"], facts["withdrawn"] = first.fact_ids
    promotion = PromoteFacts(
        (facts["ingested"],), first.evidence_id, None, None, "checked"
    )
    facts["promoted"] = call(authority, "promote", promotion).promotions[0][1]
    withdrawal = InvalidateFacts((facts["withdrawn"],), "a withdrawal", None)
    call(authority, "invalidate", withdrawal)

    proposed = ingest("a finding to propose", evidence=b"more evidence")
    facts["proposal-source"] = proposed.fact_ids[0]
    proposal = ProposeMemory(job, uuid4(), proposed.fact_ids[0], root, "of wider use")
    call(proposals, "propose", proposal)
    accept = AcceptProposal(job, proposal.proposal_id, proposed.evidence_id, internal)
    facts["proposal-publication"] = call(proposals, "accept", accept).promotions[0][1]

    facts["superseded"], facts["superseded-second"] = ingest("old", "older").fact_ids
    targets = (facts["superseded"], facts["superseded-second"])
    replaced = ingest(
        "new",
        supersedes=(Supersede(targets, "a correction"),),
        reauthorise_at_commit=True,
    )
    facts["replacement"] = replaced.fact_ids[0]

    session, turn, attempt = uuid4(), uuid4(), uuid4()
    call(sessions, "open", session_types.OpenSession(root, session, internal))
    call(sessions, "begin", session_types.BeginTurn(root, session, turn, attempt))
    observations = tuple(
        session_types.DurableObservation(body) for body in ("observed", "and again")
    )
    prepare = session_types.PrepareTurn(
        root, session, turn, attempt, "a response", observations
    )
    call(sessions, "prepare", prepare)
    committed = call(sessions, "commit", session_types.CommitTurn(root, session, turn))
    facts["session"], facts["session-second"] = committed.custody_result.fact_ids
    assert facts.keys() == STORED_TEXTS.keys()
    return facts
