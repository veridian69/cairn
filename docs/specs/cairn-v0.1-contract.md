# Cairn v0.1 contract

This is the repository-local Cairn contract. It was extracted from section 6 of the frozen Drystane specification at `43dcbd5ecfba4b754a6f4d79f466a7de923de201`; the normative wording below includes the explicitly recorded RC2 evidence-read amendment.

## The Cairn contract (load-bearing)

### 6.1 Positioning

Cairn is a standalone open-source product with its own repository, versioned API, and compatibility promise. The entire project — server, client SDKs, protocol definitions, specifications, documentation, tests, and deployment artefacts — is licensed under **Apache-2.0**. Drystane is its flagship consumer, not its owner. Everything in this section must hold for *any* consumer.

Cairn's authoritative fact catalogue owns fact identity, scope, provenance,
trust and temporal history. Extraction and semantic/graph search engines are
rebuildable indexes behind a Cairn-owned adapter; they are never the
authorisation or knowledge authority. An immutable assertion
accepted into custody may produce one or more facts. Promotion and invalidation
address those fact identities, not an extraction engine's episode identifiers.

Attic is an optional v0.1 exact-evidence adapter behind the same authority
module, not a separate public service. The catalogue owns each evidence
record's identity, scope, classification and provenance; Attic stores exact
evidence payloads and their FTS representation. Only Cairn may invoke it.
Writes pass authentication, grant evaluation and secret screening before
Attic custody, and every candidate read is reconciled against the catalogue
before return. Attic exposes no direct REST or MCP operation. RC2 adds Cairn's
`read-evidence(scope, evidence_id)` custody operation through REST and MCP;
clients address catalogue identities, never the adapter. It requires a live
`retrieve` grant and discloses only same-realm evidence at the requested scope
or an ancestor within derived read clearance. It returns exact UTF-8 payload,
SHA-256, byte length and `text/plain; charset=utf-8`, after verifying catalogue
metadata. Source inspection is independent of semantic indexing and associated
fact trust or invalidation; it does not assert factual validity.

### 6.2 Scope model

Every read and write carries a generic ordered scope path; the service enforces
it — scoping is not a client convention. Drystane gives its segments
software-delivery meanings, but Cairn does not hard-code those meanings.

```yaml
scope:
  realm: local
  path:
    - kind: repository
      id: <repository-id>
    - kind: change-set
      id: <change-set-id>
    - kind: composite-run
      id: <run-id>
    - kind: job
      id: <job-id>
classification: <data class>           # e.g. public, internal, restricted
```

Rules:
- Realm identifiers use the same lowercase 1–63 character label syntax as
  segment kinds.
- Every principal is an authenticated `human` or `workload`; anonymous access
  does not exist. Operator, planner, worker and verifier are grant or
  provenance roles, not principal types.
- Grants are direct and deny by default; v0.1 has no named permission roles or
  role inheritance. Each grant binds one principal to one realm, one scope
  prefix, explicit operations, `read_clearance` and
  `write_classifications`.
- Data-grant operations are exactly `retrieve`, `ingest`, `promote` and
  `invalidate`. Administrative capabilities are separate and explicit; there
  is no wildcard, catch-all `admin` operation or CRUD shorthand.
- Audit access is the explicit `audit-read` capability, bound to one realm and
  scope prefix. It permits metadata-only inspection of audit events at that
  prefix and its descendants. Either principal type may hold it through an
  explicit grant; no role or principal type implies it. It never exposes fact
  bodies, query text, credential material, suspected secret text or raw model
  output in readable form. Ingest events do carry unkeyed SHA-256 digests over
  the command (`command_digest`, which covers the fact bodies) and over evidence
  payloads (`evidence_digest`), so a holder can confirm a guessed body or
  payload by hashing it; short or predictable content is practical to confirm.
  An `idempotency_conflict` event carries no command digest: the secret
  screen need not have read the refused command (22 December 2026).
  Grant `audit-read` only to principals already trusted to read the content at
  that prefix. (Accepted by Operator on 8 November 2026; keyed digests for new
  events remain the remedy should `audit-read` be delegated more widely.)
  An allowed memory read whose event records referenced fact IDs uses
  `cairn.audit/v2`. `affected_fact_ids` records the IDs of returned fact bodies
  and `referenced_fact_ids` the predecessor IDs emitted to the caller in
  `supersedes` and, for `recall`, the IDs named in `omitted.folded`, with each
  set sorted and deduplicated.
  Audit-read applies the event's scope-prefix rule to both fields. A reader
  authorised for the requested child scope receives the canonical event,
  including IDs of ancestor facts whose bodies or predecessor IDs the
  underlying read disclosed.
  The two sets can overlap when both disclosures occur. The event hash uses
  the `cairn.audit/v2` domain followed by a zero byte and the canonical event.
  A read whose event records no referenced fact IDs uses `cairn.audit/v1`.
  A correction recorded by a superseding `remember` also uses
  `cairn.audit/v2`: its `parent_mutation_id` is the `mutation_id` of that
  ingest's event. Catalogue verification counts these linked events on the
  hash chain and requires the ingest's stored receipt to account for every
  one, so a receipt that omits a correction, or the whole list, fails. A
  version-two event carries both keys: a read has a null `parent_mutation_id`
  and a correction has an empty `referenced_fact_ids`. A correction made by
  its own request stays `cairn.audit/v1`.
- Workload grants require `expires_at`; human grants may omit it but remain
  revocable. Grant expiry is checked on every request and fails closed.
  Credential expiry may be earlier but never extends the grant. Expired and
  revoked grants remain in audit history.
- A credential revocation takes effect from the next authentication. A request
  already authenticated when the revocation commits may run to completion,
  with every read and write it makes (one request can write several facts,
  and a session commit writes in more than one transaction); no later request
  with that credential is admitted. A grant's revocation is different: every
  write re-reads its realm's grants inside its own transaction, so a revoked
  grant stops any write that has not yet committed. (Operator's ruling of
  29 November 2026.)
- Grant administration is the separate `grant-manage` capability. It may be
  assigned explicitly to a human or workload; no principal type or role
  implies it.
- Each `grant-manage` grant carries an explicit delegation envelope. A created
  grant must remain in the same realm, target the same scope prefix or a
  descendant, use only permitted delegated operations, carry no higher read
  clearance or broader write classifications, and expire no later than the manager grant.
  `grant-manage` itself is not delegable in v0.1.
- Grants are immutable: changes create a replacement and revoke the old grant.
  An issuer may revoke a grant it created; a realm-root `grant-manage` holder
  may revoke any grant in its realm for recovery or incident response. Every
  revocation records actor, time and reason.
