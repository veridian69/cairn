# Cairn client guide

**Last updated:** 24 December 2026.

This guide is for software calling one Cairn v0.1 instance through REST or
MCP. Operators deploying or backing up an instance should use the
[deployment](operations/deployment.md) and
[backup and restore](operations/backup-restore.md) runbooks instead.

## Pin the contract

The generated contracts are the wire authority:

| Surface | Artefact | SHA-256 |
| --- | --- | --- |
| REST | [`contracts/cairn-openapi-v1.json`](../contracts/cairn-openapi-v1.json) | `a02bf436a2be0441845d8c80e83b63647994ea44b2253f3a7f93930bd2a0e283` |
| MCP | [`contracts/cairn-mcp-tools-v1.json`](../contracts/cairn-mcp-tools-v1.json) | `bcba6e4f815e0b8e6418e882af715877633d98d8593c0512a4388bd5ea54999c` |

Verify a checkout before generating a client or accepting its schemas:

```sh
(cd contracts && sha256sum -c cairn-openapi-v1.json.sha256 cairn-mcp-tools-v1.json.sha256)
```

An authenticated `GET /v1/instance` returns `contract_identity`,
`contract_digest`, `mcp_contract_digest`, `product_version` and `instance_id`.
Compare both served digests with the files above before sending data. A client
should also pin the expected instance UUID: a valid credential presented to
the wrong Cairn is still the wrong destination.

The REST base path is `/v1`; the direct Streamable HTTP MCP endpoint is
`POST /v1/mcp`. TLS is mandatory outside numeric loopback. Cairn does not
terminate TLS itself, perform OAuth discovery or expose an anonymous `/v1`
operation.

## Moving to the memory v2 surface

Cairn v2.0.6 and every v3 release serve memory under `/memory/v2` (MCP at
`/memory/v2/mcp`, contract identity `cairn.memory/v2`). A client still
pointing to `/memory/v1` receives 404. The core contract remains at `/v1`.

