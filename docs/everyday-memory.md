# Everyday memory command

`cairn-memory` is an explicit Linux/WSL command using Cairn's public memory
client. It does not discover a server, run a model, keep a local memory store,
install a host integration or capture arbitrary conversations. Native Windows
execution is not claimed; the Windows relay is a separate integration.

Install the project in the default Python 3.14 environment using its locked
dependencies. From this checkout, run `uv run --locked cairn-memory --help`.
Every command also has standalone help, requiring neither a profile nor stdin:

```sh
uv run --locked cairn-memory remember --help
uv run --locked cairn-memory suggest --help
```

## Explicit connection profile

Provide a regular JSON file and a separate protected credential file. Paths are
not followed through symlinks. A relative credential path resolves against the
profile's directory. The credential is never a command-line argument.

```json
{
  "schema": "cairn.memory-profile/v1",
  "endpoint": "http://127.0.0.1:8123",
  "expected_instance_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  "scope": {
    "realm": "synthetic",
    "segments": [{"kind": "job", "identifier": "example"}]
  },
  "classification": "internal",
  "credential_file": "credentials/token",
  "session_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
}
```

Replace example identifiers with your explicitly selected test instance and
session. The optional fixed `session_id` is required for arrival, acknowledgement,
remember, status, resume and abandon. No command generates or updates it.
Profile configuration is not a transcript or retry spool.

Only protected remote HTTPS or permitted numeric loopback HTTP endpoints are
accepted. HTTP uses a 10-second timeout for each connect/read/write/pool phase,
no ambient proxies or credential discovery, and no redirects. The credential
is read immediately before constructing the client.

Every invocation diagnoses the expected instance before content calls. A valid
handshake reports current grants, not a promise that a later operation is
authorised. Session operations retain their accepted expected-instance,
principal, exact-scope and classification guards; the server reauthorises reads,
writes and replays. Preflight alone does not rule out replacement between calls.

## Grant requirements

`check` is a diagnostic operation. Its `status: "ready"` result means that the
expected instance and credential were accepted and at least one reported
permission is available; its `permissions.retrieve` and
`permissions.ingest` values report the currently evaluated grants for the
profile's exact scope and classification. It does not assert that every command
is authorised, reserve either grant, or turn a retrieve grant into a write
grant.

`recall` and other ordinary reads need a covering `retrieve` grant with enough
read clearance. `arrive` is different: it opens or replays a session and issues
a visit before it reads the briefing. It therefore requires both a covering
`retrieve` grant and an `ingest` grant whose writable classifications include
the profile classification, each covering the profile's exact scope. The same
pair is required for `remember`, which opens/replays the session and persists a
turn, and for acknowledgement and other session mutations. A retrieve-only
principal can pass `check` with `permissions.retrieve: true` and still receive
`authorisation_denied` from `arrive` at `session-open`.

Inspect both booleans before choosing a command, then handle a later denial as
authoritative: grants can be revoked or changed between the diagnostic and the
operation.

## Command inputs

Invocation: `cairn-memory --profile PATH [--human] COMMAND`.
Content is one UTF-8 JSON object on stdin, maximum 1,048,576 bytes. Unknown or
duplicate keys, authority overrides, malformed JSON, invalid UTF-8 and nonfinite
numbers fail locally. Numeric fields reject booleans. No supplied field may be
null except observation timestamps, `replaces_turn_id`, `superseded_by` and
`proposal-list`'s `after` cursor.

All IDs use canonical lowercase UUID strings; session/turn/attempt/visit IDs
use RFC UUIDs and non-proposal fact IDs use UUIDv4. Proposal commands accept
every canonical UUID version/variant for reference IDs and cursors. Mutation
keys require the RFC variant, with no version restriction (including UUIDv5).
Text limits are UTF-8 bytes. Query is
1..8192 bytes; ordinary budget is 1..1,048,576, default 16384. Reasons are
1..4096 bytes. Fact arrays must contain distinct IDs.

