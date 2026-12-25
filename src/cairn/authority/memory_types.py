"""Closed commands and disclosed values for the independent memory/v2 surface."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from cairn.authority.custody import _BODY_MAX_BYTES, FactProvenance, SourceType
from cairn.catalogue.audit import Classification, Scope, TrustClass

# Content tokens are defined in cairn.authority.lexical: identifiers whole,
# endings folded, common words ignored.
_SCORE_POLICY = (
    "lexical-age/v2: distinct content-token overlap + 0.5 semantic membership "
    "+ 0.25/(1+age_days/30); semantic limit 256"
)
POLICY = _SCORE_POLICY + "; no cutoff or reinforcement"
RELEVANT_POLICY = (
    _SCORE_POLICY + "; relevant_only: score > 0.25; no age cutoff or reinforcement"
)
# Graded recall counts distinct raw words, as v0.11.6 did (cairn.authority.lexical).
GRADED_POLICY = "lexical-graded/v4"
GRADED_RELEVANT_POLICY = (
    GRADED_POLICY + "; relevant_only: word overlap or semantic membership"
)
SEMANTIC_UNAVAILABLE = "; semantic-unavailable"
# What older servers disclose for relevant_only recall: those from before the
# content-token rule, and lexical-graded/v3, which counted content tokens. A
# client still accepts these, because clients and servers are upgraded
# separately; nothing in this version produces them. Graded recall never
# carried the semantic-unavailable suffix.
_EARLIER_RELEVANT_POLICY = (
    "lexical-age/v1: distinct token overlap + 0.5 semantic membership "
    "+ 0.25/(1+age_days/30); semantic limit 256"
    "; relevant_only: score > 0.25; no age cutoff or reinforcement"
)
EARLIER_RELEVANT_POLICIES = (
    _EARLIER_RELEVANT_POLICY,
    "lexical-graded/v2; relevant_only: lexical overlap or semantic membership",
    _EARLIER_RELEVANT_POLICY + SEMANTIC_UNAVAILABLE,
    "lexical-graded/v3; relevant_only: content-token overlap or semantic membership",
)
MAX_HISTORY_RECORDS = 128
# The most superseded fact identities one disclosed fact lists; its history
# lists every one the caller may see.
MAX_FACT_SUPERSEDES = 16
# The most folded fact identities a recall's ``omitted`` names.
MAX_OMITTED_FOLDED = 16
# The bounds of recall's optional per-hit cap, in UTF-8 bytes of the body.
MIN_HIT_BYTES = 256
MAX_HIT_BYTES = 65536
# The most body bytes one recall with max_hit_bytes searches for excerpts: 64
# bodies of the largest size. Work, not time, so equal requests get equal
# answers. It must hold the first 51 records of a recall at their largest (three
# hits and 16 predecessors of each), so that a requested history leaves no
# predecessor out here. An inferred one searches them after every hit and may.
MAX_EXCERPT_SEARCH_BYTES = 4 * 1024 * 1024
# The custody limit on a fact body, which bounds an excerpt's offsets.
BODY_MAX_BYTES = _BODY_MAX_BYTES
# The most authors one recall names: enough for the people and agents one
# question is about. A longer list says little more than no filter does, and
# every page's snapshot holds the list.
MAX_SOURCE_PRINCIPALS = 16
# Recall's intent hint: how the query is read (recall_pipeline.read_query).
RECALL_INTENTS = frozenset({"current", "history", "lookup"})
# Recall's detail option: how much of each hit is returned. Absent is whole.
RECALL_DETAILS = frozenset({"brief"})


@dataclass(frozen=True, slots=True)
class Recall:
    scope: Scope
    query: str
    budget: int = 16384
    trust_filters: frozenset[TrustClass] = frozenset()
    relevant_only: bool = True
    max_hit_bytes: int | None = None
    intent: str | None = None
    detail: str | None = None
    # Empty allows every author, as empty trust_filters allows every class.
    source_principals: frozenset[UUID] = frozenset()


@dataclass(frozen=True, slots=True)
class History:
    scope: Scope
    fact_id: UUID
    budget: int = 16384


@dataclass(frozen=True, slots=True)
class Disagree:
    scope: Scope
    left_fact_id: UUID
    right_fact_id: UUID
    classification: Classification
    reason: str


@dataclass(frozen=True, slots=True)
class Resolve:
    scope: Scope
    disagreement_id: UUID
    evidence_id: UUID
    selected_fact_id: UUID | None
    reason: str


@dataclass(frozen=True, slots=True)
class MemoryFactRecord:
    fact_id: UUID
    body: str
    scope: Scope
    classification: Classification
    trust: TrustClass
    provenance: FactProvenance | None
    valid_from: datetime | None
    valid_to: datetime | None
    recorded_at: datetime
    invalidated_at: datetime | None


@dataclass(frozen=True, slots=True)
class MemoryFact:
    fact: MemoryFactRecord
    source_principal_id: UUID | None
    source_type: SourceType | None
    relevance_score: float
    has_disagreement: bool = False
    disagreement_context_incomplete: bool = False
    # Facts invalidated with this one as their replacement, visible to the
    # caller, sorted; at most MAX_FACT_SUPERSEDES. Disclosed only when any.
    supersedes: tuple[UUID, ...] = ()
    # Recall with max_hit_bytes only: the body's best window, disclosed in
    # place of a body longer than the cap, and the body's full UTF-8 length.
    excerpt: "MemoryExcerpt | None" = None
    body_bytes: int | None = None
    # Recall in history intent only: this hit is a predecessor shown after
    # the hit that replaced it, whose id this is. Absent on every other fact.
    superseded_by: UUID | None = None
    # Recall with detail "brief" only: disclose the short record.
    brief: bool = False


@dataclass(frozen=True, slots=True)
class MemoryExcerpt:
    """``text`` is ``body.encode()[start:end].decode()``: whole words of the
    body, offsets in UTF-8 bytes, ``end - start`` at most the caller's cap."""

    text: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class RecallOmitted:
    """What a recall did not return, over the caller's eligible facts only.

    ``not_returned`` eligible facts were not returned; ``budget_skipped`` of
    them did not fit the byte budget; ``excerpt_skipped`` others were left out
    because choosing their excerpt would have passed
    ``MAX_EXCERPT_SEARCH_BYTES``, so whether they fit is not known.
    ``skipped_higher_ranked`` is true when one of either ranked above a fact
    that was returned.
    ``best_skipped_score`` is the highest displayed ``relevance_score`` among
    both kinds of skip, None when there are none. Displayed scores never rise
    down the ranking, so when a hit is returned and ``skipped_higher_ranked``
    is false it is at most the lowest returned hit's score.

    ``folded`` names up to ``MAX_OMITTED_FOLDED`` eligible facts folded into
    a higher hit as near duplicates, in fold order; they are counted in
    ``not_returned``. ``subject_capped`` counts facts the subject cap moved
    lower; they are still returned, so not counted there.

    ``unreadable`` counts facts the caller may read whose stored body is
    damaged. Whether they match the query is not known, so they are not
    eligible facts and no other count includes them."""

    not_returned: int = 0
    budget_skipped: int = 0
    skipped_higher_ranked: bool = False
    folded: tuple[UUID, ...] = ()
    subject_capped: int = 0
    best_skipped_score: float | None = None
    excerpt_skipped: int = 0
    unreadable: int = 0