From v2.0.6 to v3.2.0 the core digests are identical; v3.3.0 changes both,
for the [audit-event schema](#audit-events-from-v330), and v3.4.0 changes the core
OpenAPI for the refusal `body_timeout`. Update any pins
for the regenerated [memory REST](../contracts/cairn-memory-openapi-v2.json)
and [memory MCP](../contracts/cairn-memory-mcp-tools-v2.json) contracts.
When moving from a release that only serves memory v1, also check the
core `/v1` digests. A strict reader of audit events must accept pages that
mix `cairn.audit/v1`, `cairn.audit/v2` and, from v3.3.0, `cairn.audit/v3`
events. See the
[mixed audit page check below](#upgrade-order-for-memory-predecessors).
Hooks and scripts that send question-shaped recall queries must reword them
as statements or send `as_given`.
The [shared-memory client guide](shared-memory-client.md#memory-tool-calls)
covers capture, exact retries, ranked recall and how to read a full excerpted hit.

Before changing the memory endpoint, list every caller that names it: REST and
MCP clients, each relay (`upstream_url` or the configured upstream), each
browser or desktop connector URL, host hooks and scripts, and each Garden's
diagnose endpoint. An edge or proxy rule written for the `/memory/` prefix
already matches `/memory/v2`. A connector that stores its URL must be
reconfigured, and may ask to authorise again. A Garden installed and managed
by `cairn-install` has no in-place move to the v2 surface (see "Move Garden
to the memory v2 surface" in the
[managed Garden guide](operations/managed-garden.md)), and a Garden of this
release refuses a configuration that names `/memory/v1/diagnose`: do not
start with a Garden that has no way across. Once the new server is up, an
authenticated `POST /memory/v2/diagnose` returns `contract_identity`
`cairn.memory/v2`, and `POST /memory/v1/recall` returns 404.

Take and verify a [PostgreSQL backup bundle](operations/backup-restore.md)
with v2.0.6 before upgrading. The PostgreSQL schema is the same in v2.0.6,
v3.0.x and v3.1.x. v3.2.0 has a later one, and v3.3.0 a later one again, which
v3.4.0 and v3.6.0 keep; each of the two
refuses an older catalogue until `cairn store migrate` has run with Cairn stopped (see
[Upgrading across a schema version](operations/postgres-store.md#upgrading-across-a-schema-version));
earlier releases refuse a migrated catalogue. Once v3 writes a
`cairn.audit/v2` event, a release that only reads `cairn.audit/v1` refuses the
catalogue at startup. v3.2.0 refuses a catalogue that v3.3.0 has migrated as
`catalogue_schema_ahead`, before it reads any event: the catalogue is not
damaged, but it has no way back to an earlier release. To return to one,
restore the pre-upgrade bundle with its original version in a replacement
database, then restore the previous caller URLs and pins.
Retain the upgraded database until the replacement passes its checks.
The restored database contains the data as it stood at the backup boundary.
Follow the
[v2.0.6 backup and restore guide](https://github.com/veridian69/cairn/blob/v2.0.6/docs/operations/backup-restore.md)
for the commands in that release.

## Audit events from v3.3.0

The published `AuditEvent` schema has a third version, `cairn.audit/v3`. It has
every key of `cairn.audit/v2` and `custody_digest`, 64 lowercase hexadecimal
characters. Every committed `ingest`, `promote` and `invalidate` that v3.3.0
or later writes is version three, a superseding `remember` and its corrections
included. The first start of v3.3.0 or later on a catalogue with older writes
also adds one `system` event with action `bind-custody` to each realm that has
them. Its `custody_digest` covers those writes, and it lists no IDs.
Replays, denials and reads keep versions one and two. Versions one and two are
unchanged, and older events stay as they are, so one page can hold all three.

A client that validates the closed schema of an earlier release rejects the
entire page at its first version-three event. Upgrade strict REST and MCP
`read-audit-events` clients before the server.

The schema is also stricter about versions one and two: lowercase UUIDs,
version four except for a caller's `idempotency_key`; no repeated IDs in an
array; evidence fields only where the action allows them; 64 zeroes as the
first `previous_hash` of a chain; and the syntax of labels, codes and scopes. Cairn never accepted an event that breaks these
rules, so no stored event is newly refused. A reader that generates test
events may need to correct them. The
[contract](specs/cairn-v0.1-contract.md) lists the few checks that a schema
cannot state.

## Upgrade order for memory predecessors

The client-first order below applies between builds serving the same
memory surface version. From an earlier release that serves memory v1,
move as above, then run the after-upgrade checks below.

Upgrade REST and MCP memory clients first to accept hits with and without
`supersedes`. Upgrade strict REST and MCP `read-audit-events` clients at the
same time to accept pages mixing `cairn.audit/v1` and `cairn.audit/v2`. A
client pinned to the previous closed audit schema rejects the entire page
at its first v2 event. While the old server is still serving, check
`recall`, `recall-page`, `history`, `suggest` and `read-audit-events`
through the upgraded clients. Prepare the store as described below, then
upgrade the server and repeat the checks on a replacement made by ordinary
`correct` and on one made by a superseding `remember`, including a mixed
audit page. The page from the superseding `remember` holds the second v2
shape: an `invalidate` event whose `parent_mutation_id` is the ingest's
`mutation_id` and whose `referenced_fact_ids` is empty. If clients pin
contract digests,
verify the served digests and switch the configured pins when the server
changes.

Any old client that validates the closed hit schema will reject these reads
when a hit lists visible predecessors, even if ordinary `correct` created the
link before the upgrade. Existing writes, including plain `remember` and
`correct`, still accept their old requests. `correct` returns its old receipt
shape, while `remember` returns a short receipt as described below. Operator accepted this breaking transition on 3 December 2026 in place of
version negotiation.

Descriptors (`subject`, `questions`, `identifiers` on `remember`) change two
more reads. Upgrade the same clients to accept a `history` response with and
without `descriptors`, and a `remember` result with and without `advice`.
A newly committed `remember` result carries `advice` only when the
request sets `advise` to true, naming each new fact saved without
`questions` with `descriptors_absent`, or `[]` when every new fact has
questions; a replay returns `advice` as stored, or none if none was. An older server refuses a request that sends `advise`, as an
unknown field. A successful result can be up to about 40 KB at the
largest legal batch, so raise any 16 KiB read limit for it. A replay of
a plain `remember` committed before `advise` existed still carries
`advice`, so an old client that validates the closed receipt schema fails
its check on it although the facts were saved; do not let such a client
retry with a new key. A `history` that discloses a fact with
descriptors is likewise rejected by an old client that validates the closed
history schema. After upgrading the server, check `remember` with
and without descriptors and `history` of a fact that has them through the
upgraded clients. Operator accepted both breaking changes on 4 December 2026.

For an existing PostgreSQL database on the v2.0.6 baseline, keep the verified
pre-upgrade bundle, migrate the catalogue as above when moving to v3.2.0 or
later, and follow the server and caller rollback order above. A database made
against an earlier preview baseline can be refused with
`catalogue_definition_mismatch`. See
[Schema versions](operations/postgres-store.md#schema-versions) for baseline
compatibility and the
[PostgreSQL store setup](operations/postgres-dba.md#provision-a-team-postgresql-database-for-cairn)
for a fresh database.

### Short `remember` receipts

A `remember` request that sends no new field is accepted as before, but its
success envelope is now short: `outcome`, `result` and `audit_sequence`, with
`fact_ids` and `fact_indexes` in `result`, `evidence_id` only when
`evidence_payload` was sent and `advice` only as described above. To get
`mutation_receipt`, `audit_receipt`, `result.assertion_id`,
`result.supersessions` and an `evidence_id` that is null when there is none,
send `full_receipts: true`. Refusals and failures are unchanged, and so are
the other operations and `/v1/ingest`.

A client that validates the closed success schema has to change in one of two
ways, and rejects every successful `remember` until it does, although the
facts were saved. Do not let it retry with a new key.

- To keep reading the receipts: send `full_receipts: true` and accept the new
  `result.fact_indexes`.
- Otherwise: accept the short envelope. Accept the old one too while any
  server is still on an earlier release.

An older server refuses `full_receipts` as an unknown field, before it saves
anything or uses the key, so the same key can be sent again without the
field. The Python client does this by itself, so it still upgrades first.
Any other client should start sending the field after the server upgrade.

`fact_indexes[i]` is the position in the request's `facts` that `fact_ids[i]`
was saved from. It is null when the request held several identical facts
(same body, validity, descriptors and `supersedes`), since nothing then says
which is which. An earlier release does not send the field, and its
`fact_ids` are in no useful order. A replay carries the indexes too, for
writes committed by an earlier release as well: the server matches the saved
facts to the request, because the stored result does not hold the order.

`audit_sequence` is this call's event in the realm's audit chain. A caller
with `audit-read` gets that event, with its `mutation_id`, `command_digest`
and `event_id`, from `POST /v1/read-audit-events` with `after_sequence` one
lower and `limit` 1. No operation looks a write up by `mutation_id`. A caller
without `audit-read` repeats the call with the same key and
`full_receipts: true`: it is outside the idempotency digest, so the result is
a replay with the original `mutation_receipt`. The `audit_receipt` of a
replay, like its `audit_sequence`, is the replay's own event.

### The recall response shape

The client-first order at the top of this section covers it. Every `recall`
response from the upgraded server carries `omitted`: `not_returned`,
`budget_skipped` and `skipped_higher_ranked`, counted over facts the caller
may read. An old client that validates the closed recall packet rejects every
`recall` once the server is upgraded, so upgrade clients first; an upgraded
client accepts packets with and without `omitted`. Recall also accepts two
optional request fields, `max_hit_bytes` (256 to 65,536) and `intent`
(`current`, `history` or `lookup`; its effect is described below); send
either only with a value, since an explicit null is refused. Only a request that
sends `max_hit_bytes` can receive a hit with `excerpt` and `body_bytes` in
place of `body`; without it every hit keeps its old shape. `recall-page`,
`history` and `suggest` are unchanged. After the server upgrade, also check
one `recall` with `max_hit_bytes` against a memory longer than the cap. Operator
accepted this break for the same release line on 3 December 2026.

From v3.4.0 the `policy` of `recall` and `recall-page` holds only the family and
the active lists, for example `fused/v2: body words, body vectors`. A client that
checks for the `fused/v1` or `fused/v2` prefix, as Cairn's own do, needs no change;
one that compares the whole string does. `suggest` keeps the full string.

The fused ranking changes recall again. `policy` strings of `recall` and
`recall-page` move to the `fused/v1` family, which names the lists active for
the request (for `recall-page`, the policy its first page computed); `suggest`'s `policy`, when it is not null, is a `fused/v1`
string, that of its last internal recall. `relevance_score` is the displayed score in
[0, 1], and it does not rise down the hits of a `recall` response. A client that validates the closed
set of policy strings in `suggest` refuses the new strings, so upgrade clients
first; an upgraded client accepts the `fused/v1` strings and every earlier
one. `omitted` gains `folded`, the identities of up to 16 near duplicates left
out, and `subject_capped`, a count that is always 0 from this server; an
upgraded client requires both on a `fused/v1` packet and refuses them, and
`superseded_by`, under an earlier policy. From v3.6 the
length normalisation named in those strings is `b 0.4` where it was `b 0.75`:
the same rule applies, so upgrade clients first; an upgraded client accepts
both, and a client before v3.6 refuses a `suggest` answer from a v3.6 server
with `invalid_response`. `recall` and `recall-page` are not affected. The same
holds for one more `suggest` string: from a server with
`semantic.statement_vectors` on, a `fused/v2` policy names "body vectors (pooled
cosine, the best 512 raised half-way to their best statement, depth 256)" where it otherwise
names "body vectors (pooled cosine, depth 256)". The 512 are the request's best,
shared equally among its partitions. A client that does not know the
string refuses it with `invalid_response`, so upgrade clients before you turn the
setting on; an upgraded client accepts both. A `recall` whose
`intent` is `history`, or whose query reads as history without one, may
return predecessors of its first three ranked hits, each with `superseded_by` and
an `invalidated_at`; an old client that validates the closed hit schema
refuses such a packet, and a client that shows hits as current facts should
mark them. `lookup` is for queries about an identifier. When PostgreSQL's
staged semantic source answered, the policy is in the `fused/v2` family (a
convex fusion of normalised scores, body vectors scored by pooled whole-body
grade); otherwise, still `fused/v1`. A client older than `fused/v2` treats a
`fused/v2` packet as a legacy one: its `recall` validation refuses the
packet's `omitted`, whose `folded` and `subject_capped` keys a legacy packet
may not carry (`object_fields`), and its `suggest` check refuses the unknown
policy string. Upgrade clients first. A `fused/v2` client older than
descriptors on the read side accepts a `recall` packet whose policy names
descriptors (its check is the `fused/v2` prefix), but its `suggest` check,
a closed set of strings, refuses such a policy as unknown. Only a
`fused/v2` policy can name descriptors: it names body words "over body and
descriptors" when the query has a content token and some fact the caller
may read has a descriptor subject or question, and "identifiers (body and
descriptors)" when the query has an identifier and some such fact has
descriptor identifiers; otherwise it is the earlier string. `recall-page` folds nothing and shows no predecessors. The
request and response shapes of `history`, `recall-page` and `suggest` are
unchanged; `suggest`'s retrieval candidates are ranked as `recall` ranks
them, so which of those it returns can differ from earlier servers. After the
server upgrade, check one `recall` with `intent` `history` on a corrected
fact and one `suggest` through the upgraded clients.

From v3.1.0, `recall`'s `omitted` always carries `best_skipped_score`: the
highest `relevance_score` among the facts counted in `budget_skipped`, or
null when that count is 0. Use it to compare the best hit you did not see
with the ones you did, and page on with `recall-page` if it is close to your
last hit's score. It is not a probability and does not say whether an answer
was skipped. This break has no safe order, so upgrade the server and its
Python clients together. A v3.0.x client validates the closed `omitted`
object and refuses every `recall` from a v3.1.0 server (`object_fields`). A
v3.1.0 client requires the field on every `fused/v1` and `fused/v2` packet,
so it refuses every `recall` from a v3.0.x server, and it enforces the
field's rules: null exactly when nothing was skipped, otherwise a number in
[0, 1], and, when a hit is returned and `skipped_higher_ranked` is false, no
higher than the lowest returned score. Legacy packets are unchanged: they may not carry the field.
After the upgrade, check one
`recall` with a budget too small for every hit through the upgraded clients.

From v3.2.0, `diagnose` shows the embedding drift state to a caller that sends
`include_embedding_drift` `true`. This sets no upgrade order. Without that
field the answer keeps its shape in every state, so a v3.1.x Python client,
Garden and installer still accept it while semantic search is held for drift. A
server before v3.2.0 refuses the field (`invalid_request`, `unknown_field`), so
send it only to a server that has it; the Python client does not send it unless
asked. See [the client guide](shared-memory-client.md#embedding-drift-state).

From v3.2.0, one `recall` with `max_hit_bytes` searches at most 4,194,304 body
bytes to choose excerpts. When that leaves eligible facts out, `omitted`
carries `excerpt_skipped`, how many; absent means none. It takes megabytes of
long bodies in one ranking to reach. These facts are not in `budget_skipped`,
and `best_skipped_score` and `skipped_higher_ranked` cover them too. Read them
with `recall-page`: neither a larger budget nor a `recall` without
`max_hit_bytes` brings them back. The field sets no upgrade order: every
other `recall` keeps its shape, and a v3.1.x client refuses only a packet that carries the field (`object_fields`), which it can
avoid by not sending `max_hit_bytes`. A client from v3.2.0 accepts both.
`suggest` never sends `max_hit_bytes`, so the bound does not affect it.

From v3.3.0, `recall` and the first `recall-page` accept
`source_principal_ids`, an author filter of up to 16 principal IDs. This sets
no upgrade order: no response field changes, a client that does not send it is
answered as before, and an older server refuses it (`invalid_request`,
`unknown_field`). See
[the client guide](shared-memory-client.md#ranked-recall-recall).

From v3.3.0, `omitted` carries `unreadable` when a stored fact body in scope is
damaged: how many such facts were left out. Absent means none. The field sets
no upgrade order: an earlier client refuses only a packet that carries it
(`object_fields`), and an earlier server fails that `recall` altogether.
`recall-page` has no new field and reports `selection_complete` false.

From v3.5.0, a `proposal-list` page carries `unreadable` when the stored reason
of a proposal, or of its rejection, is damaged: how many such proposals of the
page were left out. Absent means none. The field sets no upgrade order: a
strict client from before v3.5.0 refuses only a page that has it
(`object_fields`), and an earlier server fails that `proposal-list` altogether.

Also from v3.3.0, an excerpt starts and ends at a sentence, paragraph or list
line boundary when one is near its edges, and otherwise between words as
before. Its fields and limits are unchanged, so it sets no upgrade order. An
excerpt that looks complete can still leave out a warning before or after it.

Also from v3.3.0, a path with a trailing slash answers HTTP 404 (`not_found`
under `/v1` and `/memory/v2`) where it used to redirect, except `/v1/mcp/`,
which still redirects to `/v1/mcp`. On both MCP endpoints a request whose
`Accept` does not list `application/json`, or, except for `initialize`, whose
`MCP-Protocol-Version` is not supported, is now an `invalid_request` JSON-RPC
error with HTTP 400 that carries the Cairn failure and the request's `id`; the
first used to be HTTP 406.

From v3.4.0, a request body that is silent for 30 seconds before it is complete
is refused as `invalid_request` with rule `body_timeout`, `field_path` `body`
and retry `never`, and the connection is closed. Under `/v1` and `/memory/v2`
that is HTTP 408; on both MCP endpoints it is a JSON-RPC error with HTTP 400
and a null `id`. Such a request used to stay open for as long as the client did.
Each received chunk starts the 30 seconds again, so a slow upload is not refused.
A client that checks `rule` against a closed list must add `body_timeout`.

From v3.5.0, every answer sent before Cairn has read the whole request body
carries `Connection: close`: a 401, 404, 405, 413 or 415, for example, and the
HTTP 400 that answers a body over 2 MiB or a wrong `Content-Type` on the MCP
endpoints. Cairn discards the rest of the body for at most two seconds and then
closes the connection, or later if the client has not yet read the answer. A
client that sends a large body should therefore read the answer while it is
still sending. The next request needs a new connection, which HTTP libraries
open by themselves.

Also from v3.2.0, `recall` accepts `detail`, only with the value `brief`: each
hit is then `fact_id`, `trust` and the body or excerpt, with
`has_disagreement`, `superseded_by`, `invalidated_at`, `valid_from`,
`valid_to` or `classification` (only `restricted`) only when it applies, and no disagreement or resolution records.
Only a request that sends `detail` gets such hits, so it sets no upgrade order
for clients; a server older than v3.2.0 refuses the field as `invalid_request`.

Breaking change: `recall`, and the first page of `recall-page`, refuse a query
worded as a question. A query is question-shaped when, trimmed, it ends with
`?` or its first word is one of who, whom, whose, what, when, where, why, how,
which, is, are, was, were, do, does, did, can, could, should, would, will,
has, have or had, alone or with a clitic such as what's. The refusal is HTTP
400 (an MCP tool error) with code `invalid_request`, retry `never` and
`detail` `{"reason": "question_shaped_query", "remedy": ...}`, published as
`QuestionFailureEnvelope`; the remedy is fixed text and never repeats the
query. The check runs after authentication and before the query is used: no
fact is read and nothing is embedded, and the refusal appends the same denial
event as a wire refusal of `recall` or `recall-page`.
A v2 client that sends questions is refused until it rewords the query as
the statement it expects to find or sets the new optional boolean `as_given`
to `true`, which takes the query exactly as before. A `recall-page`
continuation skips the question check and refuses `as_given`, whatever its
value, as an unknown field. A client that validates the closed `recall`
failure packet must accept this envelope on `recall`. Programs that build queries without a
language model, such as hooks and evaluation scripts, should send
`as_given` `true`; the Python `MemoryClient.recall` and `recall_page` take an
`as_given` argument, default `False`. `suggest`, `history` and
`evidence-window` are unchanged.

## Credentials

Every `/v1` REST operation and every MCP protocol method requires exactly one
opaque bearer credential. Tokens have the form
`cairn1.<credential-uuid>.<url-safe-secret>`, but clients must treat the whole
value as opaque.

There is no network bootstrap or token-recovery endpoint. An operator creates
the first human principal and credential locally with `cairn bootstrap`; an
authorised `grant-manage` principal can then create principals, issue
credentials and create grants through `/v1`. Plaintext credentials are
returned once. Store them in an owner-only credential store; do not place them
in Git, configuration committed to Git, command arguments, environment
variables, URLs, logs or traces.

The examples below read a token from an owner-only file without putting it on
`curl`'s command line. Run them on Linux with curl 8.4.0 or newer, `jq` and
Python 3.12–3.14 available as `python3`. The standard-library helper runs
independently of Cairn's pinned Python 3.14 runtime; the host system interpreter
does not need replacing. The bounded helper uses curl's
[`--max-filesize`](https://curl.se/docs/manpage.html#--max-filesize)
transfer-time limit, which protects unknown-length responses from 8.4.0. Check
the installed version with `curl --version`. Change the credential path
variable if the installation retained the credential elsewhere.

```bash
set -eu
umask 077
: "${base_url:=http://127.0.0.1:8080}"
: "${credential_file:=$HOME/.config/cairn/cairn-a-admin.token}"
test -f "$credential_file" && test ! -L "$credential_file"
test "$(stat -c '%u' "$credential_file")" = "$(id -u)"
python3 - "$credential_file" <<'PYTHON'
import pathlib, re, sys
value = pathlib.Path(sys.argv[1]).read_bytes()
if len(value) > 16384 or not re.fullmatch(rb"cairn1\.[A-Za-z0-9_.-]+[\r\n]*", value):
    raise SystemExit("invalid credential file")
PYTHON

credential_mode="$(stat -c '%a' "$credential_file")"
case "$credential_mode" in
  400|600) ;;
  *) printf 'credential must be owner-only (0400 or 0600)\n' >&2; exit 1 ;;
esac
curl_config="$(mktemp)"
chmod 600 "$curl_config"
trap 'rm -f "$curl_config"' EXIT
{
  printf 'header = "Authorization: Bearer '
  tr -d '\r\n' < "$credential_file"
  printf '"\n'
} > "$curl_config"
```

Do not use `curl -v`, shell tracing or a diagnostic proxy with this
configuration: all can disclose the header.

## Scopes, principals and grants

A scope is a realm plus an ordered path of `(kind, identifier)` segments:

```json
{
  "realm": "local",
  "segments": [
    {"kind": "repository", "identifier": "example"},
    {"kind": "job", "identifier": "build-42"}
  ]
}
```

Segment kinds are lowercase labels; identifiers are opaque, case-sensitive
identities rather than display names. A caller-supplied scope is a request,
not authority. Cairn evaluates the authenticated principal's current grants
server-side, denies by default, and never exposes sibling or descendant
scopes through an ancestor request.

Principals are `human` or `workload`. A grant binds one principal to one realm
and scope prefix, explicit operations, a read clearance and explicit writable
classifications. The classification order is
`public < internal < restricted`; even `public` data requires authentication.
Workload grants require an expiry. Grants are immutable: replace and revoke
them rather than editing them.

The grant operation vocabulary is closed:

- data: `retrieve`, `ingest`, `promote`, `invalidate`;
- metadata-only audit access: `audit-read`;
- bounded grant administration: `grant-manage`.

`grant-manage` is not a wildcard. Delegated grants must remain within the
manager grant's realm, scope, operation, clearance, classification and expiry
envelope, and `grant-manage` itself cannot be delegated in v0.1.

## REST calls

All request bodies are strict JSON: unknown fields and duplicate keys are
refused, and the body limit is 2 MiB. A body that is silent for 30 seconds
before it is complete is refused with HTTP 408. Send
`Content-Type: application/json`.
An optional UUIDv4 `X-Correlation-ID` is echoed; an invalid value is replaced
rather than rejected.

Eight mutation routes also require an `Idempotency-Key` header containing a
canonical lowercase UUID:

| Route | Required authority | Purpose |
| --- | --- | --- |
| `POST /v1/ingest` | `ingest` at the target scope and classification; `promote` too when requesting `validated` | Accept one assertion and its facts into custody. |
| `POST /v1/promote` | `retrieve` at each source scope and `promote` at the target | Create validated facts without changing their sources. |
| `POST /v1/invalidate` | `invalidate` at each fact's scope | End validity without deleting history. |
| `POST /v1/create-principal` | `grant-manage` | Create a `human` or `workload` principal in the realm. |
| `POST /v1/issue-credential` | `grant-manage` | Return a new plaintext credential once. |
| `POST /v1/revoke-credential` | `grant-manage` | Revoke one credential with a reason code. |
| `POST /v1/create-grant` | `grant-manage` | Create a grant inside the caller's delegation envelope. |
| `POST /v1/revoke-grant` | issuing grant or realm-root `grant-manage` | Revoke one immutable grant with a reason code. |

The three reads reject `Idempotency-Key`:

| Route | Required authority | Purpose |
| --- | --- | --- |
| `POST /v1/retrieve` | `retrieve` covering the requested scope | Return reconciled facts within a byte budget. |
| `POST /v1/read-audit-events` | `audit-read` covering the requested prefix | Return metadata-only events; it is a POST so scopes never enter URLs. Ingest events carry unkeyed content digests that can confirm a guessed fact body, so grant `audit-read` only to principals trusted to read that content. |
| `GET /v1/instance` | authenticated credential | Return instance and contract identity. |

Without search by meaning, which the guided installer does not set up,
`/v1/retrieve` answers `invalid_request`; use `/memory/v2/recall`.

The OpenAPI artefact is authoritative for every field and response. Mutation
successes always return HTTP 200 with `outcome`, `result`,
`mutation_receipt` and `audit_receipt`; a replay is
`outcome: "replayed"`, not a different status. The three reads return their
result directly.

### Check the instance

```bash
instance_response="$(mktemp)"
instance_headers="$(mktemp)"
trap 'rm -f "$curl_config" "$instance_response" "$instance_headers"' EXIT
if instance_status="$(curl --disable --silent --show-error --noproxy '*' \
    --max-time 10 --config "$curl_config" \
    --output "$instance_response" --dump-header "$instance_headers" \
    --write-out '%{http_code}' "$base_url/v1/instance")"; then
  printf 'Instance HTTP %s\n' "$instance_status"
  cat "$instance_response"
  printf '\n'
else
  printf 'Instance transport failed\n' >&2
  exit 1
fi
test "$instance_status" = 200
jq -e '{instance_id, product_version, contract_identity, contract_digest,
        mcp_contract_digest} |
       select(.contract_identity == "cairn/v1" and
              (.instance_id | type == "string") and
              (.contract_digest | type == "string") and
              (.mcp_contract_digest | type == "string"))' \
  "$instance_response"
```

Require `contract_identity` to be `cairn/v1`, both digests to match the pinned
values above, and `instance_id` to match the intended target.

## Bounded ingest and retrieval verification

Run this in the same Bash session as the credential setup above. Move to the
repository root explicitly before continuing:

```sh
cd "$(git rev-parse --show-toplevel)"
```

Keep `base_url` on numeric loopback. The example uses the `local`
realm and needs `ingest` and `retrieve` authority at repository `example` with
`internal` clearance. The documented bootstrap credential has this authority.
Semantic retrieval must be configured first; see
[Cairn on PostgreSQL](operations/postgres-store.md).

### Ingest

This writes one synthetic candidate fact. It retains the exact request,
idempotency key and response outside Git in an owner-only directory. Do not
run this block again merely because retrieval is waiting.

```bash
set -eu
umask 077
install -d -m 0700 "$HOME/.local/state/cairn-checks"
verification_dir="$(mktemp -d "$HOME/.local/state/cairn-checks/check.XXXXXXXX")"
printf 'Retained verification files: %s\n' "$verification_dir"
request_file="$verification_dir/ingest.json"
response_file="$verification_dir/ingest-response.json"
python3 -c 'import uuid; print(uuid.uuid4())' > "$verification_dir/idempotency-key"
idempotency_key="$(cat "$verification_dir/idempotency-key")"

jq -n '{
  scope: {
    realm: "local",
    segments: [{kind: "repository", identifier: "example"}]
  },
  classification: "internal",
  source_type: "human",
  facts: [{body: "The example repository uses a locked dependency set."}]
}' > "$request_file"

if http_status="$(curl --disable --silent --show-error --noproxy '*' \
  --max-time 30 --request POST --config "$curl_config" \
  --header 'Content-Type: application/json' \
  --header "Idempotency-Key: $idempotency_key" \
  --data-binary "@$request_file" --output "$response_file" \
  --dump-header "$verification_dir/ingest-headers" --write-out '%{http_code}' \
  "$base_url/v1/ingest")"; then
  printf 'Ingest HTTP %s\n' "$http_status"
  cat "$response_file"
  printf '\n'
else
  printf 'Transport failed; commit is uncertain. Keep %s and replay the same key/request.\n' "$verification_dir" >&2
  exit 1
fi
test "$http_status" = 200
jq -e '
  (.outcome == "committed" or .outcome == "replayed") and
  (.mutation_receipt | type == "object") and
  (.audit_receipt | type == "object") and
  (.result.fact_ids | type == "array" and length == 1 and
    all(.[]; type == "string"))
' "$response_file" >/dev/null
jq -er '.result.fact_ids[0] | select(type == "string")' "$response_file" > "$verification_dir/fact-id"
```

A successful acknowledgement and its mutation/audit receipts establish committed
custody. They do **not** establish completed indexing. If transport fails after
submission, do not create a fresh key: recover the printed directory, set
`verification_dir`, `request_file`, `response_file` and `idempotency_key` from
its saved files, and repeat only the `if http_status=...` request and response
checks above. A byte-equivalent request with the same key is safe to replay.
An HTTP error is printed in full before the block stops; follow the failure
policy below rather than retrying blindly.

### Retrieve and trust filters

Run this after committed/replayed custody, with the same `verification_dir`:

```sh
python3 scripts/verify-retrieval.py \
  --base-url "$base_url" \
  --credential-file "$credential_file" \
  --fact-id "$(cat "$verification_dir/fact-id")" \
  --deadline 120 --request-timeout 10 --max-attempts 30
```

The helper makes only `POST /v1/retrieve` calls, without an idempotency key. It
queries `locked dependency set` at `local/repository:example`, uses budget
65536 and explicitly requests `trust_filters: ["candidate"]`. The default
trust filter is `validated`; omitting the candidate filter would conceal this
newly ingested candidate. The query is opaque UTF-8; Cairn owns no query
language. Budgets are fact-body bytes, from 1 to 1,048,576.

While waiting, stderr retains HTTP status, the failure envelope (including code,
retry class and correlation ID) and `Retry-After`. Only HTTP 503 with
`index_pending`, `stale_index` or `dependency_unavailable` **and**
`retry: "after-delay"` permits another retrieval. The helper recognises
`index_pending` from older servers. Cairn v3 still advertises that code and
does not emit it. `dependency_unavailable` can indicate a failed or contended
dependency that needs operator attention.
A valid numeric or HTTP-date `Retry-After` controls the wait. A missing or invalid
header, a delay beyond the remaining deadline, another failure class, malformed
success or HTTP 200 without the exact fact ID/body is a failed check.

The helper stops after at most 30 attempts or 120 seconds, whichever comes
first; each request has a 10-second timeout. It returns nonzero on failure.
Inspect the retained failure and the installation's service health,
logs and semantic-provider configuration; correct the cause and rerun **only the
retrieval command with the same fact ID**. Do not repeat committed ingest. The
helper refuses redirects, environment proxies and non-loopback endpoints, and
reads an owner-owned regular credential file with mode 0400 or 0600.

Success prints `"status": "verified"` with the exact saved ID and body. This
proves authenticated custody-to-search retrieval for this synthetic candidate
through the configured projection. It does not prove every fact is indexed,
recall quality, backups or production readiness. Retain the verification directory
for the restart test: restart Cairn using your installation guide and rerun this
same read-only command. Do not filter an error response through a success-only
`jq '{hits, budget_consumed, budget_exhausted}'` projection: that hides the reason
for failure behind null fields.

## Read exact evidence

`POST /v1/read-evidence` and MCP `read-evidence` take `scope` and the
`evidence_id` returned by ingest. They require a live `retrieve` grant covering
the requested scope. The catalogue permits only evidence in the same realm,
at that scope or an ancestor, within the caller's read clearance. Reads reject
idempotency keys. Attic remains private; clients never address its database.

The flat result contains `evidence_id`, `payload`, `sha256`, `byte_length` and
`media_type`. Payload is the exact UTF-8 text accepted by `evidence_payload`;
SHA-256 and byte length describe its UTF-8 bytes. The fixed media type is
`text/plain; charset=utf-8`. This does not introduce binary uploads. The server
checks the stored bytes against the catalogue before disclosing them.

Exact reads inspect source custody, independently of semantic indexing and
associated facts' trust or invalidation. Returned source text is not a validated
fact claim. Unknown, inaccessible and external-reference evidence all return
`not_found`. Queued delivery returns `evidence_pending` (503, `after-delay`);
corruption returns `evidence_corrupt` (500, `never`). Infrastructure failure or
missing stored bytes without queued delivery returns `dependency_unavailable`.

The first read after ingest commonly returns `503 evidence_pending` while the
payload is being delivered. This is expected: retry after the indicated delay
(`Retry-After`), rather than treating that first response as a failed write.

Follow the [Attic payload round-trip](operations/evidence-verification.md) for
literal ingest, bounded byte/hash comparison and restart verification commands.

## Failures and retry policy

REST failures use one stable envelope:

```json
{"failure":{"code":"...","message":"...","retry":"...","correlation_id":"..."}}
```

Only `invalid_request` and `secret_rejected` may include bounded `detail`. For
`secret_rejected` it names the policy, the rule and the path of the refused
field, for a read as for a write, and never the text.
Clients should branch on `failure.code` and `failure.retry`, never the prose
message. The closed codes are:

```text
invalid_request  authentication_failed  authorisation_denied  secret_rejected
not_found  idempotency_conflict  index_pending  stale_index
dependency_unavailable  instance_mismatch  internal_error
```

Authentication failures deliberately do not reveal whether the credential,
principal or grant exists. A denied or failed call still appends an audit
event, so blind retries are both noisy and durable. Retry only when the
returned retry class permits it; preserve the idempotency key for a mutation.

An `internal_error` with retry `same-request` means that the write is
committed, or may be, or that the connection dropped at the commit: repeat the
call to find out. Use the same idempotency key and identical arguments, never a
new key. The repeat returns the stored result or performs what is missing, and
writes nothing twice. Repeat once: if that fails in the same way, stop and
report the correlation ID, because the server sets no limit on repeats and each
one can add an audit event. The repeat can also be refused, for example when a
grant has been revoked meanwhile, or when the call revoked the only grant that
allowed it; a refusal does not say whether the write is committed.

A repeated `issue-credential` that answers `replayed` has no plaintext, which
is never stored: revoke that credential and issue another. A `turn-commit` may
be committed in part, and until a repeat succeeds its observations may not be
saved. `session-read` with the `turn_id` confirms the turn once its state is
`committed`, or `skipped` when there was nothing to save.

An `internal_error` with retry `never` on a mutation means that this call did
not commit the write. An earlier call with the same key may have.

## MCP clients

The direct endpoint is stateless Streamable HTTP at `POST /v1/mcp`. Configure
the same Cairn bearer credential as a static header. Cairn deliberately
implements no MCP OAuth flow, discovery metadata, subscriptions,
notifications from server to client or server-side sessions. A compatible
client must accept JSON and support protocol revision `2025-11-25`.

The admitted protocol methods are `initialize`, `ping`, `tools/list`,
`tools/call` and the client's `notifications/initialized`. The twelve tools
are named exactly:

```text
ingest  promote  invalidate  create-principal  issue-credential
revoke-credential  create-grant  revoke-grant  read-audit-events
retrieve  read-evidence  instance
```

For the eight mutations, `idempotency_key` is a tool argument, not an HTTP
header. The four reads reject it. Otherwise the arguments and result objects
match REST. Operation failures are successful JSON-RPC responses containing
an MCP error result (`isError: true`) with the same Cairn failure envelope;
authentication and protocol faults are decided before a tool exists and use
HTTP or JSON-RPC errors respectively.

The canonical generated tool schemas and failure vocabulary are in the pinned
MCP contract at the start of this guide. Do not infer schemas from a
particular SDK's generated types.

For the Cloudflare-fronted Cairn service, use the local `cairn-mcp` relay
rather than placing Cloudflare credentials in an MCP client. Its local bearer
token authenticates the loopback relay. The relay carries a separate Cairn credential from `~/.config/cairn/cairn-credential`, which is the principal every request from that host acts as. Follow
the [relay operations guide](operations/cairn-mcp-relay.md) for its STDIO and
HTTP configurations, credential-file rules and rotation procedure.

Browser connectors do not use the relay. They reach the memory MCP mount through the edge mapper described in [the edge runbook](operations/cairn-edge.md) and are set up per [the browser connector guide](operations/browser-connectors.md).

The memory MCP surface has two addresses with the same credential, results and
grants. `/memory/v2/mcp` lists all 23 tools. From v3.4.0,
`/memory/v2/mcp/everyday` lists only `recall`, `recall-page`, `remember`,
`correct`, `history` and `diagnose`, without output schemas: about 16 KB of
JSON on the wire instead of 142 KB. How much of an agent's context that saves
depends on its client. In Claude Code 2.1.358 a session started with 11,237 fewer
tokens when all tools were loaded, but with only 232 fewer when it loaded
tools on demand, as it does with its default tool set (one run each).
Use the full address for sessions, proposals, disagreements, suggestions and
evidence. The short list is no access control.

An agent has to name a realm in every call, and no tool tells it which. Set
`mcp.instructions_realm` in the server's configuration, and Cairn sends its
working instructions, with that realm, to every memory MCP client that connects:

```yaml
mcp:
  instructions_realm: "local"
```

Without it no instructions are sent, and a new agent can only guess the realm
and is refused. The setting is guidance only: it grants nothing, and Cairn never
fills in a scope. A new guided installation has it from v3.5.0; to add it to an
earlier one, see
[Tell agents which realm to use](operations/guided-installation.md#tell-agents-which-realm-to-use).
The [Compose guide](operations/compose-deployment.md#step-3-create-the-instance)
sets it too. For any other deployment, add the block with your realm and restart
Cairn. Then reconnect the client: it reads the instructions when it connects.
Some clients ignore them; see
[the browser connector guide](operations/browser-connectors.md#connector-instructions).

Many MCP clients keep the tool list they fetched when they connected. After
a server upgrade, refresh or reconnect each connector and start new agent
sessions, and confirm the client shows the new list; until then it can show
the previous release's tool descriptions. On the memory MCP endpoint,
`diagnose` reports the running release as `product_version`.
