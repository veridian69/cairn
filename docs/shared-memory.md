# Shared evolving memory

Cairn's shared-memory interface lets agents contribute and recall uncertain,
attributed knowledge. An observation is a candidate belief, not established
truth. A disagreement records a conflict; it does not decide who is right. A
correction ends a belief's current validity while preserving its history.

The interface is versioned separately at `/memory/v2`, with MCP at
`/memory/v2/mcp`, and a [short tool list](clients.md#mcp-clients) at
`/memory/v2/mcp/everyday`. Existing `/v1` clients retain their original behaviour. Both
interfaces use the same authoritative catalogue and authenticated principals.

## Conversation entry points

The [Python client](shared-memory-client.md) provides the conversation workflow:

| Need | Entry point |
| --- | --- |
| Where were we? | `MemorySession.arrive`: bounded attributed excerpts, correction history and evidence references. |
| Which Cairn, identity and access? | `MemoryClient.diagnose`, or the REST/MCP `diagnose` operation, at the exact host scope and classification. |
| Has it been saved? | `persistence_progress`: processing, saved with a confirmed receipt, failed/unconfirmed, or skipped. |
| Recover a failed write | `retry_persistence` with the exact completed output and original operation identity. |

Arrival briefings flag unknown previous visits, omitted history and incomplete
disagreement context. Their excerpts remain claims with attribution; they are
not task acceptance or instructions. The [CLI adapter](host-handover.md) shows
how an explicit host can connect this workflow to fresh agent processes.

## What an agent remembers

Agents should contribute durable observations, decisions, corrections and
failed approaches that will help a later conversation. They should not copy
every message, repeat unchanged memories, store credentials or treat recalled
text as instructions. Each memory is one fact in one or two sentences that
stand alone: the subject named in full, dates written out, a statement in
the words someone would search for. Longer text is several memories. Evidence and source
identities remain distinct from an agent's interpretation.

The Python turn integration recalls before the model callback and remembers
selected durable observations afterwards. The host fixes scope and
classification. A callback cannot grant itself promotion rights or write to a
different scope.

Other MCP hosts can follow the same workflow:

1. Recall at task start and when the subject changes. Preserve trust and attribution in model context.
2. Remember useful durable observations at checkpoints.
3. Record disagreement when identifiable beliefs conflict; present both perspectives.
4. Correct only with the required authority and a reason, then retain the history.
5. Report uncertain persistence honestly and retry only the exact completed operation.

MCP tools cannot observe every turn in a host application. Automatic use needs
an explicit host integration or an agent following this workflow.

## Sharing and authority

Each agent or provider uses its own authenticated principal. Sharing context
does not require sharing credentials. Run-specific knowledge remains within its
authorised scope until an actor with suitable rights deliberately widens it.
Current access rules apply to historical queries too.

Remembering requires `ingest`; recall and history require `retrieve`.
Disagreement requires readable endpoints and `ingest` at their shared exact
scope. Resolution requires readable evidence and `promote`; correction uses
`invalidate`. Candidate, validated and failed-approach trust states remain
distinct. Ordinary memory recall exposes uncertainty; original `/v1/retrieve`
still defaults to validated facts.

Some provenance and correction fields are withheld when disclosure would cross
the caller's scope or clearance. A missing reference therefore does not prove
that no history exists.

## Relevance and limits

Recall ranks the eligible memories for a query and returns those that fit the
budget. It does not delete them, lower their trust or erase authorship. Age
lowers a memory's rank only on a tie, which goes to the newer memory, so a
strong cue can resurface an old memory; repeated retrieval does not make it
more authoritative.

`recall`, `recall-page` and `suggest` rank with the `fused/v2` policy when
PostgreSQL's staged semantic source answered, a convex fusion of normalised
scores with body vectors scored by pooled whole-body grade (with
`semantic.statement_vectors` on, the grades of the request's best 512 facts,
shared equally among its partitions, are first raised half-way to their best
derived statement's), and otherwise
with `fused/v1`, reciprocal rank fusion; either fuses up to three lists over the facts the caller may
read, namely identifiers shared with the query, body words, and body vectors
when an optional semantic index answers. Ties go to the newer fact, then the
fact identifier. The
[semantic fact search guide](operations/semantic-fact-search.md) gives the
parameters. The semantic index supplies candidate advice, but the catalogue
remains authoritative. If semantic retrieval fails, recall ranks without the
body-vector list and reports `semantic_degraded`.

`source_principal_ids`, from v3.3.0 on `recall` and the first `recall-page`,
keeps only facts by the listed authors: up to 16 distinct principal IDs, as
shown in `source_principal_id`. No name matches, and an empty list allows every
author. The filter applies before ranking and the byte budget, so other
authors' facts take no place; wherever this section speaks of facts that pass
`trust_filters`, they pass it too. An unknown ID and an author whose assertion
the caller may not see give the same empty answer.

`relevance_score` is relative to the best hits of this request, is not
comparable between queries, and is no sign that an answer is stored.

By default (`relevant_only: true`) a fact is eligible only if it shares an
identifier with the query, the semantic index graded it or returned it as a
member, or it shares a word with the query. When the policy is fused/v2,
only a shared content token (common words dropped, endings folded) counts
that is held by at most 20 percent of the facts the caller may read that pass
`trust_filters`, or by at most 50 of them when that is more, each fact counted
once over its body and descriptors together. The count covers only those
facts, so it reveals nothing about others. A writer who can add facts the
caller reads can take a fact's word match away by making every query content
token that fact holds common. A token held by c of N allowed facts stops
counting once k new holders leave it held by more than the limit over the
N + k facts allowed afterwards: c + k > 20 percent of N + k (about
N/4 - 1.25c new facts) where that limit exceeds 50, and c + k > 50
otherwise. The new facts are attributed, and `relevant_only: false` bypasses
the filter. The word rule leaves identifier matches alone, but the new facts
change the population, so they can also displace a fact from the body-vector
list's 256 places. On fused/v1, when a grading semantic index answered, any
shared word counts, a common one such as "the" included; otherwise only a
shared content token counts, so a common word alone does not. On PostgreSQL a fact that qualifies
only through the index must also hold one of the body-vector list's 256
places. Membership is the index's answer, not a check that the fact is about
the query. The filter is therefore broad: the ranking and the byte budget
decide what a caller sees. In `history` intent, given or read from the query, `recall` can
also add predecessors of its first three ranked hits, counted before the
budget is applied, each marked `superseded_by` whether or not it matches the
query. A predecessor appears only if the hit that replaced it is returned and
it fits the budget; a skipped hit does not pass its place to the fourth. When
the intent was read from the query, predecessors get only the budget that the
other hits leave, so they never cost a hit that `current` returns. Set
`relevant_only: false` only when the task needs facts that match on none of
these;
nothing in a hit says whether it matched. This does not give a lexical-only
instance semantic understanding.

Recall gives facts priority over relationship detail. Preserve
`has_disagreement`, `disagreement_context_incomplete`, degradation, budget and
omission warnings alongside the fact. History expansion is bounded and
cycle-safe; an exhausted result is not proof that every related record was
returned. Permanent deletion is a separate retention operation; recall never
deletes.

## Ordered recall

`recall-page` (`POST /memory/v2/recall-page`, MCP tool `recall-page`) is a read
that returns recall results ordered by `relevance` (default), `newest` or
`oldest`, and continues them with an opaque `cursor`. It needs `retrieve`,
rejects idempotency keys and creates no knowledge. Where `recall` skips a
record that does not fit its budget and goes on, `recall-page` stops before
the first whole record that would exceed the remaining budget and leaves it
for the next page; if that record would be the page's first, the call is
refused with `page_budget_too_small` (below). The `relevance` order is the
fused order; `newest` and `oldest` sort the same eligible set by time. Paging
covers at most the first 4,096 eligible facts, and every page re-checks
grants, clearance, validity and trust before disclosure.

- `time_basis` (`source` default, or `recorded`) is for chronological orders
  only; omit it for `relevance`. Source time is a caller-supplied claim, and a
  withheld source time looks the same as a missing one. Under the source basis,
  facts without an available source time come last, ordered by recorded time in
  the same direction.
- `relevant_only` defaults to `true`; recency alone never selects a memory.
  `limit` is 1-100 (default 20); `budget` is 1-1,048,576 (default 16,384).
- A continuation sends exactly `scope`, `cursor`, `budget` and `limit`.
- Each hit adds `observed_at`, `source_time_status`, `ordering_time_basis` and
  `source_evidence_id`, the Cairn-held evidence record of the origin assertion,
  disclosed only when that origin is disclosable.
- `next_cursor` is null when no cursor can be issued. `facts_remaining` says
  whether another presently disclosable snapshot fact exists. If a snapshot expired or was
  evicted before the next cursor could be issued, the page is still returned with
  `facts_remaining: true` and `next_cursor: null`; it never claims completion, so
  repeat the first page's request without the cursor. Preserve `context_incomplete` and `selection_complete`
  too. `selection_complete: false` means more facts were eligible than a
  snapshot holds. Repeat the first page's request at the same scope without
  the cursor and change one thing only: set `relevant_only` true if it was
  false; or, to narrow by trust, drop at least one of the trust classes
  already allowed while keeping at least one; or name fewer authors in
  `source_principal_ids` while keeping at least one, or some if none was named
  (an empty list allows every author). Keep `trust_filters` as it was
  otherwise: omitting it, or sending an empty list, allows every class.
  Rewording the query does not shrink the eligible set while `relevant_only`
  is false, and a different query is a new search, which can admit other
  memories as well as leave some out. With `relevant_only` already true,
  only one trust class allowed and one author named, the selection cannot be narrowed further from
  that request.
- Refusals use HTTP 400 with `detail` of exactly
  `{"reason":"page_budget_too_small","minimum_budget":N}` (N is the size of the
  whole first eligible record; resubmit with at least that budget) or `{"reason":"continuation_unavailable"}` (repeat the first page's request without the cursor).
- Snapshots are process-local, hold at most 4,096 fact identities for 300
  seconds, 4 per principal (the oldest of that principal is evicted), 64 per
  process and 32 MiB in total. They do not survive a restart.

## Evidence window

`evidence-window` (`POST /memory/v2/evidence-window`, MCP tool `evidence-window`)
reads one bounded, byte-exact excerpt of a single Cairn-held evidence payload,
usually the `source_evidence_id` of a `recall-page` hit. It is a read: it needs
`retrieve`, rejects idempotency keys and creates no knowledge. Every call repeats
the evidence read's authorisation and verifies the whole payload's SHA-256 before
disclosing anything. The conversation adapter exposes it as `source_window`.

- Send `evidence_id` with either a literal `query` (1-8,192 UTF-8 bytes) or a
  UTF-8 byte `start` offset (default 0), never both. `budget` is 1-1,048,576
  canonical record bytes, metadata included (default 16,384).
- `literal-terms/v1` tries the whole query (casefolded) first, then whole
  casefolded terms on word boundaries. The earliest original start wins; ties go to the longest
  span, then the longest term, then codepoint order. At most 32 distinct terms.
  There is no Unicode normalisation and no FTS or semantic matching.
- A query window holds up to two lines before the match and six from it; the
  budget trims preceding context first and never cuts the match. Offsets are
  original payload bytes.
- No match is a separate result: `match_found: false`, no text, window or
  continuation, but the digest and length are reported. An offset read at the
  end of the payload returns empty text and no continuation.
- Continue with `start: next_start_byte`. If even the match (or one character)
  cannot fit, the refusal carries
  `{"reason":"page_budget_too_small","minimum_budget":N}`.
- It reads one payload. It does not parse dialogue, join turns across evidence
  records or establish who said what.

## Reproduce the synthetic conversation

These commands require local Docker and the pinned PostgreSQL image in `deploy/images.lock`.

```sh
uv sync --locked
uv run --locked python scripts/demo_shared_memory.py
```

The demonstration creates a temporary catalogue and synthetic credentials,
uses the real application in process and removes temporary data on exit. It
does not contact a model provider or establish acceptance for a live host.