- There is no network bootstrap endpoint. A local administrative command with
  direct catalogue access may create the first human principal and explicit
  realm-root grants only when the realm is empty. The same local path assigns
  or recovers non-delegable `grant-manage`. Every action enters immutable audit
  history. Credential material is emitted once; only its verifier is stored.
  A local operator command with the same access (`cairn derive-descriptors`)
  may write derived descriptors: its authority is that access, the principal
  it names is attribution, and each row's audit event carries no credential
  or grant.
- Every request is associated with an authenticated principal. Server-side
  grants constrain that principal's operations, scope roots and permitted
  classifications; a caller-supplied scope is a request, not authority.
- Retrieval returns only facts whose scope is equal to or an ancestor of the request scope, subject to classification and the caller's permission. Sibling scopes are invisible: job A cannot see job B; run N cannot see run N+1. **Filesystem isolation without memory isolation is insufficient** — this rule is the product.
- A `retrieve` grant covering requested scope `S` authorises facts stored
  exactly at `S` and inherited from its ancestors in the same realm; separate
  grants for those ancestors are not required. It never authorises direct
  retrieval at an ancestor scope, or any descendant or sibling.
- Scope ancestry is exact ordered `(kind, id)` prefix ancestry. Segment kinds
  are domain-defined; Cairn compares them but does not assign their meaning.
- Segment kinds require no registry. They are lowercase labels of 1–63
  characters, begin with a letter, end with a letter or digit, and otherwise
  contain only letters, digits and hyphens.
- Segment identifiers are opaque, case-sensitive, URI-safe ASCII values of
  1–255 characters. They begin with a letter or digit and otherwise permit
  letters, digits, `.`, `_`, `~`, `:`, `/`, `@`, `+`, `%` and `-`. They contain
  no whitespace or control characters and are stable identities, not display
  names.
- A scope path contains at most 16 segments.
- The path may be empty, representing the realm root. Writing or promoting a
  fact there requires an explicit root grant; ordinary grants never imply it.
- Writes land at the narrowest applicable scope. Widening (e.g. run-level → repo-level knowledge) happens only through explicit promotion.
- v0.1 has no general cross-scope fact query. No principal may query
  descendants or siblings. Privileged workflows make separately authorised
  retrieval calls at each requested scope. Administrative audit access does
  not reveal fact bodies in readable form (but see the digest caveat above) and
  requires `audit-read`.
- Agent role belongs to principal policy or fact provenance, not scope
  ancestry.
- Classification is an access label checked against the principal's clearance;
  it is not an ancestry segment.
- v0.1 classifications are fixed and ordered:
  `public < internal < restricted`. A grant's `read_clearance` permits its
  level and lower levels. `write_classifications` explicitly enumerates the
  labels permitted for ingest and promotion targets; read clearance never
  implies write-down authority. Custom labels are unsupported. `public` still requires
  authentication; `secret` is not a classification because secrets are
  rejected at ingest.
- Every assertion must declare its classification; omission is rejected.
  Extracted facts inherit the assertion's classification.

Every attempted data or administrative operation produces an immutable audit
event, whether it is allowed, denied or fails. Later state transitions produce
separate events. Each event records: event identity and sequence; recorded-at
time; principal, grant and credential-verifier identities; operation or
capability; realm and relevant source, requested and target scopes; allow,
deny or error outcome with a stable reason code; affected assertion, fact or
grant identities; classification and trust transition metadata; evidence
reference or hash; and correlation and idempotency identities. Request bodies,
fact bodies, query text, credential material, suspected secret text and raw
model output are not stored in audit events.

Realm-attributable events enter the immutable chain for that existing realm.
Each Cairn instance also owns one reserved local-only instance audit chain for
attempts which cannot be bound safely to an existing realm, including a
malformed or unknown realm request. Such an event stores only safe metadata
and a request fingerprint; it never copies the untrusted realm or scope text.
The event stores no fingerprint either when the secret screen refuses an
addressing field, when a `/memory/v2` request is refused before screening, or
when authentication fails without a single `Bearer` header that holds a
well-formed token (Operator, 22 December 2026; the token format added by Spike,
see I-53).
The instance chain is visible only to local verification and backup evidence
in v0.1. A realm-bound `audit-read` grant cannot access it, and recording an
attempt there never creates or reserves a realm.

An authorised mutation and its audit event commit in the same catalogue
transaction. Read, denied and failed attempts persist their audit event before
Cairn returns a response. Realm chains have a monotonic per-realm sequence;
the reserved instance chain has its own monotonic sequence. Every chain uses
SHA-256 and Cairn provides a chain-verification procedure. The API permits
neither editing nor deletion of audit events. This detects catalogue tampering;
it does not claim protection from an administrator able to rewrite the
database and every external copy. Signing and WORM storage are optional
deployment controls, not v0.1 guarantees.

### 6.3 Fact schema (contract level)

An immutable **assertion** is the source material accepted into custody. It may
contain one or more directly supplied facts or produce facts through extraction.
Every resulting fact has a stable Cairn identity and carries: body; scope path;
**provenance** (assertion identity, source actor, source type — agent claim /
verified check / human, evidence reference, and extractor lineage where
applicable); **trust class** (candidate | validated | failed-approach);
**bitemporal fields** (valid-from/valid-to as statements about the world,
recorded-at as immutable ingest time); and an optional invalidation link (what
superseded it, and why). A fact may also have **descriptors**: a subject,
questions it answers and identifiers it names, supplied by its writer or,
later, derived by an authorised pass. Descriptors and derived descriptors are
search keys with their lineage, not claims, and never alter the body.

### 6.4 API surface (v0.1, versioned)

| Operation | Contract |
|---|---|
| `retrieve(scope, query, budget)` | Scope-filtered semantic, graph and enabled exact-evidence retrieval within a token budget; results carry provenance and trust class. Attic candidates are returned only after catalogue reconciliation. Retrieval defaults to `validated`; `candidate` and `failed-approach` require explicit trust filters. Cairn has no special "own run" bypass — consumers express it through paths and filters. |
| `read-evidence(scope, evidence_id)` | Authenticated exact source custody read under the existing retrieve grant. Same-realm ancestor scope and clearance checks precede Attic access; unknown, inaccessible and external-reference evidence share `not_found`. `evidence_pending` is retryable after delay; `evidence_corrupt` is non-retryable. No semantic index is required. |
| `ingest(scope, facts[], provenance)` | Durable, journaled write; lands as candidate unless the caller holds promotion rights. When configured, exact source evidence is also placed in Attic under the catalogue-owned assertion/evidence identity after the same authority and secret screens. Asynchronous extraction is acceptable; the ACK confirms custody, not searchability. |
| `promote(fact_ids[], evidence_ref, target_scope?, target_classification?)` | Creates a new validated fact at the same scope, or at an ancestor scope for widening. It requires evidence and records `derived_from` plus promoting principal; the source is unchanged. Classification is inherited by default and may be raised only when allowed by `write_classifications`; lowering is forbidden in v0.1. Descendant, sibling and cross-realm targets are forbidden. Verification-gated in Drystane. |
| `invalidate(fact_ids[], reason, superseded_by?)` | Ends validity without deletion; history is preserved. |

