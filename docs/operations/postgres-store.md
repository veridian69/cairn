# Cairn on PostgreSQL

This runbook covers running the server and the offline commands against a
PostgreSQL catalogue, configured by the `store:` block. Cairn v3 refuses a
configuration without it (`store_required`).

> From v3.0.0 PostgreSQL is the only store and the `store:` block is
> required: see
> [Deprecated: SQLite, Graphiti and FalkorDB](../install.md#deprecated-sqlite-graphiti-and-falkordb).
> Move a SQLite instance with `cairn store-move` while on v2.0.x.

## The `store:` block

```yaml
store:
  host: db.example.org          # one TCP endpoint: an IP literal or a DNS name
  port: 5432
  database: cairn
  user: cairn_app               # the application role
  password_file: /run/secrets/cairn-store-password
  sslmode: verify-full          # disable | require | verify-ca | verify-full
  sslrootcert: /etc/cairn/root.crt
```

- `host` is exactly one endpoint. A list, a socket directory, an abstract
  socket or a scoped IPv6 literal is refused (`store_host_invalid`).
- Only an IP literal in `127.0.0.0/8` or `::1` is loopback. Every other host,
  `localhost` included, requires `sslmode: verify-full` (`store_tls_required`).
- `verify-ca` and `verify-full` require `sslrootcert`, an absolute path
  (`store_sslrootcert_required`). libpq's default root certificate file is
  never consulted.
- `password_file` is a path, never a value. The file is read when the login
  is built; an empty or unreadable file is `credentials_unavailable`.
- No value in the block may hold a control character (`store_value_invalid`):
  libpq ends a value at a NUL, which would drop the settings after it.
- `attic.enabled` enables exact-evidence storage and search in PostgreSQL.
  A legacy `graphiti:` block is refused with `graphiti_removed`.

A DNS name is resolved once per process, and every connection of that
process uses the one address, with the name kept for certificate checks.

## Authentication and TLS

- Passwords go by SCRAM-SHA-256 only. `md5` and `password` are refused.
- No client certificate is sent, and there is no CRL checking in this
  release.
- TLS 1.2 is the minimum. TLS traffic keys are never written to a key log.

## The database

- Provision the three roles of the privilege manifest (`cairn_owner`,
  `cairn_app`, `cairn_backup`), with no SUPERUSER, CREATEROLE, CREATEDB,
  REPLICATION or BYPASSRLS. None may be a member of any role, and no role
  but a superuser may be a member of one of them. The server refuses to
  start otherwise (`store_role_invalid`).
- Set the database's privileges as the manifest gives them, in one step:
  `REVOKE ALL ON DATABASE <db> FROM PUBLIC`, then `CONNECT, CREATE` to
  `cairn_owner` and `CONNECT` to `cairn_app` and `cairn_backup`. These are
  the statements `cairn.catalogue.pg_privileges.database_privilege_statements`
  builds, which the test provisioning applies. Revoking `CONNECT` from
  `PUBLIC` without the direct grants leaves the Cairn roles unable to
  connect. Without the revoke, any role that can connect can hold Cairn's
  advisory keys and so keep Cairn from starting; it can never write
  through the fence.
- Revoke `CREATE` on schema `public` from `PUBLIC` (a cluster upgraded from
  PostgreSQL 14 or earlier still grants it), and grant it to no Cairn role:
  `store_public_create`.
- Leave no default privileges (`ALTER DEFAULT PRIVILEGES`) made for a Cairn
  role or granting to one or to `PUBLIC`: `store_default_privileges`.
- Leave no role or database setting (`ALTER ROLE ... SET`, `ALTER DATABASE
  ... SET`, for `cairn_app`, for the database or for every role) of a
  setting the store pins, unless it is the store's own value:
  `synchronous_commit`, `client_encoding`, `standard_conforming_strings`,
  `session_replication_role`, `default_transaction_read_only`; and none at
  all of `search_path` (the store's ends with pgvector's schema),
  `default_transaction_isolation`, `statement_timeout`, `lock_timeout` or
  `idle_in_transaction_session_timeout`: `store_role_defaults`.
- `fsync`, `full_page_writes` and the session's `synchronous_commit` must be
  `on` (`store_durability_invalid`).
- pgvector: the provisioner installs the `vector` extension, version
  0.8.7, in `public`. A database migrated otherwise needs it at 0.8.7
  before the first migration, in a schema that passes the rules under
  "pgvector, by cause" below, with `USAGE` on that schema for all three
  roles.
- Connection poolers are not supported: the server holds its ownership lease
  on one long-lived session.
- Keep parameter logging (`log_parameter_max_length`,
  `log_parameter_max_length_on_error` and statement logging with
  parameters) off for the Cairn roles: a principal's label is looked up
  before it is screened, so a log of bound parameters can hold one.
- Error details and plan logging can quote stored values, vectors
  included, whatever the parameter settings: a CHECK or NOT NULL refusal's
  `DETAIL` prints the failing row, each value cut at 64 bytes, and an
  invalid vector literal is quoted whole in its `ERROR` line. The policy is
  guidance, not suppression: Cairn provisions no log setting for its roles,
  so that the server's diagnostics of every other error stay. The semantic
  index checks every vector before it sends one, so such a line needs a
  defect or a hand-written statement. Keep plan logging (`auto_explain`,
  and `EXPLAIN` of a search, which prints the query vector in full) off
  for the Cairn roles, and treat the server log as holding stored values.

## Refusals, as the operator sees them

No refusal carries a server message or a value: only closed codes. `serve`
prints exactly one JSON line on standard error, after its log lines, as
shown; and every ordinary failure of the start, at any step, logs
exactly one `runtime_start_failed` line with the fields shown. An
exception the start does not name is `data_unavailable`. A cancellation
or an interrupt is not a refusal: it ends the start as itself, and so
does a group of failures that holds one.
tests/runtime/test_cli.py checks each printed line against this table,
byte for byte, and every start step with every kind of failure.

| Class | Example | `serve` exit | `serve` prints | `runtime_start_failed` |
|---|---|---|---|---|
| Configuration | a control character in `user` | 2 | `{"code": "store_value_invalid", "field": "store.user", "status": "error"}` | none |
| Environment | `PGSERVICE` set | 2 | `{"code": "store_environment_override", "status": "error", "variable": "PGSERVICE"}` | none |
| Resolution | a host that resolves to nothing | 3 | `{"code": "data_unavailable", "status": "error"}` | `failure_code: data_unavailable` |
| Connection | the server unreachable when the lease is taken | 3 | `{"code": "data_unavailable", "status": "error"}` | `failure_code: data_unavailable` |
| Lease held | another server or command owns the database | 3 | `{"code": "already_locked", "status": "error"}` | `failure_code: already_locked` |
| Store refusal | the session's role or encoding, a preflight check | 3 | `{"code": "data_unavailable", "detail": "store_public_create", "status": "error"}` | `failure_code: store_invalid`, `detail` |
| Verification finding | the configured instance is another | 3 | `{"code": "instance_mismatch", "status": "error"}` | `failure_code: instance_mismatch` (or `catalogue_invalid`; `data_unavailable` for `catalogue_unavailable`), `dependency: catalogue` |
| Store lost during start | unreachable, or fenced by a successor, after verification | 3 | `{"code": "data_unavailable", "status": "error"}` | `failure_code: data_unavailable`, `dependency: catalogue` |
| Unreadable outbox | an outbox row the sample cannot read | 3 | `{"code": "catalogue_invalid", "status": "error"}` | `failure_code: catalogue_invalid`, `dependency: catalogue` |
| Unexpected failure | any other ordinary exception | 3 | `{"code": "data_unavailable", "status": "error"}` | `failure_code: data_unavailable` |
| Lost lease | the lease's session ended after the start | 3 | `{"code": "lease_lost", "status": "error"}` | none; the log line is `lease_lost` |

`verify`, `bootstrap` and `recover` print the same configuration and
environment refusals, exit 2. For a host that resolves to nothing, a
failed connection, a held lease, and for `verify` ownership lost during
the verification, they print
`{"code": "catalogue_unavailable", "status": "error"}` and exit 3; for a
store refusal they print
`{"code": "catalogue_unavailable", "detail": "store_public_create", "status": "error"}`
(with the refusal's own code), exit 3. The exit status of `verify` goes by
the code it prints: `catalogue_unavailable` is 3, whatever raised it (lost
ownership is one case; a verification read that cannot be made while
ownership still holds is another), and every other finding is its own
code, exit 4.

In v3.0.0, a read that encounters invalid UTF-8 in a fact body or an
invalidation reason fails with `store_value_unreadable`. A successful
`cairn verify` does not guarantee that these values are valid UTF-8.
Verification does not handle fact bodies, and its custody checks only
measure the byte length of bodies and invalidation reasons. An SQL validity
check in `cairn verify` is planned after v3.0.0.

When custody has verified, `verify` on PostgreSQL also checks the Attic's
search rows against the payloads, and adds to its `"status": "ok"` line
an `attic_search` object: its `outcome`, then the payload rows counted
`searchable`, `unsearchable` (no vector, because PostgreSQL cannot
represent one), `missing` (no search row yet: the delivery loop's repair
pass fills these) and `mismatched` (a row that disagrees with its
payload). The outcome is `search_consistent`, `search_drift` (any
`missing` or `mismatched`) or `search_check_incomplete` (the check
stopped at a store failure, with the counts reached so far). None of
them is a finding: custody is intact, `verify` exits 0, and a server's
start does not run this check. The output names no payload text.

The order an operator sees: the connection (`data_unavailable`), the
session's role (`store_role_mismatch`) and encoding
(`server_encoding_not_utf8`), another owner (`already_locked`), then the
preflight (`store_role_invalid`; `catalogue_definition_mismatch` for an
object another role owns, an unexpected access method or a drifted
definition; `catalogue_not_migrated`; `catalogue_schema_behind` or
`catalogue_schema_ahead` for a catalogue at another schema version, below;
then the database checks above; `store_not_activated` if the activation
receipt is absent), then verification.

### Schema versions

A catalogue holds a schema version: the baseline is version 1, and each
ordered migration step a release packages after it adds one. This release
packages no step yet, so its head is version 1. `cairn store migrate`
applies every pending step in one transaction and prints, on success,
`"outcome"` `created` (an empty database built to the head), `current`
(already at the head) or `migrated` (with `"previous_schema_version"` and
`"applied"`, the steps' names in order), always with `"schema_version"`,
the version the catalogue now holds. A refused or interrupted migration
rolls back to the version it found; running it again is safe. Serving
never migrates, and `cairn store migrate` refuses while Cairn or another
command owns the database (`catalogue_in_use`), as it refuses while a
session such as a running backup holds a lock on a Cairn table past its
lock timeout.

Start-up (`serve`, `verify`, `bootstrap`, `recover`, `rebuild-index`,
`repair-index`) compares the catalogue's definition with each packaged
version's. Each refusal is exit 3, printed by `serve`, `rebuild-index` and
`repair-index` as
`{"code": "data_unavailable", "detail": "<code>", "status": "error"}` and by
`verify`, `bootstrap` and `recover` as
`{"code": "catalogue_unavailable", "detail": "<code>", "status": "error"}`.

| Code | Meaning | Remedy | `cairn store migrate` |
|---|---|---|---|
| `catalogue_schema_behind` | the definition is an earlier version's of this release | stop Cairn and take a backup with the release that last served this database, before switching to this release (this release's `cairn backup` refuses a catalogue behind it); then run `cairn store migrate` with this release | applies the pending steps |
| `catalogue_schema_ahead` | the recorded history holds this release's versions and claims one past its head | this database was migrated by a later Cairn release: run that release. Downgrade is not supported; to go back, restore a backup taken before the upgrade, with the release that took it | refused the same way, exit 4, its `hint` naming both versions |
| `catalogue_definition_mismatch` | the definition is no version of this release: it was changed outside the migration runner | restore a backup, or recreate the database | refused the same way, exit 4 |

`serve` prints
`{"code": "data_unavailable", "detail": "catalogue_schema_behind", "status": "error"}`
for a catalogue behind, and `verify`
`{"code": "catalogue_unavailable", "detail": "catalogue_schema_ahead", "status": "error"}`
for one ahead.

Provisioning writes the activation receipt in the transaction that first
creates the instance metadata. A loaded catalogue awaiting activation is
refused before lease publication. `serve` logs `store_invalid` with detail
`store_not_activated`, prints the following refusal and exits 3.

`{"code": "data_unavailable", "detail": "store_not_activated", "status": "error"}`

`verify` prints the following refusal and exits 3.

`{"code": "catalogue_unavailable", "detail": "store_not_activated", "status": "error"}`

With `semantic.enabled` set to `true`, `rebuild-index` and `repair-index`
print the same refusal as `serve` and exit 3. With semantic search disabled
they exit 4 with `retrieval_index_disabled` before opening the catalogue.

`cairn verify` against a catalogue whose definition has drifted is refused
by the preflight: it prints
`{"code": "catalogue_unavailable", "detail": "catalogue_definition_mismatch", "status": "error"}`,
exits 3 and does not reach the verifier's own finding. DDL typed by hand as `cairn_owner`, outside the migration runner,
is outside the verifier's guarantee.

### pgvector, by cause

Three places check pgvector, each at its own moment.

- **The provisioner** (of the development test rig, not distributed), before it
  migrates: `CREATE` on `public` for `PUBLIC` or a Cairn role is
  `public_create_granted`; an existing `vector` extension that is not at
  0.8.7, in `public`, owned by `postgres` is `extension_invalid`; a missing
  one is created there. Each refusal prints
  `{"code": "<code>", "status": "error"}` and exits 4.
- **The migration runner** (`pg_migration`, which the provisioner runs as
  `cairn_owner`), on an empty database before it creates anything:
  pgvector's metadata, refused as `extension_invalid` (the provisioner
  prints it as above). It counts, in the extension's schema, every routine,
  every operator and every type that is not a member of pgvector, except a
  composite type (a table's row type, or one made by `CREATE TYPE ... AS`)
  and an array of a composite type; it counts nothing else, so a table
  there passes. It checks no role's `USAGE` on that schema.
- **Start-up** (`serve`, `verify`, `bootstrap`, `recover`): after the role
  checks and before the catalogue's definition, the same metadata rules and
  `USAGE` on the schema for all three roles; last, after the other checks,
  the proof under the store's search path (the three names resolve to
  pgvector's own, `cairn_app`'s privileges below, and a vector scored
  against itself gives 1, with a width of 1024). Each is `store_extension_invalid`, exit 3.
  `serve` prints
  `{"code": "data_unavailable", "detail": "store_extension_invalid", "status": "error"}`;
  `verify`, `bootstrap` and `recover` print
  `{"code": "catalogue_unavailable", "detail": "store_extension_invalid", "status": "error"}`.

In the commands below, substitute pgvector's schema for `<schema>`, written
as an identifier, quoted if it is a reserved word (`"user"`). Every name is
qualified, so a repair session needs no search path. Run them with Cairn
stopped, then start it again.

| Cause | Runner | Start-up | Remedy |
|---|---|---|---|
| No `vector` extension | `extension_invalid` | refused | `CREATE EXTENSION vector WITH SCHEMA <schema> VERSION '0.8.7'`; after a `DROP EXTENSION vector CASCADE` the two vector columns are gone with it: recreate the database |
| Another version | `extension_invalid` | refused | `ALTER EXTENSION vector UPDATE TO '0.8.7'`, where the server's pgvector package provides 0.8.7 |
| A schema name not lower-case `[a-z_][a-z0-9_]*`, or `cairn`, `cairn_index`, `information_schema` or a `pg_` name | `extension_invalid` | refused | `ALTER EXTENSION vector SET SCHEMA <schema>` into one that passes (the columns follow it) |
| A counted object (above) in that schema that is not pgvector's | `extension_invalid` | refused | move it out, or move pgvector as above |
| `CREATE` on that schema for `PUBLIC` or `cairn_app` | `extension_invalid` | refused | `REVOKE CREATE ON SCHEMA <schema> FROM PUBLIC, cairn_app` |
| No `USAGE` on that schema for `cairn_owner` | `migration_execution_failed` (the vector tables cannot be created) | refused | `GRANT USAGE ON SCHEMA <schema> TO cairn_owner` |
| No `USAGE` on that schema for `cairn_app` or `cairn_backup` | not checked | refused | `GRANT USAGE ON SCHEMA <schema> TO cairn_app, cairn_backup` |
| `cairn_app` without `USAGE` on the type `vector` | not checked | refused (the proof) | `GRANT USAGE ON TYPE <schema>.vector TO cairn_app` |
| `cairn_owner` without `USAGE` on the type `vector` (only where `USAGE` on it was revoked from `PUBLIC`) | `migration_execution_failed` (the vector tables cannot be created) | not checked | `GRANT USAGE ON TYPE <schema>.vector TO cairn_owner` |
| `cairn_app` without `EXECUTE` on `cosine_distance`, `vector_dims` or `vector_in` | not checked | refused (the proof) | `GRANT EXECUTE ON FUNCTION <schema>.cosine_distance(<schema>.vector, <schema>.vector) TO cairn_app`; `GRANT EXECUTE ON FUNCTION <schema>.vector_dims(<schema>.vector) TO cairn_app`; `GRANT EXECUTE ON FUNCTION <schema>.vector_in(pg_catalog.cstring, pg_catalog.oid, integer) TO cairn_app` |

A function named `cosine_distance` or `vector`, or a type named `vector`,
in `cairn` or `cairn_index` changes the catalogue's definition, and
start-up refuses it first as `catalogue_definition_mismatch`.

### Preview databases made before the activation receipt

Recreate preview databases made before this baseline added the activation
table. The runner compares the definition before it reads the history, so
it refuses an old database. Each line below applies once the command's
earlier checks pass.

- With pgvector at 0.8.7 in `public` and nothing else counted there, as
  the provisioner installs it: the provisioner exits 4 printing
  `{"code": "catalogue_definition_mismatch", "status": "error"}`;
  `serve` exits 3 printing
  `{"code": "data_unavailable", "detail": "catalogue_definition_mismatch", "status": "error"}`;
  `verify`, `bootstrap` and `recover` exit 3 printing
  `{"code": "catalogue_unavailable", "detail": "catalogue_definition_mismatch", "status": "error"}`.
- With pgvector anywhere else, the provisioner exits 4 printing
  `{"code": "extension_invalid", "status": "error"}` before it migrates;
  start-up refuses with `store_extension_invalid` where the extension's
  metadata or a role's `USAGE` on its schema fails start-up's rules, and
  otherwise as above with `catalogue_definition_mismatch`: the old
  definition is met before the proof, so a missing `USAGE` on the type or
  `EXECUTE` on a routine is not reported for an old database.

## Semantic search: the embedding drift check

With a configured compatible embedding provider (`semantic.base_url`), Cairn
checks that the provider still produces the vectors it did when the index's
embedding space was first started. A provider can change its model behind
an unchanged name, and the stored vectors and new query vectors would then
quietly stop matching.

Cairn embeds four fixed public texts, one per request, through the query and
document sides with their prefixes. Each request starts at least a quarter
second after the previous one ended, answered or failed, across rounds,
confirmations and start retries alike, so at most four start within any one
second; the provider must accept that on top of other traffic, and a
stricter burst limit can keep the start retrying.

Two tables in the catalogue database carry the check across restarts, per
embedding space: the references (`cairn_index.embedding_reference`) and the
drift rows (`cairn_index.embedding_drift`). A round below the threshold
(lowest cosine under 0.9999) is a mismatch. Cairn stores it as a pending
drift row and only then asks the provider for a confirming round: a
confirming round at or above the threshold deletes the row, and one below
it is drift, stored as a confirmed drift row. While the store has not taken
the pending row, no confirming round is asked for.

Before any provider work (at a start, each start retry, each hourly check,
and before the confirming round) Cairn reads the space's drift rows and
writes what it owes: its pending row, the delete of its own pending row once
a confirming round has matched, or its confirmed row. The outcome is one of
three. Ready: the provider is asked. Held: a confirmed row, or a pending row
this run did not write, is drift; Cairn stops at once, asks nothing more,
and nothing but `rebuild-index` clears it, even if a later round matches.
Retry: a read or write failed; Cairn asks the provider nothing further in
that pass, keeps what it owes (a write, or a delete), and tries again first: a start is retried as
`index_store_failed`, a check runs again after a minute, and shutdown tries
once more. Each failed read or write logs one `embedding_drift_unsaved` line
at error level (`adapter_code: index_store_failed`), the start's own read
and a failed write of the references included.

### At start

The start waits for its rounds before Cairn serves. What it asks of the
provider depends on what the catalogue database holds for the configured
embedding space:

- **A confirmed drift row, or a pending row left by an earlier run:** no
  request. A pending row left by an earlier run is a mismatch whose
  confirmation never finished in that run (Cairn stopped, shut down or
  crashed while it was open, or could not delete the row after a confirming
  round matched), and it is held exactly as confirmed drift. Cairn logs
  `embedding_drift_held` at error level, with the row's `drift_state`
  (`pending` or `confirmed`), `similarity` and `canary`, and serves as after
  a drift (below) until `rebuild-index`. A transient mismatch interrupted in
  this way therefore forces a rebuild.
- **Stored references, matching the current texts and width:** one round
  (8 requests, 4 with equal query and document prefixes). A match starts
  Cairn. A mismatch is stored as pending, then confirmed or cleared as
  above; a confirmed drift logs `embedding_drift_detected` and is counted,
  and Cairn serves as after a drift. If the store refuses the pending row,
  or the delete after a matching confirmation, the start asks nothing more,
  logs `embedding_drift_unsaved` and is retried as `index_store_failed`; the
  retry writes or deletes first and asks the provider only once that
  succeeds.
- **No references and no indexed vector of the space** (a new store, the
  first start after `rebuild-index`, or a restored store whose backup
  excludes index data): two rounds, the
  second starting one request later. If they agree (lowest cosine at least
  0.9999), the first is stored as the references and Cairn logs
  `embedding_references_taken`; otherwise it stores nothing and the start is
  retried as `embedding_unstable`. The same holds when the space has no
  indexed vector but its stored references cannot be used (incomplete,
  damaged outside Cairn, or taken for the texts of an earlier release):
  nothing is at risk, so the start takes references again and replaces that
  space's rows.
- **Indexed vectors but no complete, usable set of references** for the
  current texts (missing, partial, damaged outside Cairn, or taken for the
  texts of an earlier release): semantic search and delivery are refused
  with `embedding_space_rebuild_required` (`semantic_index_refused`), as
  for vectors of another space. Run `rebuild-index`. A release that
  changes the fixed texts therefore requires `rebuild-index` after the
  upgrade.

While the start is not passed, Cairn serves requests by words with
`semantic_degraded: true` and keeps new facts in the projection outbox.
What happens next depends on the start's code:

- `embedding_unavailable` (no answer, a timeout, an HTTP error other than
  401 and 403, which are `embedding_key_refused`, or a rate limit, the
  confirming round included), `index_store_failed` and
  `embedding_unstable` are retried: `semantic_index_retrying`, then retries
  with backoff (from one second, doubling, at most every 30 seconds) until
  the start passes (`semantic_index_recovered`). A stored mismatch is kept
  throughout, and a retry settles it with its round.
- Any other provider code refuses the semantic index until Cairn restarts
  (`semantic_index_refused`): among them `embedding_invalid` (a malformed
  answer, another model's, or vectors the check cannot hold, such as one
  that is not of unit length once normalised; nothing is stored),
  `embedding_key_refused` and `embedding_tls_refused`. An invalid answer to
  a start's confirming round refuses the same way; its pending row stays,
  and the next start holds it.
- Drift, found at the start or at one of its retries, does not refuse the
  start: Cairn serves as after a drift, with projection held.

### While serving

Every hour, beside delivery and never in its path, Cairn reconciles the
drift rows as above (so a recovered database gets what is owed even while
the provider is down), then embeds the texts and compares them with the
references. These events come from that serving check;
`embedding_drift_detected` and `embedding_drift_unsaved` also come from a
start:

- Two answered rounds in a row below 0.9999 are drift:
  `embedding_drift_detected` at error level (`adapter_code:
  embedding_drift`, `similarity`, `canary`).
- One round below the threshold that the next does not repeat:
  `embedding_drift_unconfirmed`.
- One whose confirmation the provider does not answer, answers with
  vectors the check cannot hold, or was not asked because the store has not
  taken the pending row: `embedding_drift_suspected` (with the provider's
  code, `embedding_invalid`, or `index_store_failed`); the mismatch stays
  open and is checked again after a minute.
- Any other provider failure, an answer the check cannot hold included:
  `embedding_drift_check_failed`, never drift, checked again after a
  minute, every minute until a round is answered (at most eight
  single-text requests a minute while the provider is down).
- A pass the database stops (retry, above) asks the provider nothing
  further and runs again after a minute. Without an open mismatch it logs
  only its `embedding_drift_unsaved` line and is not counted; with one (a
  failed write of a new mismatch, or a failed read before an open
  mismatch's confirmation) it also logs, and counts, an
  `embedding_drift_suspected` with `index_store_failed`.

A round stops sending after 30 seconds, but a request already sent can
still finish; how long a check takes is an estimate (about 95 seconds with
its confirmation, longer for a provider that sends headers slowly or a slow
resolver), and a shutdown waits for the request in flight. Searches,
scoring and projection read the refusal again at their last step before a
vector is used or written; these checks narrow but cannot remove the
instant between a confirmation and work already past its last check. That
does not matter in practice: every vector written since the provider
changed, up to a check interval earlier, is already suspect, and the remedy
after a confirmed drift is a rebuild.

### After a drift

From the confirmation on, Cairn answers fresh recall searches by words with
`semantic_degraded: true` and holds new facts in the projection outbox; a
recall-page cursor created before the drift keeps its ranking. The drift
holds until `rebuild-index`, across any number of restarts, even if the
provider answers as it used to again. Facts projected between the change
and its confirmation (up to an hour plus the runtime of two checks, and
while the provider does not answer, as long as that lasts, with a recheck
every minute until it does) already hold the changed model's vectors under
the unchanged space, and nothing else finds them.

If the database refuses the confirmed row, or its answer is lost, the drift
refusal holds in the running process all the same, the failure is logged
as above, and the write is tried again at the next check (while drift
holds, the hourly one) and at shutdown. A
confirmed drift whose confirmed row never reaches the database still holds
after a restart, through the pending row stored before its confirmation was
asked for.

Ask the provider's operators what changed, then, with Cairn stopped, set a
new `model_revision` if the model has changed, or keep the configuration if
they have restored the previous model, and run `rebuild-index` in either
case before starting. `rebuild-index` deletes the references and drift rows
of every space with the index's vectors, in one transaction; the first
start after it takes references from the provider as it is then, so start
only once the provider is the one you intend. A new `model_revision` (or
any other change to the provider recipe) is a new embedding space: its
start never reads another space's references or drift rows and never
deletes them, and while the index holds vectors of the old space it refuses
`embedding_space_rebuild_required` as before.

What stays unguarded is a start that takes references: a new store, a store
restored from a backup, the first start after `rebuild-index`, and a space with no indexed vector whose references cannot
be used. Each takes its references from the provider as it is at that
start.

### Metrics

- `cairn_embedding_drift_checks_total{outcome}`, `outcome` one of `match`,
  `unconfirmed`, `suspected`, `drift`, `unavailable`: every serving check
  that asked the provider (or whose mismatch stayed open because the
  database did not take it), and each drift newly confirmed by a start or a
  start retry, once, whatever the start returned (a shutdown or a cancelled
  start included); not a pass the database stopped without an open
  mismatch, nor a start that finds drift
  already recorded, which asks the provider nothing. It restarts from zero
  with the process.
- `cairn_embedding_drift_min_similarity`: the lowest cosine reported by the
  last serving check or start confirmation that returned one (NaN before
  the first).
- `cairn_embedding_drift_held`: 1 while semantic search is refused for
  drift, whether newly confirmed, found recorded (confirmed or pending) by a
  start, or a start held while its own mismatch is unresolved; 0
  otherwise. It is set again at every start, so an alert on it survives a
  restart.

### Upgrading a store made before these tables

A PostgreSQL database made on the preview baseline that lacked
`cairn_index.embedding_reference` and `cairn_index.embedding_drift` matches
no schema version of this release. Start-up refuses it with
`catalogue_definition_mismatch` before any drift check, and `rebuild-index`
and `repair-index` are refused the same way, as for the preview databases
above. A PostgreSQL backup made on that baseline is refused by this
release's restore, whose definition digest differs. This release has no
`store-move`: on Cairn v2.0.x, recreate the database and load it again
with `cairn store-move` from the stopped SQLite installation or the v0.11
SQLite backup it came from, then upgrade; the first start then takes
references with an empty index, as above.

A PostgreSQL database on the v2.0.6 baseline opens on v3.0.0 in place without
a schema migration. Before running `cairn derive-descriptors` on a database
with v2.0.6's original grants, run `cairn store migrate` to apply the
descriptor writer's grant. Future schema versions also use
`cairn store migrate` (see "Schema versions"). No migration step is packaged
in v3.0.0.

## Semantic search: question vectors

```yaml
semantic:
  enabled: true
  question_vectors: false       # the default
```

With `question_vectors: true`, delivery also embeds the questions a writer
gave a fact with `remember` (at most five), each as a document on its own,
and stores one vector per question in `cairn_index.fact_question`, beside
the fact's body vectors. Recall does not read them yet: switching them on
changes no recall answer.

- The setting is part of no embedding identity. Switching it on or off
  never re-embeds a body. Switched off, the stored question vectors stay
  as they are and are neither written nor audited (the space check below
  still applies); switched on again, the ones still current are reused.
- A fact's questions are embedded on their own, after its body, in as few
  requests as the batch limits allow. Without `semantic.base_url` that is
  one request. With a configured provider, a request closes at
  `max_batch_texts` questions (lower if Cairn's own cap on the size of
  one response, at the provider's native vector width, allows fewer), or
  before its questions, each with `document_prefix`, would pass
  `max_batch_bytes`. Five questions of 200 bytes each take one request at
  the defaults.
- If a request fails, the fact's body vectors stay, its outbox row is
  kept, and the retry embeds the questions alone. A drift or a shutdown
  that arrives while the questions are embedded, or while their write
  waits for the catalogue, writes and deletes nothing and keeps the
  outbox row.
- Switching it on for an existing store makes every fact with questions
  but without current question vectors owed to the index. The start-up
  repair counts the facts that need a new outbox row: a fact whose stored
  vectors are current, or that already has an outbox row of any kind, is
  not counted. If that count is above `delivery.repair_cap`, it queues
  none of them and logs `projection_repair_over_cap` with the count
  (`remaining`). With `repair_cap: 0` the start-up audit does not run at
  all, and nothing is logged. In either case, stop Cairn, run `cairn
  repair-index` (`--dry-run` first to see the count), which queues
  everything owed without a cap, then start Cairn again; delivery embeds
  the questions without embedding current bodies again. Run
  `repair-index` with the same `question_vectors` setting as the server:
  with it off, question vectors are not audited.
- The questions' vectors carry their own identity, from the embedding
  space and the way questions are embedded. A release that changes the
  way makes them owed, and the start-up repair (within the cap) or
  `repair-index` replaces them; the body vectors stay.
- Question vectors of a fact without questions, which only damage or a
  stored descriptor that `cairn verify` reports as unreadable can leave,
  are deleted at its next projection, with no request.
- `rebuild-index` deletes every question vector with the body vectors and
  queues every fact. Delivery embeds the bodies again, and the questions
  only while `question_vectors` is on. A fact whose rebuild row is still
  queued when the setting is switched on gets its question vectors when
  that row is delivered, with no repair; a fact whose row was delivered
  while it was off needs a fresh row from the repair above.
- The space check runs whatever the setting: at every start, before
  `repair-index` queues anything (not with `--dry-run`), and in `cairn
  verify`. A question vector of another embedding space refuses semantic
  search with `embedding_space_rebuild_required`, as a body vector does,
  even while `question_vectors` is off. Run `rebuild-index`.
- `cairn verify`'s `semantic_index` counts judge body vectors only.

A PostgreSQL database made on an earlier baseline, without
`cairn_index.fact_question`, is refused with `catalogue_definition_mismatch`
as described under "Upgrading a store made before these tables" above, and
is recreated the same way.

## The environment

Every libpq setting that decides where the process connects, how the
connection is secured and how the session starts is passed explicitly, so
its `PG*` variable is not consulted. One variable refuses the start:
`PGSERVICE` (`store_environment_override`, naming the variable and never its
value). It makes libpq read a service file, which can supply settings that
have no neutral value, a SCRAM key pair that takes precedence over the
configured password among them. Unset it for the Cairn process.

An unrelated ambient variable such as `PG_EXAMPLE_HOST` has no effect.
`PGTZ`, `PGDATESTYLE` and `PGGEQO`
still reach the session as settings: Cairn depends on none of them (the
schema has no date or time type), but an invalid value of any of them stops
every connection.

## Commands

- `backup` and `restore` run on PostgreSQL. `backup` needs
  `--backup-password-file` (the `cairn_backup` role's password) and runs
  beside a serving instance; `restore` needs `--owner-password-file` (the
  `cairn_owner` role's password) and `--attest-trusted-source`, and loads
  only a dedicated empty database. A command-line error (a missing
  `--output` or `--bundle`, an unknown option) exits 2 with
  `invalid_arguments` before the configuration is read; then the
  configuration is read, and a configuration refusal exits 2 with its own
  code, as for `verify`; then a missing password-file argument exits 2 with
  `invalid_arguments`. None of these carries `recovery`, and
  nothing but the configuration file has been read. Every later line is an
  engine refusal (for `restore` with the `recovery` to follow) or one of the
  command's own codes: `internal_error`, `backup_interrupted`,
  `restore_interrupted`, `backup_report_failed` and `restore_report_failed`
  (the operation succeeded; only its result line was lost). The
  procedure, the refusal codes and the recovery for each are in
  [PostgreSQL backup and restore](backup-restore.md#postgresql-backup-and-restore).
  Stop the original instance before starting Cairn on a restored database:
  both carry the same instance ID, and each database has its own lease.
- Use `cairn store migrate` for PostgreSQL schema migrations. The old
  `cairn migrate` command returns `invalid_arguments` (exit 2).
- `rebuild-index` and `repair-index` run on PostgreSQL with Cairn stopped.
  Under the instance lease they only stage durable work and never call the
  embedding provider; the serving instance embeds it once Cairn starts.
  `rebuild-index` clears the index and queues every fact, which is the
  remedy for an embedding drift; `repair-index` queues what the index owes,
  or with `--dry-run` only reports it. With semantic search disabled both
  exit 4 with `retrieval_index_disabled`.
- `serve` exits 3 when it loses its lease, printing
  `{"code": "lease_lost", "status": "error"}`, so a supervisor that restarts on failure starts
  a new process, which takes the lease again or is refused.
- While the database cannot be reached, a request fails within the store's
  wait bound (six seconds with the default timeouts) with `503`
  `dependency_unavailable`, and `/health/ready` answers `503` with status
  `not-ready` within two seconds, using a pooled connection
  when one is left; it answers `200` again once the store does.
  `/health/live` is unaffected.
- psycopg's wheel bundles its own libpq and OpenSSL, which the operating
  system's updates and `pip-audit` do not see, until a later release settles
  the packaging.
