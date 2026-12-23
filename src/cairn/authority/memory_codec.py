"""Canonical disclosed memory records shared by authority budgeting and transports."""

from dataclasses import fields, is_dataclass
from datetime import datetime
from enum import Enum
from typing import cast
from uuid import UUID

from cairn.authority.custody import IngestedProvenance, PromotedProvenance
from cairn.authority.memory_types import MemoryFact, MemoryHistory, RecallOmitted
from cairn.catalogue.audit import Classification
from cairn.catalogue.timestamps import canonical_timestamp

# What a brief hit keeps, each only when set. The times are there because a
# reader must not take a withdrawn or time-limited fact for a standing one.
_BRIEF_FIELDS = (
    "fact_id",
    "trust",
    "body",
    "excerpt",
    "body_bytes",
    "valid_from",
    "valid_to",
    "invalidated_at",
)


def memory_value(value: object) -> object:
    # Function-local only because a module-level import once tripped mypy's
    # module resolution order ([attr-defined]); there is no runtime import cycle.
    from cairn.authority.memory_page_types import PagedMemoryFact

    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return canonical_timestamp(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, PagedMemoryFact):
        record = cast(dict[str, object], memory_value(value.memory))
        return {
            **record,
            "observed_at": memory_value(value.observed_at),
            "source_time_status": value.source_time_status.value,
            "ordering_time_basis": memory_value(value.ordering_time_basis),
            "source_evidence_id": memory_value(value.source_evidence_id),
        }
    if isinstance(value, MemoryFact):
        fact = cast(dict[str, object], memory_value(value.fact))
        del fact["provenance"]
        # A recall hit cut to max_hit_bytes discloses its excerpt in place of
        # the body; every other fact keeps exactly its old shape.
        if value.excerpt is not None:
            del fact["body"]
            fact["excerpt"] = {
                "text": value.excerpt.text,
                "start": value.excerpt.start,
                "end": value.excerpt.end,
            }
            fact["body_bytes"] = value.body_bytes
        if value.brief:
            brief = {
                name: fact[name] for name in _BRIEF_FIELDS if fact.get(name) is not None
            }
            if value.has_disagreement:
                brief["has_disagreement"] = True
            if value.superseded_by is not None:
                brief["superseded_by"] = str(value.superseded_by)
            if value.fact.classification is Classification.RESTRICTED:
                brief["classification"] = Classification.RESTRICTED.value
            return brief
        provenance = value.fact.provenance
        ingested = provenance if isinstance(provenance, IngestedProvenance) else None
        promoted = provenance if isinstance(provenance, PromotedProvenance) else None
        return {
            **fact,
            "assertion_id": None if ingested is None else str(ingested.assertion_id),
            "derived_from": None if promoted is None else str(promoted.derived_from),
            "promoted_by": None if promoted is None else str(promoted.promoted_by),
            "evidence_id": None if promoted is None else str(promoted.evidence_id),
            "source_principal_id": memory_value(value.source_principal_id),
            "source_type": memory_value(value.source_type),
            "relevance_score": value.relevance_score,
            "has_disagreement": value.has_disagreement,
            "disagreement_context_incomplete": value.disagreement_context_incomplete,
            # Absent rather than empty, so a fact that replaced nothing costs
            # and shows what it always did.
            **(
                {"supersedes": [str(identity) for identity in value.supersedes]}
                if value.supersedes
                else {}
            ),
            # Only on a predecessor recall shows in history intent; counted
            # by the budget like any other field.
            **(
                {"superseded_by": str(value.superseded_by)}
                if value.superseded_by is not None
                else {}
            ),
        }
    if isinstance(value, RecallOmitted):
        return {
            "not_returned": value.not_returned,
            "budget_skipped": value.budget_skipped,
            "skipped_higher_ranked": value.skipped_higher_ranked,
            "folded": [str(identity) for identity in value.folded],
            "subject_capped": value.subject_capped,
            "best_skipped_score": value.best_skipped_score,
            # Absent rather than 0, so a recall within the search bound shows
            # what it always did.
            **(
                {"excerpt_skipped": value.excerpt_skipped}
                if value.excerpt_skipped
                else {}
            ),
            # Absent rather than 0 too: only a damaged catalogue has any.
            **({"unreadable": value.unreadable} if value.unreadable else {}),
        }
    if isinstance(value, MemoryHistory) and not value.descriptors:
        # Absent rather than empty, so a history without descriptors shows
        # what it always did.
        return {
            field.name: memory_value(getattr(value, field.name))
            for field in fields(value)
            if field.name != "descriptors"
        }
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: memory_value(getattr(value, field.name))
            for field in fields(value)
        }
    if isinstance(value, tuple):
        return [memory_value(item) for item in value]
    return value