Drystane distributes live findings through the controller and persists them
through `ingest`; Cairn does not become a scheduler or message broker merely
because the stored fact originated as a finding.

Promotion authorisation requires `retrieve` covering the source fact's exact
scope, including permission to read its trust class, and `promote` covering
the target scope. No `promote` grant on the source is required. A broad target
grant does not permit scanning descendant sources.

Invalidation authorisation requires `invalidate` covering each named fact's
stored scope. The memory surface's `correct` admits one narrower rule for a
principal without it: the principal may supersede facts it ingested itself,
already recorded at the request's evaluation time and still `candidate`, when its live `ingest` grant covers their scope
and permits writing their classification, and `superseded_by` names a live
fact, not one of those named and already recorded, that it also ingested at
exactly that scope in a classification the same grant permits writing.
Validated, failed-approach and promoted facts, and facts another principal
ingested, still require `invalidate`. The allow event names the `ingest` grant
with reason `own_facts_superseded`. The contract `invalidate` operation is
unchanged.

Under the same rule the principal may also withdraw those facts without a
replacement (Operator's ruling, 16 December 2026, I-106): `superseded_by` is
optional, and every condition on the named facts is unchanged. The allow
event then carries the reason `own_facts_withdrawn`. Before this ruling a
withdrawal without a replacement required `invalidate`.

From v2.0.2 (Operator's rulings, 9 December 2026):

- Withdrawing a `validated` fact undoes a promotion, so it requires a live
  `promote` grant covering the fact's stored scope as well as `invalidate`.
  The refusal is the ordinary `authorisation_denied`; the audit reason is
  `invalidate_validated_needs_promote`. The grant is looked for at admission
  and again under the writer lock.
- `superseded_by` may not name one of the facts being invalidated (audit
  reason `superseded_by_self_reference`, or `own_supersession_self_reference`
  under the narrower rule), and it may not name a fact that is itself
  invalidated by the time the writer lock is held
  (`superseded_by_invalidated`). Both are `invalid_request`. Outside the
  narrower rule the second check is made only where the caller also holds
  `invalidate` over the replacement's stored scope, so that the answer never
  tells it whether a fact outside its authority has been withdrawn. A
  principal that holds `invalidate` over both facts when it makes the second
  correction therefore cannot write two corrections that name each other.
  A caller without `invalidate` over the first fact by then still can,
  whether it is a second principal or the same one after its grant over
  that fact ended: refusing the second would disclose the first
  fact's withdrawal to a caller with no standing over it (I-67). Rows of
  either kind, and rows written before the rule, are not refused
  by start-up verification: `cairn verify` reports them under `supersession`
  with the fact identities, and exits 0. They cannot be edited; to restore
  what such a fact said, read its history and remember it again.
- On the memory surface these data refusals are named to the caller, each in
  a failure packet of its own beside the legacy envelope, whose `detail`
  stays closed: `correct`, and `remember` with `supersedes`, answer an already
  invalidated named fact with `detail.reason` `fact_already_invalidated`;
  `propose` answers a target that is neither the source scope nor an
  ancestor of it in the same realm with `detail.reason` `invalid_target` (a
  target equal to the source scope is accepted: accepting such a proposal
  validates the fact where it is); `remember` answers a
  write refused by the fresh-ingest rules below with `detail.reason`
  `invalid_body` or `invalid_validity`. Each is decided only
  after the caller's standing over the fact, or its write grant over the
  source or the scope, is proven. The `/v1` surface keeps the bare `invalid_request`.
- A fresh ingest is refused as `invalid_request` when a fact body holds no
  character other than separators, controls and format characters (audit
  reason `invalid_body`), when it holds a C0 or C1 control other than tab,
  line feed, carriage return and U+0000, or U+202D or U+202E (`invalid_body`),
  or when `observed_at` lies more than one day after the request's evaluation
  time (`invalid_validity`). U+0000 inside a body is still accepted. Rows
  stored before the rule still read back and verify.
- An idempotency key must be an RFC 4122 variant UUID in canonical text; any
  other variant is `idempotency_key_malformed` on every transport. The store
  always required the variant, so such a key previously failed as
  `internal_error`.

From v3.2.0:

- `diagnose` accepts an optional boolean `include_embedding_drift`, default
  false. When it is true the answer carries `embedding_drift`; otherwise the key
  is absent and the answer is exactly as before, a drift hold included.
  `embedding_drift.status` is `held` while semantic search is refused for
  embedding drift; `not_held` while the index does not refuse it; `undetermined`
  while it is refused for another reason; `no_check` where the instance has no
  drift check. Held, `drift_state` (`pending` or `confirmed`), `detected_at`,
  `similarity` and `canary` describe the drift that holds; otherwise all four
  are null. `canary` is a position, never the canary's text. The state is the
  instance's, does not depend on the scope or on any grant, and says nothing
  about stored memory.
- A `recall` with `max_hit_bytes` searches at most 4,194,304 body bytes for
  excerpts. Eligible facts left out at that bound are counted in the new
  `omitted` field `excerpt_skipped`, never in `budget_skipped`. The field is
  absent when there are none, so a `recall` within the bound answers exactly as
  before; the memory surface's `recall`, below, gives the rule.
- A fresh ingest whose `observed_at`, `valid_from` or `valid_to` is an instant
  UTC cannot represent (outside years 1 to 9999) is refused as
  `invalid_validity` too, by the rules above for naming it.
- Text that has no UTF-8 form (a lone surrogate, which JSON can write as an
  escape) is never repeated in a response. On both MCP endpoints a frame whose
  `id`, or any object key, holds one is `invalid_request` before any tool
  runs; a refused `id` is answered as null. A duplicated key that holds one is
  named in `field_path` with the surrogate written as its escape.
- Such text in the `query` of `/v1` `retrieve`, or in the top-level `realm_id`
  of an administration operation or `read-audit-events`, is `invalid_request`,
  where it was `internal_error`. The query is refused only once the `retrieve`
  grant is proven; the realm identifier before any grant is looked at, as every
  malformed one is. Text of this kind in which the secret screen also finds
  something, there or in `create-grant`'s `grant.realm_id`, is
  `invalid_request` too, where it was `internal_error`.
- On both MCP endpoints a frame whose objects and arrays nest more than 128
  deep, the frame itself counted, is `invalid_request` before any tool runs.
  No tool arguments Cairn accepts make the frame nest more than 11 deep.
- On both MCP endpoints a frame with a `result` or `error` member is
  `invalid_request`, whatever else it holds: a call is not also an answer.
- A `recall-page` continuation refuses every field but `scope`, `cursor`,
  `budget` and `limit` as `unknown_field`, whatever its value.
- `invalidate` treats a fact, or a `superseded_by`, recorded after the
  request's evaluation time as one that does not exist: `authorisation_denied`.
  This needs a server clock that is behind that fact's recording time. It holds
  for a retry too, so until the clock passes that time, repeating a committed
  `invalidate` is denied instead of answered from its receipt.
- An `internal_error` on an operation that takes an idempotency key has the
  retry class `same-request`, where it was `never`, once this request has
  committed the caller's write, or may have, or the connection dropped at the
  commit. That holds on every transport, `/v1` included. Repeating the call
  with the same key and the same arguments returns the stored result or
  performs what is missing, and writes nothing twice; until a repeat succeeds
  the write may not be saved, or, for `turn-commit`, only part of it. A repeat
  passes the same checks as any other replay, so it can still be refused, as
  when a grant has been revoked meanwhile. The plaintext of an issued
  credential is not stored, so a repeat that returns the stored result of
  `issue-credential` has none. If the fault is in building the answer the
  repeat can fail in the same way, so a client bounds its repeats. An
  `internal_error` before the commit, for a commit the database refused, after
  a refusal's or a read's audit event, or on any operation without a key stays
  `never`. The code, message and HTTP status do not change.
- An exact repeat of a committed `session-open`, `turn-begin`, `turn-prepare`,
  `turn-abandon`, `visit-issue`, `visit-acknowledge`, `propose` or
  `proposal-reject` returns the stored result even if a content rule added
  since, the secret screen included, would refuse it now (Operator's ruling,
  22 December 2026). `ingest`, `turn-commit` and `proposal-accept` already did.
  Still checked first, on a repeat too: wire shape, the secret screen over the
  request's addressing (the realm, kinds and identifiers of `scope` and
  `target_scope`), authorisation, and that the target scope of `propose` is
  allowed for its source. For `turn-prepare`, `turn-abandon`, `propose` and
  `proposal-reject`, anything but an exact repeat is checked in full, under a
  used key too: content the rules refuse gets that refusal, not
  `idempotency_conflict`, and no digest of it is recorded. A refused request
  stores nothing, so its repeat is checked afresh.

The memory surface's `remember` may supersede in the same call. Each item of
`facts` may carry `supersedes`, the identities (at most 100 in the call, none
named twice) of facts the new fact replaces, and optionally
`supersede_reason`, which is otherwise a fixed reason. In one transaction the
facts are stored and each named fact is invalidated with `superseded_by` set to
the new fact, by the same rules that `correct` with
`scope` equal to the remember's scope applies: retrieve clearance at that scope
over the named facts and the new fact's classification, the named facts at
exactly that scope, `invalidate` over it or the own-supersession rule above,
and one invalidation per fact. Any refusal stores nothing. An unknown fact
and one the caller may not correct remain indistinguishable. After REST or MCP wire
admission, per-item correction shape failures use the same instance-chain
`invalidate` denial, reason and safe fingerprint as scoped `correct`. The
instance chain also records compound-only shape failures as `invalidate`
denials. Across items, a repeated target uses `duplicate_identity` and a
total of more than 100 targets uses `batch_too_large`. Both fingerprint the
combined target IDs in request order. A reason without targets uses
`invalid_supersedes` without a fingerprint. Each superseding fact adds an
`invalidate` allow event after the ingest's allow event, with a separate
mutation identity and server-generated idempotency key, naming the ingest
in `parent_mutation_id`. Each invalidate
mutation owns its receipt and `fact-invalidated` projection work. All commit
in the same transaction. Correct and superseding remember bind correction
standing at admission and revalidate the admitted grant under the writer
lock before any idempotency decision. Before returning a matching stored
remember receipt, the server also checks the original replacement and
predecessor identities under that lock.

Superseding `remember` and scoped `correct` require the same standing over
the predecessors, and a child correction is recorded and replayed as
`correct` records and replays its own. They are not interchangeable request
for request, and this contract does not promise the same public outcome from
both. A successful replay and a
digest conflict are audited under the operation whose key was presented
(`ingest` for `remember`, `invalidate` for `correct`).

Known differences:

- `remember` is also an ingest. It checks its own `ingest` standing at
  admission and again under the writer lock, replays included; `correct`
  makes no such check when the caller holds an `invalidate` grant. With a
  steady clock, if only the `ingest` grant is revoked after admission, a
  `remember` retry is denied with `ingest_grant_not_held` while the same
  scoped `correct` retry by a caller with `invalidate` standing replays.
- They check in a different order. Scoped `correct` checks the saved
  replacement fact at admission and again under the lock. `remember` checks,
  at admission and under the lock and before any idempotency decision, that
  the predecessors are visible and that the pending new fact's scope and
  classification fall within retrieve clearance. It checks the saved
  replacement only when the request matches a stored receipt. Once standing
  passes, a digest conflict is reported before that last check, even when the
  saved replacement was already in the future at admission. So if the clock
  was wound back before admission, a `remember` retry with a changed reason
  returns `idempotency_conflict`, while scoped `correct` is refused at
  admission.
- A retry that changes only the draft's classification is a changed request.
  If a `remember` committed a restricted replacement and is retried under the
  same key with the draft classified internal, and retrieve clearance falls
  to internal under the writer lock while the clock is steady, `ingest`
  standing is intact, the admitted correction grant still authorises the
  retry and the predecessors stay visible, the retry returns
  `idempotency_conflict` on the realm chain. The matching scoped `correct`
  retry returns `authorisation_denied`, recorded as
  `scoped_correction_denied` on the instance chain. A `remember` retry that
  keeps the restricted classification is denied as `correct` is.
- Live grants alone do not keep a predecessor visible when the clock is wound
  back. If the rewind also crosses a predecessor's recording time, `remember`
  can be denied before any conflict is reported.

Three further differences are accepted behaviour. In each, the clock steps
across the stored replacement's recording time between admission and the
writer lock, and the caller holds every grant at admission.

- If `ingest`, retrieve and correction standing stay intact and the
  predecessors are visible at both checks, and the stored replacement becomes
  future at the lock, a changed-body retry of a committed `remember` returns
  `idempotency_conflict`. Scoped `correct` and the same `remember` with an
  absent key return `authorisation_denied`.
- Under the same conditions, if the stored replacement is future at
  admission and visible at the lock, a matching `remember` retry returns its
  receipt. Scoped `correct` refuses at admission.
- If the replacement becomes future at the lock and the admitted
  `invalidate` grant is lost in the same window, while `ingest` and retrieve
  standing survive, the predecessors stay visible and retrieve clearance
  covers the pending replacement, both return `authorisation_denied`. Scoped
  `correct` records `scoped_correction_denied` on the instance chain.
  `remember` records `invalidate_grant_not_held` on the realm chain. If
  retrieve standing is lost as well, both denials can instead be recorded on
  the instance chain.

With `full_receipts` (below) the result then carries `supersessions`, pairing
each such new fact with the facts it superseded; it is absent otherwise, so a remember without
`supersedes` is unchanged, as is the contract `ingest` operation. A disclosed
memory fact (in `recall`, `recall-page`, `history` and `suggest`) carries
`supersedes`, at most 16 identities, sorted, of facts the caller may see that
were invalidated with it as their replacement; absent when there are none, and
counted in the response budget like every other field.
The PostgreSQL reverse index on `(superseded_by, fact_id)` supports
predecessor lookup.

Each item of the memory surface's `remember` `facts` may also carry
descriptors: `subject` (1 to 160 UTF-8 bytes), `questions` (at
most 5, each 8 to 200 bytes, distinct after casefolding) and `identifiers` (at
most 16, each 1 to 128 bytes, no control characters). The canonical JSON of a
fact's descriptors is at most 2,048 bytes. Absent, null and an empty list mean
none. Descriptors are stored with the fact in the same transaction, never
change, and are written by the fact's own writer. Their shape is command
shape: after REST or MCP wire admission and after the `supersedes` shape
checks, so a request that breaks both is refused for its `supersedes`, a
descriptor shape failure, a value of the wrong type included, is refused
before standing with `invalid_request`
and an instance-chain `ingest` denial with reason `invalid_descriptors` and
no fingerprint. Every descriptor string is then screened as fact bodies are,
under the writer lock, with field paths `facts[i].subject`,
`facts[i].questions[j]` and `facts[i].identifiers[j]`; a finding is
`secret_rejected` and stores nothing. The idempotency digest covers
descriptors only when some fact carries them, so a remember without them
keeps its digest. A newly committed `remember` result carries `advice`
only when the request sets `advise` to true (default false): for each new
fact saved without `questions`, its `fact_id` with the closed code
`descriptors_absent`, and `[]` when every new fact has questions. `advise`
is not part of the idempotency digest. The contract `ingest` operation omits
`advice`. A replay returns `advice` as stored, or none if none was.

A successful `remember` returns a short envelope unless the request sets
`full_receipts` to true (default false): `outcome`, `result` with `fact_ids`,
`fact_indexes`, `evidence_id` when evidence was supplied and `advice` when it
applies, and `audit_sequence`, the sequence of this call's event in the
realm's audit chain. With `full_receipts` it returns the common mutation
envelope, whose `result` also carries `fact_indexes`. `full_receipts` is not
part of the idempotency digest and changes nothing that is stored or audited.
Refusals and failures do not depend on it. `fact_indexes` holds, per
`fact_ids` entry, the index of the submitted fact it was saved from, or null
when submitted facts with the same body, validity, descriptors and
`supersedes` leave it unproved. The stored result holds the fact IDs sorted
and not their order, so a replay derives the indexes from the stored facts,
whichever release stored the result. The contract `ingest` operation has
none of these fields.

The stored result of a `remember` with descriptors also records, per
described fact, the SHA-256 of its stored descriptor bytes; it is not part
of the public result. The verifier takes such a record only from an
assertion result whose original audit event is a successful realm `ingest`
naming exactly that result's assertion and facts. It requires every
`fact_descriptors` row to be at its fact's own `recorded_at` and to match
a record exactly, every record to have its row, and `fact_descriptors` row
content to obey the bounds above.
So a row is bound to the ingest whose hash-chained event names its fact.
The digest itself lives in the stored result, which is not hash-chained:
a writer able to rewrite a fact's row and its own ingest's
stored result consistently is not detected. It requires every
`fact_derived_descriptors` row to name a known recipe, hold a legal
descriptor and be bound by exactly one `derive-descriptors` event of its
fact's realm, at the realm's root scope and the row's `recorded_at`,
naming the row's principal, whose digest covers the fact, recipe,
principal and descriptor bytes. `history` lists, in `descriptors`, the
descriptors of each disclosed fact that has any, with their author
(`principal_id`, the fact's assertion principal) and `recorded_at`, after
every other record and within the byte budget; absent when there are none.
Descriptors never appear in a `recall`, `recall-page` or `suggest` hit. The
tables `fact_descriptors` and `fact_derived_descriptors` exist only on
PostgreSQL, and a backup carries them.

The memory surface's `recall` accepts three optional request fields;
any may be absent, and an explicit null is refused as `invalid_request`.
`max_hit_bytes`, 256 to 65,536, caps one hit's body in UTF-8 bytes. A hit
whose body is longer comes in the excerpt form: `excerpt` (`text`, `start`,
`end`) and `body_bytes`, the body's length in UTF-8 bytes, in place of `body`.
Every other hit comes in the body form, exactly as before. The two forms are
closed and exclusive: a hit carries `body`, or `excerpt` with `body_bytes`,
never both and never neither. `text` is the body's bytes from `start` to
`end`, at most `max_hit_bytes` of them, and never splits a UTF-8 sequence. It
is chosen in two steps:

1. Among windows of whole whitespace-separated words that fit the cap, the one
   holding the most distinct content tokens of the query, the earliest on a
   tie. Content tokens follow the lexical-age rule (`cairn.authority.lexical`):
   common words such as "the" are dropped and endings are folded. A fact can
   be eligible without a content token of the query (see the ranking policy
   below). When no
   window holds a content token of the query, the earliest
   window that fits is chosen, which need not start at the body's first
   word: a word longer than the cap belongs to no window.
2. Only when no word of the body fits the cap: the body's first word, cut at
   the last character boundary within the cap, so the excerpt ends inside
   that word. A body of whitespace only yields its opening bytes, cut the
   same way, so the excerpt is whitespace.

A request without `max_hit_bytes` receives every hit with its whole body,
exactly as before. Ranking does not depend on `max_hit_bytes`. The byte
budget counts each hit as returned,
excerpt and all, and a hit that does not fit is still skipped while
lower-ranked hits that fit are returned. An excerpt changes a hit's size by
the JSON-encoded body bytes it leaves out against the fields it adds
(`excerpt` with its offsets, and `body_bytes`), so a cap can increase or
decrease how many hits fit.

To read an excerpted fact whole, call `history` with its `fact_id`. `history`
charges each fact's whole canonical record against its own budget: the body,
JSON-escaped, plus its identifiers, scope, timestamps and attribution, so a
fact costs more than its `body_bytes`. Choose a budget comfortably above
`body_bytes`; if the fact is missing from the result, retry with a larger
budget. At the default of 16,384 bytes a fact whose record is longer is
omitted.

`detail`, whose only value is `brief`, shortens every hit to `fact_id`,
`trust` and `body`, or with `max_hit_bytes` `excerpt` and `body_bytes` for a
longer body (Operator's ruling, 22 December 2026). A brief hit also carries each of
these fields, and only when it applies, so that it cannot pass for more than
it is: `has_disagreement` (always true) when a disagreement that the caller
may see names the fact; `superseded_by` and `invalidated_at` on a predecessor
shown in `history` intent; `valid_from` and `valid_to` when the fact has them,
whether or not the time has passed; and `classification` when it is
`restricted`, absent on any other fact. It leaves out scope, source,
`recorded_at`, `relevance_score` and `supersedes`: read the fact with
`history` for those. `disagreements` and `resolutions` are empty in a brief
response, and the flags stand for them. Everything else in the response is
still there, `semantic_degraded`, `budget_exhausted` and every count in
`omitted` included, counted for the brief answer. `best_skipped_score` then
has no hit score beside it to be compared with. The byte budget counts the
brief records, so more of them fit; ranking and eligibility do not depend on
`detail`. Every `intent` works with it. `recall-page`, `history` and `suggest`
do not accept `detail` and refuse it as `invalid_request`. A request without
`detail` gets the same bytes as before.

Every `recall` response carries `omitted`, counted over eligible facts: those
in scope that the caller may read and that pass `trust_filters` and
`relevant_only`. With `relevant_only` false, facts that do not match the query
are eligible too, whatever their age. `not_returned` counts eligible facts not
returned; `budget_skipped`, how many of those did not fit the budget (when it
is above zero, `budget_exhausted` is true; `budget_exhausted` can also be true
with it at zero when a hit was returned and its relationship context was cut);
and `skipped_higher_ranked` is true when a fact counted in it or in
`excerpt_skipped` ranked above a returned
hit. `folded` lists the identities of at most 16 eligible facts folded as near
duplicates into a higher-ranked hit that this response returns, in ranking
order, and the audit event records them as referenced facts: among the first 64
ranked facts, a fact whose asserting principal is that of a fact kept above
it, where each assertion is itself visible to the caller, and which shares at
least nine tenths of the two facts' combined distinct content tokens and
whose body holds the same negation and modal words as the kept fact's (not,
no, nor, never, none, nothing, nobody, nowhere, neither, without, except, yes,
can, could, will, would, shall, should, may, might, must, with n't read as not
and cannot as can not), so a statement never folds into its negation; two
facts without content tokens fold only when their bodies are identical. Promoted facts are never folded. Every folded fact is counted in `not_returned`, named or not. `subject_capped` counts eligible facts placed
after the tenth hit because three hits above them already share their
subject; they are still returned when the budget allows and are not counted
in `not_returned`. It is always 0 from this server. `best_skipped_score` is
the highest `relevance_score` among the facts counted in `budget_skipped` or
`excerpt_skipped`, the score each would show if returned, and null when there
are none.
Folded facts and predecessors never feed it. Displayed scores never rise down
the ranking and a predecessor shows its successor's score, so when a hit is
returned and `skipped_higher_ranked` is false it is at most the lowest
returned score. It
says how strong the best hit the caller did not see is, compared with those
it did: page on if it is close to the last hit's score. It is not a
probability, and it does not say whether the skipped facts hold an answer.
`excerpt_skipped` is present only when it is above 0: absent means none. Only a
request with `max_hit_bytes` can have any. Such a request searches at most
4,194,304 bytes of bodies for their excerpts, counting each searched body whole. In ranking order, a hit is counted in `budget_skipped`
without a search when the sizes of its record and of its longest word and gap
show that no excerpt of it can fit the remaining budget. Any other hit longer
than the cap is searched if its whole body fits
what is left of the bound, and is otherwise left out and counted in
`excerpt_skipped`, because whether its excerpt fits is not known. Later hits
are still considered. The bound counts bytes, not time, so equal requests over
equal facts get equal answers. It covers 64 bodies of the largest size, more
than the first three hits of a ranking and all the predecessors shown after
them, so no predecessor is left out at it. A fact left out at the bound is in
`not_returned` and does not set `budget_exhausted`. Read it with `recall-page`:
a larger budget does not bring it back, nor does a `recall` without
`max_hit_bytes`, whose budget the whole bodies ranked above it fill first.
The counts and the score cover only facts the caller may read. A predecessor shown in
`history` intent (below) is disclosed but is not an eligible fact: no counter
includes it, and one that does not fit the budget is not shown and sets
`budget_exhausted`. A server older than `folded` and `subject_capped` sends
`omitted` without them, and one older than v3.1.0 sends it without
`best_skipped_score`.

`intent`, one of `current`, `history` or `lookup`, says how to read the query;
an invalid value is refused as `invalid_request`. Without it, the query is read by
fixed rules: a query that holds an identifier and at most six distinct
content tokens, as `cairn.authority.lexical.tokens` computes them, reads as
`lookup`;
otherwise one in which `previous`, `earlier` or `originally` is a
whole word, or `used to` or `changed from` are two adjacent whole words, reads
as `history`; otherwise as `current`. `before` is not a history word (from
v2.0.2): "the last Friday before Christmas" asks for no history. The recall
result's `intent` names the reading used, given or inferred; a server older
than the field omits it. Identifiers are taken from the query
and from each fact's body by fixed patterns: dotted numbers (a leading `v`
ignored), runs of 7 to 40 hexadecimal characters holding a digit and a
letter, `#n`, `PR n`, `pull request n` and `issue n` (leading zeros
ignored), ISO dates that exist in the calendar, and words joined by `.`, `-`,
`_`, `/`, `:` or `@` that hold a letter (a character for which Python's
`str.isalpha` is true), compared casefolded.

- `current`: the ranking described below, nothing more.
- `lookup`: when the query holds an identifier, the facts in the identifier
  list (up to 256, see below) form a first tier ranked before every other
  fact; their scores are at least 0.5 and every other hit's at most 0.5.
  Without an identifier in the query, `lookup` ranks as `current`.
- `history`: as `current`, and each of the first three hits of the ranking,
  taken before the byte budget, is followed by facts it directly superseded
  that pass `trust_filters`: the newest 16 by recorded time, then identity,
  among the 128 lowest-identity facts it directly superseded that are visible
  to the caller under the rule `history` applies to a superseded fact. Each is
  shown once, after its successor, carrying `superseded_by`, the identity of
  that hit, and that hit's `relevance_score`. A predecessor is shown only when
  its successor is returned and the predecessor fits the budget.
  `superseded_by` appears on no other hit.

Recall's ranking policy is named in `policy`: `fused/v2` when PostgreSQL's
staged semantic source answered, which supplies pooled whole-body grades (an
answer holding none is still `fused/v2`, and its vector list then scores
nothing), and `fused/v1` otherwise: no semantic source, a degraded one, a
source that answers members only, or any other source. Both fuse up to three lists, each computed over the facts in
scope that the caller may read and that pass `trust_filters`, and each
keeping ranks up to 256 (facts sharing a rank are kept together):
identifiers, active when the query has one; body words, active when the
query has a content token (BM25 over the caller's facts when semantic
evidence is present, otherwise a count of shared content tokens); and body
vectors, active when semantic evidence is present. A fact's descriptors
take part in ranking on the `fused/v2` path, read only for the facts the
caller may read and that pass `trust_filters`: author and derived
descriptors alike, their
identifiers join the fact's identifier keys, and their subjects and
questions join the fact's body-words document, so BM25 there reads body
and descriptors as one text, with statistics over every such fact,
described or not. On every other path (`fused/v1`, degraded, members only)
no descriptor is read and ranking is exactly as for a store without
descriptors. When the query has a content token and some such fact has a
subject or question, the string names body words "over body and
descriptors" and a descriptor-words list that orders nothing and
confers no eligibility of its own (the label is kept for
clients that check the string against a closed set);
when the query has an identifier and some such fact has descriptor
identifiers, it names the identifier list "identifiers (body and
descriptors)". Otherwise the string is the one without descriptors. A
descriptor whose subject and questions repeat another of the same fact's
(an author descriptor and an identical derived one) adds its identifiers
only.
Question vectors are not read by ranking. Descriptor text never appears in
a hit and spends no budget. `fused/v2` fuses by a
convex combination of each list's score over its best (shared identifier
keys, BM25, and the pooled grade), weighted as the string states; a fact
best in every list that scores scores 1. `fused/v2` keeps two vector lists
apart. The body-vector list's 256 places (clause-graded facts and pooled
members) decide membership and eligibility. Scoring uses the 256 best pooled
whole-body grades among the facts the caller may read, chosen by grade
quantised to millionths, then newest, then identity: a fact's vector score
is its pooled grade less the lowest retained grade, over the best less that
lowest grade. With fewer than 256 pooled grades the lowest retained one is
the floor and scores 0; when every retained grade is equal, each scores in
full. `fused/v1` fuses by
reciprocal rank (k 60, equal weights). Ties go to the newer fact, then
the lower identity. The string names the lists active for the request (a
list can be active and hold no hit) and the identifier tier when it
applies. With `relevant_only` true, a fact is eligible only if
it shares an identifier with the query, is a graded fact or member of the
semantic evidence (on PostgreSQL, only if it holds one of the body-vector
list's 256 places), or shares a word with the query. On the `fused/v2`
path the word must be a content token of the query held by at most 20
percent of the facts the caller may read that pass `trust_filters`, or by
at most 50 of them when that is more, counted once per fact over its
body-words document (body and descriptors together). On `fused/v1` any raw
word counts when a grading semantic source answered; otherwise a content
token does. The filter is therefore broad:
the ranking and the byte budget decide what a caller sees. `relevance_score` is the displayed
score in [0, 1], and it does not rise down the hits of a `recall` response.

`recall-page` takes no `intent` and reads the query by the fixed rules
above. It folds nothing and shows no predecessors. The request and response
shapes of `history` and `suggest` are unchanged. `suggest`'s retrieval
candidates are ranked as `recall` ranks them, so which of those it returns
can differ from earlier servers.

`recall-page` returns whole fact records and never skips a fact record to fit
its byte budget; its own default for `relevant_only` is true. Each page checks again
that each fact it lists is still readable by the caller.
A record larger than its budget is refused with `page_budget_too_small` and
its `minimum_budget`. It freezes at most 4,096 eligible facts:
`selection_complete` false means more were eligible, and those beyond the
first 4,096 cannot be paged. Rewording the query does not reduce eligibility
when `relevant_only` is false, since every fact in scope is then eligible.
To try to narrow it, repeat the first page's request at the same scope without the
cursor and change one thing only: set `relevant_only` true if it was false;
or, to narrow by trust, drop at least one of the trust classes already
allowed while keeping at least one. That is a fresh search with a stricter
filter: on `fused/v2` a token's 20 percent limit is counted over the facts
allowed, so the eligible set can shrink, stay the same or grow. Keep `trust_filters` as it
was otherwise:
omitting it, or sending an empty list, allows every class. When a page
reports `facts_remaining` true without a `next_cursor`, no continuation
cursor is available: repeat the first page's request without the cursor.

Declassification is not a v0.1 operation. It requires a separately designed
and audited capability before it may be introduced.

### 6.5 Guarantees Cairn makes (and tests in its own suite)

1. No retrieval ever crosses sibling scopes (contamination test — the `@ottogin1` scenario is a named regression test).
2. No fact exists without provenance and a trust class.
3. Validated facts are traceable to evidence; failed approaches remain retrievable *as failures*.
4. Secrets are rejected at ingest (pattern + policy screens); Cairn is not a route around secret policy.
5. Point-in-time queries answer "what did we believe at time T" (bitemporal recall).
6. Every index hit is reconciled against the authoritative catalogue before it
   is returned; a stale or compromised retrieval index cannot widen scope or
   trust.
7. Every enabled Attic hit is reconciled against the authoritative catalogue;
   an exact-evidence lookup cannot widen scope, classification or trust, and
   secret material is rejected before Attic custody.

### 6.6 Scope conformance contract

Cairn maintains one normative, machine-readable scenario corpus. Each scenario
defines its initial principals, grants and facts; the request; the expected
result and stable reason code; and the expected audit evidence. Every supported
transport must run every applicable scenario through its real external
interface against a fresh real catalogue. REST and MCP therefore prove the
same security contract. Transport-specific schema, framing and error-mapping
tests are additional and cannot substitute for the shared corpus.

The corpus has eight mandatory scenario families, each covering allowed and
adversarial paths where meaningful:

1. authentication and grant evaluation;
2. scope syntax, realm root handling, ancestry and realm isolation;
3. trust filters and classification clearance;
4. ingest, promotion and invalidation authority;
5. grant creation, delegation, expiry and revocation;
6. reconciliation of hostile or stale index results against the catalogue;
7. audit visibility, completeness, atomicity and hash-chain verification; and
8. exact-evidence custody and hostile Attic-result reconciliation when the
   Attic adapter is enabled.

The deliberately non-networked bootstrap path has a separate procedural
conformance test.

`INDEX-01`–`INDEX-04` use a controlled hostile-index adapter inside a fully
started Cairn instance. The external transport, authentication, grant
enforcement and PostgreSQL catalogue remain in use while the test adapter
returns deterministic forbidden or stale identities. Each release also runs
an integration smoke test against the supported production index; that
smoke test cannot replace the deterministic attack cases.

Conformance runs use dedicated, explicitly configured Cairn instances, never
the productive Cairn. Each instance has its own catalogue, custody journal,
index adapter or endpoint, credential store, bind endpoints, instance identity
and optional seed dataset. Multiple instances may run concurrently on one
host. An explicit client configuration selects the transport endpoint,
credential reference and expected instance identity; no global configuration
registry or service discovery is required. Fixture loading or reset is allowed
only when the server is explicitly in test mode and its identity matches the
client configuration. A productive endpoint, including a Cloudflare-gated MCP
endpoint, is never an implicit conformance default.

The following named scenarios are the minimum v0.1 matrix:

| ID | Required proof |
|---|---|
| `AUTH-01` | A valid credential and matching operation grant permit the request. |
| `AUTH-02` | An absent credential is denied. |
| `AUTH-03` | An unknown credential is denied without revealing whether a principal or grant exists. |
| `AUTH-04` | An expired credential is denied. |
| `AUTH-05` | An expired grant is denied. |
| `AUTH-06` | A revoked grant is denied. |
| `AUTH-07` | A valid credential without the requested operation is denied. |
| `SCOPE-01` | Exact-scope and inherited-ancestor facts are returned. |
| `SCOPE-02` | A descendant grant cannot query an ancestor scope directly. |
| `SCOPE-03` | Sibling facts are not returned. |
| `SCOPE-04` | Descendant facts are not returned. |
| `SCOPE-05` | Cross-realm facts are not returned or disclosed. |
| `SCOPE-06` | Realm-root writes and promotions require an explicit root grant. |
| `SCOPE-07` | Malformed realm, kind and segment identifiers are rejected. |
| `SCOPE-08` | A 16-segment path is accepted and a 17-segment path is rejected. |
| `TRUST-01` | Default retrieval returns validated facts only. |
| `TRUST-02` | Candidate and failed-approach facts require their explicit filters. |
| `TRUST-03` | Facts above read clearance are not returned or disclosed. |
| `TRUST-04` | An ingest without classification is rejected. |
| `TRUST-05` | A custom classification is rejected. |
| `TRUST-06` | Suspected secret material is rejected rather than classified. |
| `MUT-01` | Authorised ingest and invalidation preserve provenance and history. |
| `MUT-02` | Replaying an idempotency identity creates no duplicate assertion, fact or mutation. |
| `MUT-03` | Same-scope promotion creates a validated derived fact and leaves the source unchanged. |
| `MUT-04` | Ancestor promotion creates a validated derived fact and leaves the source unchanged. |
| `MUT-05` | Promotion without evidence is rejected. |
| `MUT-06` | Promotion without source `retrieve` authority is rejected. |
| `MUT-07` | Promotion without target `promote` authority is rejected. |
| `MUT-08` | Descendant, sibling and cross-realm promotion targets are rejected. |
| `MUT-09` | A classification raise outside `write_classifications` is rejected. |
| `MUT-10` | Every classification-lowering promotion is rejected. |
| `GRANT-01` | A grant created wholly within its delegation envelope succeeds. |
| `GRANT-02` | Scope-prefix delegation beyond the envelope is rejected. |
| `GRANT-03` | Operation delegation beyond the envelope is rejected. |
| `GRANT-04` | Read-clearance delegation beyond the envelope is rejected. |
| `GRANT-05` | Write-classification delegation beyond the envelope is rejected. |
| `GRANT-06` | A delegated expiry later than the manager grant is rejected. |
| `GRANT-07` | Delegation of `grant-manage` is rejected. |
| `GRANT-08` | A grant issuer may revoke its issued grant. |
| `GRANT-09` | A realm-root grant manager may perform recovery revocation. |
| `GRANT-10` | Any other revocation attempt is rejected. |
| `INDEX-01` | Hostile sibling, descendant and cross-realm index hits are discarded. |
| `INDEX-02` | Hostile candidate or failed-approach hits absent explicit filters are discarded. |
| `INDEX-03` | Hostile hits above read clearance are discarded. |
| `INDEX-04` | Stale hits for invalidated or unknown catalogue identities are discarded. |
| `EVIDENCE-01` | An authorised exact-evidence hit at the requested scope or an ancestor is returned with its catalogue provenance. |
| `EVIDENCE-02` | Sibling, descendant and cross-realm Attic hits are discarded without disclosure. |
| `EVIDENCE-03` | Unknown, stale and above-clearance Attic hits are discarded. |
| `EVIDENCE-04` | Suspected secret material is rejected before any durable Attic write. |
| `AUDIT-01` | Allowed, denied and failed attempts all create the required event before response. |
| `AUDIT-02` | `audit-read` exposes only events at its prefix and descendants. |
| `AUDIT-03` | Audit events and results omit all prohibited content. |
| `AUDIT-04` | A failed authorised mutation leaves neither a mutation nor an orphan audit event. |
| `AUDIT-05` | The intact hash chain verifies and a modified, removed or reordered event is detected. |
| `BOOT-01` | Bootstrap succeeds for an empty realm and creates explicit root grants. |
| `BOOT-02` | Bootstrap refuses a non-empty realm. |
| `BOOT-03` | Credential material is emitted once and only its verifier remains stored. |
| `BOOT-04` | Local grant-management recovery is non-delegable and fully audited. |

Acceptance is zero-tolerance. Every applicable named network scenario must
pass through both REST and MCP with the exact expected outcome, stable reason
code, side effects and audit evidence. Skips, expected failures and security
waivers are not permitted. The local bootstrap procedures and
production-index integration smoke test must also pass. Each run emits a
machine-readable report identifying the build, contract and corpus hashes,
non-secret instance identity, transport, scenario outcomes and evidence. Any
failure blocks the Cairn release and M1 exit.
