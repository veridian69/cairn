"""Graded suggestion policies must survive the strict public client boundary."""

from uuid import UUID

import pytest

from cairn.authority import recall_pipeline
from cairn.authority.memory_types import RELEVANT_POLICY
from cairn.catalogue.audit import Scope, ScopeSegment
from cairn.client.suggestion_validation import validate_suggestions

SCOPE = Scope("acme", (ScopeSegment("repository", "cairn"),))
GRADED = "lexical-graded/v4; relevant_only: word overlap or semantic membership"
# What a lexical-graded/v3 server, which counted content tokens, discloses.
EARLIER_CONTENT_GRADED = (
    "lexical-graded/v3; relevant_only: content-token overlap or semantic membership"
)
# What a server from before the content-token rule discloses.
EARLIER = (
    "lexical-age/v1: distinct token overlap + 0.5 semantic membership "
    "+ 0.25/(1+age_days/30); semantic limit 256"
    "; relevant_only: score > 0.25; no age cutoff or reinforcement"
)
EARLIER_GRADED = (
    "lexical-graded/v2; relevant_only: lexical overlap or semantic membership"
)
UNAVAILABLE = RELEVANT_POLICY + "; semantic-unavailable"
# What a fused/v1 server discloses for suggest, which always recalls
# with relevant_only: words and vectors, or words alone and degraded.
FUSED_GRADED = recall_pipeline.policy(
    (recall_pipeline.BODY_WORDS, recall_pipeline.BODY_VECTORS),
    words_count=False,
    lookup_tier=False,
    relevant_only=True,
    degraded=False,
)
FUSED_UNAVAILABLE = recall_pipeline.policy(
    (recall_pipeline.BODY_WORDS,),
    words_count=True,
    lookup_tier=False,
    relevant_only=True,
    degraded=True,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize(
    "policy,degraded,accepted",
    [
        (RELEVANT_POLICY, False, True),
        (RELEVANT_POLICY, True, True),
        (GRADED, False, True),
        (GRADED, True, True),  # Last policy, accumulated degradation across roots.
        (UNAVAILABLE, True, True),
        (UNAVAILABLE, False, False),
        (None, False, True),
        (None, True, False),
        (EARLIER, False, True),
        (EARLIER_GRADED, False, True),
        (EARLIER_CONTENT_GRADED, False, True),
        (EARLIER_CONTENT_GRADED, True, True),
        (EARLIER_CONTENT_GRADED + "; semantic-unavailable", True, False),
        (EARLIER + "; semantic-unavailable", True, True),
        (EARLIER + "; semantic-unavailable", False, False),
        ("lexical-graded/v2", False, False),
        ("lexical-graded/v3", False, False),
        ("lexical-graded/v4", False, False),
        (GRADED + "; semantic-unavailable", True, False),
        (GRADED + " ", False, False),
        (
            "lexical-graded/v3; relevant_only: lexical overlap or semantic membership",
            False,
            False,
        ),
        (
            "lexical-graded/v4; relevant_only: content-token overlap or semantic membership",
            False,
            False,
        ),
        ("unknown", False, False),
        # The literal fused strings this server's suggest produces.
        (
            "fused/v1: body words (BM25 k1 1.2 b 0.4, scope statistics), "
            "body vectors (grade rank, depth 256); RRF k 60; ties newest then id; "
            "relevant_only: word, identifier or semantic-member match",
            False,
            True,
        ),
        # The same string as a server before v3.6 wrote it (v3.5.0, literal):
        # a client upgraded first must still read that server's suggest.
        (
            "fused/v1: body words (BM25 k1 1.2 b 0.75, scope statistics), "
            "body vectors (grade rank, depth 256); RRF k 60; ties newest then id; "
            "relevant_only: word, identifier or semantic-member match",
            False,
            True,
        ),
        (
            "fused/v2: body words (BM25 k1 1.2 b 0.75 over body and descriptors, "
            "scope statistics), descriptor words (relevance only), body vectors "
            "(pooled cosine, depth 256); convex fusion of scores over each list's "
            "best, weights identifiers 0 words 3 vectors 2; ties newest then id; "
            "relevant_only: word, identifier or semantic-member match",
            False,
            True,
        ),
        # A server with statement vectors on (literal).
        (
            "fused/v2: body words (BM25 k1 1.2 b 0.4, scope statistics), body "
            "vectors (pooled cosine, the best 512 raised half-way to their best "
            "statement, depth 256); convex fusion of scores over each list's best, weights "
            "identifiers 0 words 3 vectors 2; ties newest then id; "
            "relevant_only: word, identifier or semantic-member match",
            False,
            True,
        ),
        # No server before v3.6 raised a grade by statements.
        (
            "fused/v2: body words (BM25 k1 1.2 b 0.75, scope statistics), body "
            "vectors (pooled cosine, the best 512 raised half-way to their best "
            "statement, depth 256); convex fusion of scores over each list's best, weights "
            "identifiers 0 words 3 vectors 2; ties newest then id; "
            "relevant_only: word, identifier or semantic-member match",
            False,
            False,
        ),
        # A length normalisation no server ever wrote stays refused.
        (
            "fused/v1: body words (BM25 k1 1.2 b 0.5, scope statistics), "
            "body vectors (grade rank, depth 256); RRF k 60; ties newest then id; "
            "relevant_only: word, identifier or semantic-member match",
            False,
            False,
        ),
        (
            "fused/v1: body words (content-token count); RRF k 60; ties newest "
            "then id; relevant_only: word, identifier or semantic-member match"
            "; semantic-unavailable",
            True,
            True,
        ),
        (FUSED_UNAVAILABLE, False, False),
        (FUSED_GRADED + " ", False, False),
        ("fused/v1", False, False),
        # Suggest never recalls without relevant_only.
        (
            recall_pipeline.policy(
                (recall_pipeline.BODY_WORDS,),
                words_count=True,
                lookup_tier=False,
                relevant_only=False,
                degraded=False,
            ),
            False,
            False,
        ),
    ],
)
def test_exact_policy_admission_and_degradation_consistency(
    policy: str | None, degraded: bool, accepted: bool
) -> None:
    packet = dict(
        items=[],
        budget_consumed=0,
        budget_exhausted=False,
        semantic_degraded=degraded,
        policy=policy,
    )
    roots = (UUID("11111111-1111-4111-8111-111111111111"),)
    if accepted:
        result = validate_suggestions(
            packet, scope=SCOPE, observation=None, fact_ids=roots, budget=65536, limit=8
        )
        assert result.policy == policy and result.semantic_degraded is degraded
    else:
        with pytest.raises(ValueError):
            validate_suggestions(
                packet,
                scope=SCOPE,
                observation=None,
                fact_ids=roots,
                budget=65536,
                limit=8,
            )


@pytest.mark.parametrize("policy", sorted(recall_pipeline.fused_policies()))
def test_every_fused_relevant_only_policy_is_accepted_with_consistent_flags(
    policy: str,
) -> None:
    roots = (UUID("11111111-1111-4111-8111-111111111111"),)
    for degraded in (False, True):
        packet = dict(
            items=[],
            budget_consumed=0,
            budget_exhausted=False,
            semantic_degraded=degraded,
            policy=policy,
        )
        if policy.endswith("; semantic-unavailable") and not degraded:
            with pytest.raises(ValueError):
                validate_suggestions(
                    packet,
                    scope=SCOPE,
                    observation=None,
                    fact_ids=roots,
                    budget=65536,
                    limit=8,
                )
            continue
        result = validate_suggestions(
            packet, scope=SCOPE, observation=None, fact_ids=roots, budget=65536, limit=8
        )
        assert result.policy == policy and result.semantic_degraded is degraded