| Command | Required stdin keys | Optional keys |
| --- | --- | --- |
| check | No stdin read | None |
| browse | No stdin read; needs a terminal | None (see [Browsing in a terminal](#browsing-in-a-terminal)) |
| arrive | query | budget, history_fact_ids (0..8 UUIDv4) |
| recall | query | budget, relevant_only (boolean; default true) |
| recall-page | Exactly one: query or cursor | With query: order, time_basis (newest/oldest only), relevant_only (default true), budget, limit (1..100; default 20). With cursor: budget, limit only |
| evidence-window | evidence_id (UUIDv4, e.g. a recall-page source_evidence_id) | At most one of query (literal terms) or start (UTF-8 byte offset, default 0); budget (default 16384). Continue with start: next_start_byte |
| acknowledge-visit | visit_id | None |
| remember | turn_id, attempt_id, response, observations | replaces_turn_id |
| status | None | turn_id |
| resume | turn_id | None |
| abandon | turn_id, reason | None |
| history | fact_id | budget |
| correct | fact_ids (1..100 UUIDv4), reason, idempotency_key | superseded_by (UUIDv4) |
| disagree | left_fact_id, right_fact_id (distinct UUIDv4), reason, idempotency_key | none |
| suggest | Exactly one: observation or fact_ids | budget, limit |
| propose | proposal_id, source_fact_id, target_scope, reason, idempotency_key | None |
| proposal-list | None | limit (1..100; default 50), after (UUID or null) |
| proposal-read | proposal_id | None |
| proposal-accept | proposal_id, evidence_id, target_classification, idempotency_key | None |
| proposal-reject | proposal_id, reason, idempotency_key | None |

`status` accepts empty or whitespace-only stdin as `{}`. A terminal stdin also
means `{}`, without waiting for a document. Other content commands reject empty
input. `status` never opens a session. `check` never reads stdin.

`remember` imports an already completed checkpoint. Response is a string of
0..32768 bytes. Observations are an array of 0..8 objects with exactly `body`
(1..4096 bytes) and optional `valid_from`, `valid_to`, `observed_at`. Timestamps
must have the canonical UTC form `2026-09-10T12:00:00.000000Z`; offsets, shortened
fractions and local-time interpretation are refused. When both validity bounds
are present, `valid_from < valid_to`. All observation times must agree, including
absence/null: mixing an explicit `observed_at` and an absent one is invalid.
The complete canonical preparation envelope, including fixed context, must fit
73,728 bytes. Escaped control characters can exceed that bound despite fitting
the individual text limits. Shape/time/byte checks run before session mutations;
server screening and transaction-time authority still apply.

```sh
printf '%s\n' '{"query":"current work"}' |
  cairn-memory --profile /tmp/cairn-synthetic-profile.json arrive

printf '%s\n' '{"query":"new topic","relevant_only":true}' |
  cairn-memory --profile /tmp/cairn-synthetic-profile.json recall

printf '%s\n' '{"turn_id":"11111111-1111-4111-8111-111111111111","attempt_id":"22222222-2222-4222-8222-222222222222","response":"Measured the port.","observations":[{"body":"The build uses port 8123."}]}' |
  cairn-memory --profile /tmp/cairn-synthetic-profile.json remember

printf '%s\n' '{"turn_id":"11111111-1111-4111-8111-111111111111"}' |
  cairn-memory --profile /tmp/cairn-synthetic-profile.json resume
```

These shell examples contain synthetic literal input. Integrations should pass
JSON through a pipe or stdin API, never interpolate model text into shell code.

## Visits, custody and recovery

`arrive` opens/replays the configured session and issues a fresh server visit
before briefing reads. It never acknowledges it, including after partial output
or failure. Send `acknowledge-visit` explicitly after consuming the briefing.
Topic-change `recall` performs ordinary recall only: no open, visit, acknowledgement
or checkpoint movement. Briefings are selected views, not exhaustive change logs.

`remember` opens/replays the session, begins/replays the explicit turn/attempt,
always submits the supplied immutable preparation, then delegates recovery and
custody to `DurableMemorySession.resume`. A replayed begin does not bypass a
changed-output conflict. The final output is checked against the held preparation.
No command invokes `run_turn` or a model callback. This completed-output import
does not claim that an external host's generation was durably begun beforehand.

`prepared` confirms stored output, not fact custody. Only validated committed
custody receipts mean saved. Operational mutation receipts, acknowledgement and
preparation must never be presented as saved facts. Empty observations produce
`skipped`. Candidate trust, attribution, omissions, degradation and unconfirmed
searchability remain visible in returned client values.

A started-only turn is interrupted or still running. `resume` cannot recover its
lost output or regenerate it. If preparation was not confirmed, resubmit the
IDENTICAL completed checkpoint with the same session/turn/attempt identities.
Alternatively, explicitly abandon the unprepared turn and use new turn/attempt
IDs with `replaces_turn_id` referring to it. Prepared output cannot be abandoned.
Lost commit acknowledgements are reconciled through actual stored custody.

### Reading the result without losing the thread

Every successful JSON output has a `result` object. For an ordinary return:

1. Run `check` and inspect `result.status`, `instance_id`, `principal_id`,
   `scope` and `permissions` before sending content.
2. Run `arrive`. Start with `result.briefing.summary`: each entry has an
   `excerpt`, `fact_id`, source attribution, trust and a reference into the
   evidence packet. Read `warnings`, `failures`, omissions and the referenced
   evidence before presenting a short briefing. The summary is selected memory,
   not an exhaustive list of unfinished work.
3. After consuming the briefing, pass
   `result.visit.snapshot.visit_id` as `acknowledge-visit`'s `visit_id`.
   The visit ID is **not** directly under `result.visit`.
4. For `remember` or `resume`, inspect `result.state` together with
   `result.persistence`. Confirmed fact IDs are under
   `result.persistence.result.fact_ids` when committed custody is present.
   Never extract these fields blindly from an error, prepared or skipped result.
5. For `recall` and `history`, the evidence is under `result.data`:
   respectively `hits`, or `facts` and `corrections`.

An ordinary conversation departure does not require a new Cairn session ID.
Keep the selected profile's identity when continuing that durable session,
including after a client/server restart. A deliberately new `session_id` starts
new visit history: it can retrieve authorised existing facts, but its first
briefing reports `previous_visit_unknown`, even if another session acknowledged
an earlier visit. Do not interpret that warning as lost facts or as evidence of
an earlier-session change baseline.

`--human` currently pretty-prints the complete JSON; it does not produce a
short prose briefing. An agent should present the selected excerpts concisely,
retain fact references and candidate attribution, and surface material omissions
or failures. It should not paste the entire packet into ordinary conversation.

An empty `recall` result means no selected matches, not that nothing was saved.
Likewise, `semantic_degraded: false` alone does not establish that a semantic
backend is enabled. A lexical-only configuration can return that flag. Check
the explicitly provisioned backend before claiming paraphrase support; use a
literal phrase from the remembered subject for an explicit lexical fallback.

### Stable operation keys

Let N be UUID `4e14ee38-0e14-5069-8d36-502c18b1c324` and all interpolated IDs be
their canonical string form:

```python
begin_key = uuid5(N, f"daily-cli:v1:begin:{session_id}:{turn_id}:{attempt_id}")
prepare_key = uuid5(N, f"daily-cli:v1:prepare:{session_id}:{turn_id}:{attempt_id}")
custody_key = uuid5(N, f"{session_id}:{turn_id}")  # accepted remember_key
```

The durable client owns open, commit, abandonment and acknowledgement keys:
`uuid5(N, f"durable:{operation}:{session_id}:{identity}")`, with operation/identity
`open`/literal `None`, `commit`/turn ID, `abandon`/turn ID and `acknowledge`/visit ID.
Each arrival obtains a fresh visit key through the durable client. `correct`
passes the caller's explicit idempotency key unchanged.

Keys never include response, observations, predecessor or reason. Changing a
payload under the same identities must exercise the normal digest conflict.
There are no automatic content retries or alternative ingestion keys.

## Suggestions and corrections

`suggest` is read-only. Supply exactly one observation string of 1..4096 bytes
or a `fact_ids` array of 1..8 distinct UUIDv4 IDs. Optional `budget` is 1..65536
(default 16384); `limit` is 1..16 (default 8). An idempotency key, extra authority
fields, both input modes, or an empty mode is invalid.

```sh
printf '%s\n' '{"observation":"The build uses port 8123.","budget":16384,"limit":8}' |
  cairn-memory --profile /tmp/cairn-synthetic-profile.json suggest
```

Output preserves every frozen public result field: items, budget consumption,
exhaustion, semantic degradation, policy, source and untrusted-data label. Items
retain kind, facts, reason, match basis, corrections and disagreements, including
attribution and provenance. Empty suggestions do not prove duplicates are absent.
No suggestion triggers a mutation. Any follow-up correction is a separate explicit
command with its own authority and idempotency key. Correction remains restricted
to the profile's exact scope, even under broad credentials, and retains history.
Correction normally needs `invalidate`. A profile with only `retrieve` and
`ingest` may still supersede candidate facts it remembered itself, provided
`superseded_by` names a different live fact it also remembered at the same
scope, both facts are already recorded, and its `ingest` grant still permits
writing both classifications. It may also withdraw such a fact without a
replacement. It cannot correct anyone else's fact, nor a promoted, validated
or failed-approach one: those need `invalidate`.
Correction does not require a session ID. If its acknowledgement is lost or an
`internal_error` leaves the mutation unconfirmed (exit 3), resubmit the IDENTICAL
correction with the SAME explicit `idempotency_key` and all original fields,
including fact IDs, reason and any replacement. Exact replay confirms the
original correction without another mutation. Session `status`/`resume` cannot
reconcile corrections; do not generate a fresh key to recover one.

## Explicit disagreement, not resolution

After reading a suggestion, `disagree` is a separate explicitly authorised action,
never an automatic follow-up. It requires current ingest authority and readable
facts; the profile fixes scope and classification. No session is required.
Supply exactly two distinct canonical UUIDv4 fact IDs, a reason of 1..4096 UTF-8
bytes, and a caller-owned stable canonical RFC-variant idempotency key of any
version, including v5. Read `cairn-memory disagree --help` first.

```sh
printf '%s\n' '{"left_fact_id":"11111111-1111-4111-8111-111111111111","right_fact_id":"22222222-2222-4222-8222-222222222222","reason":"These batch-size claims disagree","idempotency_key":"33333333-3333-5333-8333-333333333333"}' |
  cairn-memory --profile /tmp/cairn-synthetic-profile.json disagree
```

Replace illustrative identities with the caller's actual facts and stable key.
Only the committed/replayed receipt confirms the relationship; neither fact is
corrected, invalidated, resolved or assigned new trust. A separate bounded
`history` read exposes readable relationship, reason and attribution. Receipt
digest/context checks detect inconsistent responses, not cryptographic authenticity.

Input validation precedes credentials; expected-instance diagnosis precedes content
but reserves no authority. Definite refusal is exit 2. Operational preflight is
exit 4. Only dispatched uncertainty is exit 3, with recovery token
`resubmit_identical_disagree_same_idempotency_key_and_fields`: resubmit the identical
operation, key and all original fields in the same profile scope/instance. No
automatic retry, fresh key or session `status`/`resume`. Output failure is exit 4
and retains any confirmed committed stage; recover that receipt by identical
same-key replay. No post-success read is required to claim the receipt's outcome.

## Explicit proposals and publication

The five proposal commands require no session. The profile fixes the source
scope and expected instance; stdin cannot override either. Reads never accept a
proposal implicitly and reject `idempotency_key`. Mutations require a caller-owned
stable key: a canonical lower-case hyphenated RFC 4122 variant UUID, with no
version restriction (UUIDv5 is valid), as mutation idempotency requires. Non-RFC variants,
including nil and all-`f` UUIDs, are not mutation keys. Proposal and source IDs
are separate references; their admission rules do not define legal mutation
keys. Keep the original input document for recovery. The command neither
generates a key nor retries automatically.

`propose` records one source fact for possible reuse at the same scope or an
ancestor in the same realm. `target_scope` uses the profile's client shape:
`{"realm":"acme","segments":[{"kind":"repository","identifier":"cairn"}]}`.
Realm/kind are lowercase ASCII identifiers of 1..63 characters; segment identifiers
are canonical ASCII of 1..255 characters; at most 16 segments are allowed. Invalid
shape, foreign realms, siblings and descendants fail before network access.
Proposal and rejection reasons must contain 1..4096 UTF-8 bytes.

For example, save this inert JSON in `proposal.json`, replacing the illustrative
source ID with a real readable fact ID and choosing explicit stable identities:

```json
{
  "proposal_id": "11111111-1111-5111-8111-111111111111",
  "source_fact_id": "22222222-2222-4222-8222-222222222222",
  "target_scope": {"realm": "acme", "segments": []},
  "reason": "Useful beyond this repository",
  "idempotency_key": "33333333-3333-5333-8333-333333333333"
}
```

```sh
cairn-memory --profile ./memory-profile.json propose < proposal.json
printf '%s\n' '{"limit":20,"after":null}' |
  cairn-memory --profile ./memory-profile.json proposal-list
printf '%s\n' '{"proposal_id":"11111111-1111-5111-8111-111111111111"}' |
  cairn-memory --profile ./memory-profile.json proposal-read
```

To accept, supply that `proposal_id`, an existing `evidence_id`, an explicit
`target_classification` (`public`, `internal` or `restricted`) and a separate
stable `idempotency_key`. This is the explicit publication decision; the server
checks current source/target authority, evidence and classification rules.
To reject, supply `proposal_id`, `reason` and a separate stable key. Neither
operation removes source history. Subsequent reads and replays remain subject
to current authority; a successful preflight does not reserve permission.

Successful mutation output contains the actual `committed` or `replayed` outcome
and receipts. `ProposalRecorded` renders as a result containing `proposal_id`:
it confirms only proposal/decision persistence, **not publication**.
Only `FactsPromoted` confirms publication, rendering `promotions` as source/derived
ID pairs and the actual `evidence_id`. Read/list decision references may be null;
the CLI preserves them without guessing a hidden identity or the reason it is hidden.

On exit 3 after a dispatched proposal mutation, the recovery field is exactly one of:

- `resubmit_identical_propose_same_idempotency_key_and_fields`
- `resubmit_identical_proposal-accept_same_idempotency_key_and_fields`
- `resubmit_identical_proposal-reject_same_idempotency_key_and_fields`

Resubmit the **identical named operation**, with the **same key and all original
fields**, from the same profile scope/instance. For the example, rerun the same
`propose < proposal.json` command. Never replace the key, switch to acceptance,
or use session `status`/`resume` to reconcile a proposal. A replay returns the
original receipt without another publication. A failed acceptance pre-read or
connection preflight has not dispatched the mutation: operational failures there
exit 4 without a mutation-recovery instruction. Confirmed refusals exit 2.

A legal public proposal page can exceed the CLI's unchanged output bound.
That returns exit 4 with no partial JSON and no mutation; request a smaller
`limit` with the same `after` cursor. There is no silent page truncation.

## Browsing in a terminal

`cairn-memory --profile PATH browse` is an interactive terminal browser for a
human. It uses Python's standard `curses` on a Linux or WSL terminal and reads
no stdin JSON. If stdin or stdout is not a terminal it exits 2 with
`terminal_required` before reading the profile. It runs the same expected
instance diagnosis as `check` first.

The list shows current facts at the profile scope and its ancestors, newest
recorded first, 50 per `recall-page` request, continuing with the cursor as
you scroll. recall-page always needs a query, so the browser sends a fixed
placeholder with `order: newest`, `time_basis: recorded` and
`relevant_only: false`; in that mode the query neither selects nor ranks.
Invalidated facts are not listed (use `history`). One listing snapshot holds
at most 4096 facts; beyond that the header shows `selection incomplete`, so
search to narrow it. A search uses relevance order with `relevant_only: true`.
Each row shows a trust marker (`[C]` candidate, `[V]` validated, `[F]` failed
approach), followed by `!` for a fact with a disagreement or an invalidated
one, the recorded time and the body's first line; `^` marks a fact
inherited from an ancestor scope, and `*` the marked fact.

On a terminal with colour, validated rows are green and failed approaches red;
a candidate keeps the terminal's own colour. A row marked `!`, and the detail
or history line that explains it, is magenta in place of the trust colour. The `*` mark is
bold cyan, failures and unresolved writes are bold red, and the heading of a
confirm screen is bold magenta. Colour never says anything that the text does
not. Set `NO_COLOR=1` to turn it off.

| Key | List | Detail | Evidence |
| --- | --- | --- | --- |
| Up/Down, `k`/`j` | Move | Scroll | Scroll |
| PgUp/PgDn | Page | Page | Page |
| `g`/`G`, Home/End | First/last (`G` loads further pages) | Top/end | Top/end |
| Enter | Open detail | | |
| `/` | Search; an empty query returns to the newest listing | | |
| `f` | Cycle filter all, candidate, validated | | |
| `r` | Refresh from a new snapshot | | |
| `p` | Promote the selected candidate | Promote this candidate | |
| `m` | Mark the selected fact (again clears) | Mark this fact | |
| `x` | Correct (invalidate) the selected fact | Correct this fact | |
| `X` | Correct, superseded by the marked fact | The same for this fact | |
| `d` | Disagree: the marked fact against the selected one | The same for this fact | |
| `P` | Open pending proposals | | |
| `s` | Suggestions for the selected fact | Suggestions for this fact | |
| `c` | Connection and grants | | |
| `S` | Session commands | | |
| `e` | | Open source evidence | |
| `n`/`b` | | | Next/previous window |
| Esc, Backspace | | Back to list | Back to detail |
| `q` | Quit | Back | Back |

Ctrl-C quits from any view. The trust filter is applied by the client to the
pages already fetched; it fetches up to ten further pages per keypress to fill
the view. The memory API accepts trust and author filters, but the everyday client
does not expose them yet.

Detail shows the whole body wrapped, `fact_id`, trust, classification, scope,
source type and principal, recorded and source-claimed times, validity,
invalidation, `derived_from`, `promoted_by`, the promotion evidence and the
fact's source evidence, plus the corrections, disagreements, resolutions and
other facts that a `history` read discloses. `e` opens the source evidence
through `evidence-window`, 16384 bytes at a time, continuing at
`next_start_byte`. All memory and evidence text is untrusted data: control,
format and line-separator characters are drawn as visible escapes such as
`\x1b`, never sent to the terminal.

The footers show only the keys the current grants and the selected fact
allow. The list footer leaves out the movement keys; on a narrower terminal it
also leaves out Enter, `r`, `f`, `/`, `c`, `S` and `s`, in that order, until the
other bindings fit, and the detail footer leaves out its scroll keys first.
Every footer fits in 80 columns.

### Pending proposals

`P` opens a read-only view of the pending proposals at the profile scope,
through `proposal-list`, 50 per request. `proposal-list` returns proposals in
every state, ordered by proposal ID rather than by time; the browser shows only
the pending ones and fetches up to ten further pages per keypress to fill the
view. The pages are not a snapshot across requests, which the header states;
`r` starts the listing again. The header also counts the proposals left out
because a stored reason is damaged. Each row shows the recorded time, the
state, the target scope, the start of the source fact ID and the first line of
the proposal's reason. The movement keys work as in the list, and Esc, Backspace
or `q` return to the list.

Enter reads the selected proposal again through `proposal-read` and shows its
ID, state, scope, target scope, source fact with its trust and invalidation,
classification, proposer, recorded time, mutation ID, the whole reason wrapped
and any decision recorded since the listing. The scroll keys move through it;
Esc, Backspace or `q` return to the proposals. The view never accepts a
proposal; `x` rejects a pending one, as described below. `proposal-list` needs a covering `retrieve` grant; when
`check` reports no `retrieve`, `P` shows `proposals not permitted for this
profile` and sends nothing. If the server refuses the listing or the first
request fails, the view shows them as unavailable with the failure code; a
failed later page marks the listing incomplete, and a failed read stays on the
proposals with the failure code. Proposal reasons are untrusted text and are escaped like memory text.

### Suggestions

`s` asks `suggest` for the selected fact in the list, or the open fact in
detail, with that one fact ID, a budget of 16384 and at most 8 suggestions.
Each suggestion shows its kind (exact or possible duplicate, possible
correction, related disagreement), its match basis and Cairn's fixed
explanation, then each fact involved with its ID, trust, scope, recorded and
invalidation times and its whole body, and any recorded correction or
disagreement with its reason. The view also shows the budget consumed and
whether the budget was exhausted or semantic recall was degraded. Bodies and
reasons are untrusted text and are escaped like memory text. The scroll keys
move through the view; Esc, Backspace or `q` return to where it was opened.
The browser never acts on a suggestion: it does not correct, record a
disagreement or save anything. An empty result says so, and does not prove
there are no duplicates. A refused or failed request shows the failure code,
never an empty result. `suggest` needs `retrieve`; without it `s` shows
`suggestions not permitted for this profile`.

### Connection and grants

`c` shows what `check` reports: the status, the server's evaluation time, the
instance ID, product version, contract identity and both contract digests, the
authenticated principal and its kind, the scope and classification, and the
`retrieve`, `ingest`, `promote` and `invalidate` permissions at that exact
scope and classification. Below them it states which browser functions those
grants make available: suggestions and proposals need `retrieve`, promotion
needs `ingest` and `promote`, correction needs `invalidate`, disagreement needs
`retrieve` and `ingest`, and proposal rejection needs `retrieve` (Cairn also
checks `promote` at the proposal's target scope). It never shows the credential. Opening the view
runs the diagnosis again, and `r` repeats it; a successful reading also
updates which functions the browser offers. If a reading fails, the view shows
the failure code above the last successful result, which keeps its own
evaluation time. Grants can change at any moment, and Cairn checks every
request again regardless of what the view shows.

### Promotion from the browser

`p` is offered only when `check` reports both `ingest` and `promote` for the
profile, because the browser uses the existing explicit proposal path:
`propose` records a proposal at the profile scope, then `proposal-accept`
publishes it. Otherwise it shows `promotion not permitted for this profile`.
It is not offered for facts that are already validated, and it is refused for
facts inherited from an ancestor scope and for facts without source evidence.
The browser never submits an external evidence reference.

Promotion asks for a required reason (1..4096 UTF-8 bytes) and then shows what
will happen: the same scope, the inherited classification, and the fact's own
source evidence as the evidence. Only `y` proceeds; Esc or `n` cancels
without sending anything. The scroll keys move through a long confirmation
or outcome screen while the prompt stays pinned at the bottom. The source fact is unchanged; Cairn derives a new
validated fact, whose ID the browser shows from the `FactsPromoted` receipt.

Each attempt has a fresh proposal ID and two fresh idempotency keys, fixed for
that attempt. A confirmed refusal reports that nothing was promoted, and says
so if the proposal itself was recorded and remains pending. When a dispatched
mutation's outcome is unknown, the browser does not report a promotion; it
shows every recovery identity and `R` resubmits the identical operations with
the same keys, which replays rather than duplicates. Only a `FactsPromoted`
receipt for that attempt resolves it: a retry that fails or is refused keeps
the earlier outcome unknown. While one is unknown, `p` reopens it instead of
starting another promotion. Quitting with an unknown
outcome exits 3 and writes the content-free identities to stderr, with
recovery `resubmit_identical_propose_then_proposal-accept_same_idempotency_keys_and_fields`.
The reason is not repeated there; resubmit it exactly as entered.

### Correcting, disagreeing and rejecting from the browser

Three more writes follow the same pattern as promotion. Each needs a typed
reason (1..4096 UTF-8 bytes; the input accepts nothing longer), then a confirm
screen that shows exactly what will be sent, and is sent only when you press
`y` there. Esc at the reason, or Esc or `n` on the confirm screen, cancels
and sends nothing. The browser never repeats a write by itself.

- `x` corrects the selected or open fact through `correct`: Cairn invalidates
  it and keeps its history. `X` does the same with `superseded_by` set to the
  marked fact. The reason screen for `x` says so, and names the marked fact
  when there is one. The browser corrects one fact at a time (the command
  accepts up to 100), only at the profile's exact scope, and not a fact that is
  already invalidated. Both need `invalidate`.
- `d` records a disagreement through `disagree` between the marked fact (left)
  and the selected or open fact (right). Both must be at the profile's exact
  scope. Neither fact is changed, invalidated or re-trusted. It needs
  `retrieve` and `ingest`.
- In the pending proposals list or a proposal's detail, `x` rejects that
  proposal through `proposal-reject`. The browser reads the proposal again
  after you enter the reason; if it is no longer pending, it says so and sends
  nothing. Nothing is published and the source fact is not invalidated. It
  needs `retrieve`; Cairn also checks `promote` at the proposal's target scope,
  which `check` does not evaluate, so a refusal is possible even when `x` is
  offered.

The second fact is always one you chose: `m` marks the selected or open fact,
the row shows `*` and the header shows the mark, and `m` on the marked fact
clears it. `x` ignores the mark; only `X` and `d` use it, and both refuse when
nothing is marked, when the marked fact is the same fact, or when its ID is
not a canonical UUIDv4. When a write's grant is missing from `check`, its key
is left out of the footer and pressing it shows, for example, `correction not
permitted for this profile`.

The confirm screen shows the operation, every fact or proposal ID in full with
the first line of the fact body or proposal reason (untrusted text, escaped),
the reason, the scope (and for a rejection the target scope; for a
disagreement the classification), and the idempotency key. The key is created
once per attempt and reused for every retry of it.

The outcome screen reports success only from a receipt: the receipt outcome
(`committed`, or `replayed` for a resubmission), the mutation ID, the audit
event and its time, and for a correction the invalidation time or for a
disagreement the relationship ID. After a success the browser reloads the
list, or the pending proposals after a rejection, and clears the mark. A
confirmed refusal shows its failure code and that nothing was changed; a
request that was never sent says so and `R` may send it with the same key.

When the outcome is unknown (the request may have reached Cairn but no answer
came back), the screen says so and reports neither success nor failure. It
shows the identities and the reason, and `R` resubmits the identical request
with the same key, which replays rather than duplicates. Only a receipt for
that attempt resolves it; a retry that is refused or not sent leaves it
unknown. While it is unknown, any new write, promotion included, reopens it.
The classification follows the command line: a correction is unknown on any
transport, internal or proxy failure, while a disagreement or rejection is
unknown only once its own request was sent. Quitting with an unknown outcome
exits 3 and writes to stderr, for each such write, the exact command (for
example `cairn-memory --profile PATH correct`) and its stdin JSON with the
same IDs and idempotency key, under `corrections`, `disagreements` or
`proposal_rejections`, with recovery
`resubmit_identical_correction_same_idempotency_key_and_fields`,
`resubmit_identical_disagree_same_idempotency_key_and_fields` or
`resubmit_identical_proposal-reject_same_idempotency_key_and_fields`. The
reason is not repeated there: copy it from the outcome screen before quitting
and resubmit it exactly as entered.

### Session commands from the browser

`S` opens the session view, the home of the six session commands. They use
the profile's `session_id` and call the same client sequence, input checks
and exit classification as `cairn-memory arrive`, `acknowledge-visit`,
`remember`, `status`, `resume` and `abandon`. A profile without a
`session_id` gets a view that says the session commands are unavailable and
why (the command line refuses them with `session_id_required`), and offers
none of them.

| Key | Session view |
| --- | --- |
| `r` | Read `status` again (also read on opening) |
| `a` | `arrive`: type a query, confirm, read the briefing |
| `v` | `acknowledge-visit` for the visit shown in the view |
| `w` | `remember`: type observations and a response, confirm |
| `u` | `resume` the turn shown in the view |
| `b` | `abandon` the turn shown in the view, with a reason |
| Up/Down, `k`/`j`, PgUp/PgDn, `g`/`G` | Scroll |
| Esc, Backspace, `q` | Back to the list |

`status` is the only session command sent without a confirm screen: it reads
the session (`session-read`) and opens nothing. It needs `retrieve`. Once this
browser has sent a checkpoint, it reads `status` for that turn (as `status`
with `turn_id` does); before that, for the session alone, which reports the
session state but not a turn's, and does not report a visit ID. The view
shows what it reports: the state, the turn and attempt IDs of the turn it
reports, the turn count and prepared bytes, the visit ID, visit watermark and
time, the acknowledged watermark and time, whether a committed custody receipt
is present, and the number of stored observations (stored output is not fact
custody). A failed read shows its code and no older status.

Every other session command changes session state, needs `retrieve` and
`ingest` as `check` reports them, and is sent only after `y` on a confirm
screen that shows everything that will be sent; Esc or `n` cancels and sends
nothing. Cairn checks every request again.

- `arrive` asks for a query (1..8192 UTF-8 bytes) and uses the default budget
  and no history fact IDs. The confirm screen says that it will open or
  replay the session and issue a visit. The result screen shows the briefing
  (warnings, failures, the selected summary with attribution and trust, and
  the counts of recall hits, history packets and change references) and
  states that the visit is NOT acknowledged. Each arrival issues a fresh
  visit, so there is no resubmission key.
- `acknowledge-visit` is never automatic. `v` offers the visit this browser's
  own arrival just issued, otherwise a visit ID that `status` reports, if it
  reports one. The result is an operational receipt; it saves no facts.
- `remember` asks for one observation body per entry (1..4096 bytes); Enter on
  an empty line ends the list, and the eighth entry ends it by itself. Zero
  observations are allowed. Then it asks for the response (0..32768 bytes,
  may be empty). The browser does not offer the optional observation
  timestamps or `replaces_turn_id`; use the command line for those. It
  generates `turn_id` and `attempt_id` once, when the checkpoint is created,
  and the confirm screen shows them, the response and every observation in
  full, and the turn-begin and turn-prepare keys.
- `resume` and `abandon` act on the turn shown in the view: this browser's
  unresolved or latest checkpoint, otherwise a turn that `status` reports, if
  it reports one. For any other turn, use the command line. Both
  are confirmed; `abandon` also needs a reason (1..4096 bytes). Abandoning
  fences only an unprepared started turn; Cairn refuses it for prepared or
  completed output.

The outcome of `remember` and `resume` uses the command line's own states and
never claims more:

- Saved only when the turn is committed with a committed custody receipt; the
  screen shows the fact IDs and the custody key. Saved facts are candidates,
  and their searchability is not confirmed.
- Skipped when there were no observations: no facts were saved.
- Prepared means Cairn holds the output, but fact custody is not confirmed;
  nothing is reported as saved, and `u` resumes the same turn to commit it.
- Interrupted means the turn is started only; resume cannot recover lost
  output, so resubmit the identical checkpoint (`R`) or abandon the turn.
- Abandoned means the turn was abandoned and nothing was saved.

Acknowledgement, abandonment and the visit are operational receipts and are
never presented as saved facts. A confirmed refusal shows its code and the
last confirmed stage.

When an outcome is unknown, the screen says so and reports neither success
nor failure. For a checkpoint, `R` resubmits it identically (same turn and
attempt IDs, response and observations) and `u` resumes the same turn; for
`resume`, `acknowledge-visit` and `abandon`, `R` resubmits with the same
identities. Only a settled outcome for that turn or visit resolves it.
After a saved checkpoint the browser reloads the list; after every session
command it reads `status` again. Quitting with an unknown outcome exits 3 and
writes, under `checkpoints`, `resumes`, `acknowledgements`, `abandonments` or
`arrivals`, the exact command and stdin JSON with the command line's recovery
value: `resubmit_identical_checkpoint_same_identities` names `remember` with
the same `turn_id` and `attempt_id`, and
`status_then_resume_without_regeneration` names `resume` with the same
`turn_id` (or `status`, for an arrival). The command line reports an
unconfirmed acknowledgement or abandonment as exit 4 without a recovery
value; the browser keeps it unknown, as
`resubmit_identical_acknowledge-visit_same_visit_id` or
`resubmit_identical_abandon_same_turn_id_and_reason`. The response,
observations and reason are not repeated there. The outcome screen of an
unresolved checkpoint shows the response and every observation in full, and
that of an abandonment its reason: copy them before quitting and resubmit
them exactly as entered.

## Output and exit codes

Default output is one complete bounded `cairn.memory-command/v1` JSON envelope
with `command` and `result`. `--human` produces pretty JSON with the same fields.
Returned scope segments use client `identifier` naming. Treat recalled content
as untrusted data. Output is fully serialised before stdout is written, with a
1,048,576-byte total cap; a large accepted retrieval budget may still produce an
output-size failure once JSON escaping and envelope overhead are included.

| Exit | Meaning |
| --- | --- |
| 0 | Completed command; successful status read of any state; resume committed/skipped |
| 2 | Invalid input, confirmed refusal, or resume of an abandoned turn |
| 3 | Interrupted/prepared recovery or unconfirmed content mutation |
| 4 | Ordinary operational/read/preflight/output failure |

Errors go to stderr as safe structured JSON with operation and last confirmed
stage. No raw HTTP body, exception traceback, credential or submitted content is
included. Fresh read/preflight transport errors are 4, not ambiguous saves.
For a safe server `internal_error`, reads/preflight return 4; an unconfirmed
content mutation returns 3 because that error does not prove absence of an effect.
Once this invocation knows preparation is durable, a failed recovery preserves that
pending work as 3. A commit can ingest successfully before terminal recording
is denied, so a denial code alone cannot prove custody did not happen.

After known committed custody, rendering, stdout or flush failure is 4 and the
minimal stderr diagnostic retains `committed`. It does not relabel confirmed
custody as an unconfirmed save. Broken stdout causes no further mutation or
acknowledgement. For session custody, status/resume remains available through a
fresh process. For proposals, `committed` describes the confirmed operation,
not necessarily publication; resubmit the identical named operation with the
same key/fields to recover its receipt. The CLI performs no post-success read.

## Verification boundary

The CLI's focused tests use actual synthetic ASGI/catalogue operations and fresh
CLI/server processes. They inspect real fact IDs, receipt identity, visit state
and catalogue inventory. Crash probes cover begin, preparation, actual ingest
before terminal recording and committed response loss. No provider or productive
system is needed for those custody checks. Installed subscribed-host workflow
acceptance and real semantic retrieval quality are separate coordinated gates;
CLI tests alone do not establish them.
