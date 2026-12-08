# Cairn client guide

**Last updated:** 6 December 2026.

This guide is for software calling one Cairn v0.1 instance through REST or
MCP. Operators deploying, backing up or migrating an instance should use the
[deployment](operations/deployment.md),
[Docker Compose](../deploy/compose/README.md),
[backup and restore](operations/backup-restore.md), and
[legacy migration](operations/migration.md) runbooks instead.

## Pin the contract

The generated contracts are the wire authority:

| Surface | Artefact | SHA-256 |
| --- | --- | --- |
| REST | [`contracts/cairn-openapi-v1.json`](../contracts/cairn-openapi-v1.json) | `80977dbf5dab269e3cbf6341fea168260ffe120841ca35d0d9e3c4621bf74a7a` |
| MCP | [`contracts/cairn-mcp-tools-v1.json`](../contracts/cairn-mcp-tools-v1.json) | `6f09bdbe9799dc1693fc567ed7a77e1529eaaecd0f6216958d3fa7809cbb94ca` |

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

From this release the memory surface is served under `/memory/v2` only (MCP
at `/memory/v2/mcp`, contract identity `cairn.memory/v2`); `/memory/v1`
answers 404 with no alias or redirect, and the core `/v1` contract does not
move. Earlier releases serve memory only under `/memory/v1`, so clients
cannot be upgraded ahead of the server: a half-moved site fails closed with
404, and no memory request is served under the wrong contract.

The core `/v1` digests change too, so every client that pins digests
switches its pins at the move, including one that only reads audit events on
`/v1`. A strict reader of audit events needs the new pins and must accept
pages that mix `cairn.audit/v1` and `cairn.audit/v2` events; the mixed audit
page check [below](#upgrade-order-for-memory-predecessors) shows one.
Hooks and scripts that send question-shaped recall queries must reword them
as statements or send `as_given`.

Before the move, list every caller that names the memory surface: REST and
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

On SQLite, the only store an earlier release serves, the only way back is a
verified backup bundle taken with the old server stopped: an earlier release
refuses the catalogue at start once this release has written a
`cairn.audit/v2` event. Restore the bundle with the previous release by
[Restore into a replacement](operations/backup-restore.md#restore-into-a-replacement),
keeping this release's data directory until the replacement passes, and
restore the previous caller configuration (URLs and pins) with it; anything
written after the bundle is lost. The
[backup guide](operations/backup-restore.md#backup) says how to take a
bundle. Its Kubernetes and OpenShift commands run in the serving Pod
`cairn-0`, so they cannot take one with the server stopped; this guide gives
no offline procedure for those installations yet. A rehearsed step-by-step
cutover procedure, including that case, will follow.

## Upgrade order for memory predecessors

Every change in this section first reaches a release with the move to
`/memory/v2`. The client-first order below holds only between builds serving
the same memory surface version. From an earlier release, move as above, then
run the after-upgrade checks below for the store (on SQLite, check that a
`remember` carrying descriptors is refused).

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
shape; `remember` does so on SQLite only (see the next paragraph). Operator
accepted this breaking transition on 3 December 2026 in place of version
negotiation.

Descriptors (`subject`, `questions`, `identifiers` on `remember`) change two
more reads. Upgrade the same clients to accept a `history` response with and
without `descriptors`, and a `remember` result with and without `advice`.
On a PostgreSQL store every newly committed `remember` result, a plain one
included, carries `advice`, naming each new fact saved without `questions`
with `descriptors_absent`, or `[]` when every new fact has questions; a
replay returns the result as stored, without `advice` if it was stored
before the field. A successful result can be up to about 40 KB at the
largest legal batch, so raise any 16 KiB read limit for it. So a
plain `remember` from an old client that validates the closed receipt
schema fails its check although the facts were saved; do not let such a
client retry with a new key. A `history` that discloses a fact with
descriptors is likewise rejected by an old client that validates the closed
history schema. On SQLite neither field appears, and a `remember` carrying
descriptors is refused. After upgrading the server, check `remember` with
and without descriptors and `history` of a fact that has them through the
upgraded clients. Operator accepted both breaking changes on 4 December 2026.

The same order covers the recall response shape. Every `recall`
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
`superseded_by`, under an earlier policy. A `recall` whose
`intent` is `history`, or whose query reads as history without one, may
return predecessors of its first three ranked hits, each with `superseded_by` and
an `invalidated_at`; an old client that validates the closed hit schema
refuses such a packet, and a client that shows hits as current facts should
mark them. `lookup` is for queries about an identifier. `recall-page` folds nothing and shows no predecessors. The
request and response shapes of `history`, `recall-page` and `suggest` are
unchanged; `suggest`'s retrieval candidates are ranked as `recall` ranks
them, so which of those it returns can differ from earlier servers. After the
server upgrade, check one `recall` with `intent` `history` on a corrected
fact and one `suggest` through the upgraded clients.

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

For **SQLite**, take and verify a [backup bundle](operations/backup-restore.md)
before upgrading the server. Once a read or a superseding `remember` writes a
`cairn.audit/v2` event, a pre-v2 binary rejects that catalogue. To return to
that binary, restore the verified pre-upgrade SQLite bundle into a fresh
target and serve it with the previous version.

For **PostgreSQL**, there is no productive store yet. The new reverse index
changes the definition of the pre-release baseline, which is replaced in
place under the existing [preview baseline rule](../src/cairn/catalogue/pg_migration.py#L127-L131).
The new binary refuses a database provisioned on the previous baseline with
`catalogue_definition_mismatch`. Create a fresh, dedicated target in this order.

1. Provision the database, roles, privileges and pgvector, and configure the
   application role. [Database prerequisites](operations/postgres-store.md#the-database)
2. Run `cairn store migrate --config <path> --owner-password-file <path>`
   with the new build to initialise the Cairn schemas and apply their grants.
   [Complete DBA and migration procedure](operations/postgres-dba.md#provision-a-team-postgresql-database-for-cairn)
3. Bootstrap the realm with `cairn bootstrap --config <path> --realm <realm>
   --label <label>`, then start serving.

The current CLI refuses PostgreSQL backup and restore. A PostgreSQL archive
with a matching baseline can populate a compatible target using a build
that supports PostgreSQL restore. It cannot upgrade an old preview database.

On rollback, the previous binary requires its previous baseline and a
pre-v2 audit chain. The new binary requires the new baseline. Retain the
previous target or restore its matching pre-upgrade data with the previous build.
Return the server to the previous version before rolling back clients.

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
the installed version with `curl --version`. The default credential path
matches the Compose guide; change only that variable if the installation
retained it elsewhere.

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
refused, and the body limit is 2 MiB. Send `Content-Type: application/json`.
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
Semantic retrieval must be configured first; see the
[Compose procedure](../deploy/compose/README.md#optional-semantic-retrieval).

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
`retry: "after-delay"` permits another retrieval. `index_pending` and
`stale_index` describe projection readiness; `dependency_unavailable` may mean
a failed or contended dependency and must not be presented as harmless indexing.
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

Only `invalid_request` and `secret_rejected` may include bounded `detail`.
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