@dataclass(frozen=True, slots=True)
class MemoryCorrection:
    fact_id: UUID
    superseded_by: UUID | None
    principal_id: UUID
    reason: str
    invalidated_at: datetime


@dataclass(frozen=True, slots=True)
class MemoryDisagreement:
    relationship_id: UUID
    scope: Scope
    left_fact_id: UUID
    right_fact_id: UUID
    classification: Classification
    principal_id: UUID
    reason: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class MemoryResolution:
    relationship_id: UUID
    scope: Scope
    disagreement_id: UUID
    evidence_id: UUID
    selected_fact_id: UUID | None
    classification: Classification
    principal_id: UUID
    reason: str
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class RelationshipRecorded:
    relationship_id: UUID


@dataclass(frozen=True, slots=True)
class RecallResult:
    hits: tuple[MemoryFact, ...]
    budget_consumed: int
    budget_exhausted: bool
    policy: str = POLICY
    disagreements: tuple[MemoryDisagreement, ...] = ()
    resolutions: tuple[MemoryResolution, ...] = ()
    semantic_degraded: bool = False
    omitted: RecallOmitted = RecallOmitted()
    # How the query was read: the caller's intent, or the one inferred.
    intent: str = "current"


@dataclass(frozen=True, slots=True)
class MemoryDescriptors:
    """One disclosed fact's descriptors in history, with their author, the
    fact's assertion principal. Search keys, never claims; never in a
    recall hit."""

    fact_id: UUID
    principal_id: UUID
    subject: str | None
    questions: tuple[str, ...]
    identifiers: tuple[str, ...]
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class MemoryHistory:
    facts: tuple[MemoryFact, ...]
    corrections: tuple[MemoryCorrection, ...]
    disagreements: tuple[MemoryDisagreement, ...]
    resolutions: tuple[MemoryResolution, ...]
    budget_consumed: int
    budget_exhausted: bool
    # Present only on PostgreSQL, for disclosed facts that have any.
    descriptors: tuple[MemoryDescriptors, ...] = ()
