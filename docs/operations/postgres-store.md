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

## The store's TLS certificates

`cairn store secrets` makes a private CA (`ca.key`, `ca.crt`), valid for
825 days, and the server's certificate (`server.key`, `server.crt`), valid
for 397 days and always ending at least a day before the CA. It makes no
server certificate from a CA with less than 30 days left
(`tls_ca_expiring`). Cairn connects with `sslmode: verify-full`, so once
the server certificate expires Cairn cannot reach its store, and once the
CA expires no certificate it issued is accepted.

### Reading the expiry dates

`cairn store tls-expiry --dir DIR` reads `ca.crt` and `server.crt` (never
a key, and it writes nothing) and prints one JSON line: for each, its end
as `not_after` (UTC), the whole days left as `days_left`, and whether it
is `expiring`; for the server certificate also `reissue`, whether a
reissue would replace it now. It exits 0 when neither is expiring and 1
when one is, so a scheduled run can alert on the exit status alone; a
missing or unreadable file is refused with its closed code (exit 4), as
`store secrets` refuses it. In a guided installation the directory is the
installation's `postgres/secrets`; run the command in the Cairn image the
installation uses, as the owner of that directory:

```sh
docker run --rm --pull=never --network=none --user "$(id -u):$(id -g)" \
  --mount type=bind,source=/path/to/installation/postgres/secrets,target=/secrets \
  CAIRN_IMAGE store tls-expiry --dir /secrets
```

`openssl x509 -noout -enddate -in server.crt` shows the same end date.

A certificate is expiring:

- the server's, with less than 60 days left (or already expired). Sixty
  days spans two monthly maintenance windows, and is about a sixth of its
  lifetime;
- the CA, with less than 90 days left: 60 days before the last day a server
  certificate can be made from it.

`serve` warns of the same at start, after `catalogue_verified` and before
`runtime_started`: one `store_certificate_expiring` line (level warning)
for each, with `certificate` (`server` or `ca`), `not_after` and
`days_left`. It reads the server's certificate with one TLS handshake to
the store, made as libpq makes it, verified against `sslrootcert`, with
no login, so the server logs nothing; and it judges the CA in
`sslrootcert` that issued it. A certificate it could not read gives
`store_certificate_unchecked` with `certificate` instead. Neither line
stops the start. Without `verify-ca` or `verify-full` there is no CA to
judge, and nothing is checked. The check runs only at start, so run
`store tls-expiry` on a schedule as well.

### Reissuing the server certificate

```sh
cairn store secrets --dir DIR --reissue-server-certificate [--tls-name NAME ...]
```

Repeat every `--tls-name` the certificate was made with; other names are
refused (`tls_leaf_invalid`). The option makes a new key and certificate
from the existing CA and replaces `server.key` and `server.crt`, at mode
0600; `ca.key` and `ca.crt` are only read and stay byte for byte as they
were, so the copies of `ca.crt` that Cairn and the installer already hold
stay valid. It acts only when the certificate is expiring, so a repeated
run changes nothing: the result lists what it replaced as `reissued`,
empty when nothing was due. A certificate that already ends where its CA
requires (a day before it) is not replaced; only a new CA renews it, and
the CA warning is on by then. Everything else `store secrets` does runs as
usual, under the same lock.

It refuses, changing nothing:

- `tls_certificate_expired`: the CA has expired. (An expired server
  certificate is what a reissue replaces, and is not refused.)
- `tls_ca_expiring`: the CA has less than 30 days left.
- `tls_ca_invalid`: `ca.key` does not match `ca.crt`, or the CA is not one
  `store secrets` made.
- `tls_leaf_not_issued_by_ca`: `server.crt` was not issued by this CA.
- `tls_key_mismatch`: `server.key` does not match `server.crt`.

The pair is staged complete in `.tls-leaf.reissue` first and then renamed
into place. If a reissue is interrupted, run the same command again (or
plain `store secrets`): it finishes or discards the staged pair before it
checks the bundle.

In a guided installation, run it in the image as above, with
`store secrets --dir /secrets --reissue-server-certificate`.

### Rolling it out

PostgreSQL reads its certificate when its container starts: the
container's command copies the two files into a private tmpfs, and a
running server keeps the old ones. So:

1. Reissue as above, and check that `store tls-expiry` reports
   `server.crt` with a later `not_after` and `reissue: false`. It also
   shows `expiring: false` unless the CA has fewer than about 61 days
   left: the new certificate ends a day before the CA, so inside that
   window it still reads `expiring: true`, and the command exits 1 while
   the CA is inside its own 90-day warning. Both need the CA replaced.
2. Restart the PostgreSQL container. For a guided installation, find it
   by its labels and restart it:

   ```sh
   docker ps --filter label=io.cairn.install.instance=INSTANCE_ID \
     --filter label=com.docker.compose.service=postgres --format '{{.Names}}'
   docker restart NAME
   ```

   For the project of `deploy/compose`, `docker compose restart postgres`
   with the files and environment its other commands use. A restart, not a
   reload: the file binds are made again from the new
   files at each start, and the copy into the tmpfs is made then.
3. Cairn loses its lease when PostgreSQL restarts and exits with
   `lease_lost`; its `restart: always` policy starts it again, and its
   start log should then show no `store_certificate_expiring` line for the
   server. Requests fail with `503` while Cairn is still running and the
   store is down, and are refused (or answered by the proxy in front of
   Cairn) while Cairn restarts; Docker's restart back-off can lengthen that
   if PostgreSQL is still starting.

4. In a guided installation with Garden, give Garden a restart of its own once
   Cairn is ready again. Garden uses Cairn's network, which is a new one after
   each start of Cairn: until then Garden's container runs, but its endpoint
   refuses every connection. Find the container with the first command of
   step 2, with `service=garden`, and `docker restart` it; or run
   `./cairn-install resume --name NAME` from the installation's checkout,
   which also checks the endpoint.

The certificate itself needs no installer step: the installer's publisher of
`ca.crt` sees the same file, and a later installer run validates the new pair
as it found it.

### Replacing the CA

A CA cannot be renewed, only replaced: the four TLS files are set aside,
`store secrets` makes a new CA and server certificate, and the new `ca.crt`
goes into the volume that Cairn reads. PostgreSQL and Cairn are stopped
meanwhile, because neither the old CA nor the new one verifies both
certificates. Passwords, roles, facts, credentials and Garden's own TLS files
do not change. The commands depend on the installation:

- [Set up your own Compose deployment](compose-deployment.md#replace-the-certificate-authority);
- [a guided installation](guided-installation.md#replace-the-stores-certificate-authority).

| Case | What is different |
|---|---|
| The CA is expiring (less than 90 days left) | Nothing: plan the stop. The server certificate is renewed with it, so do this instead of a reissue that is due at about the same time |
| The CA has expired | Every new connection to PostgreSQL has failed since the server certificate ended, which was at least a day earlier. A connection that was already open can go on working, so Cairn may still answer, but it does not survive a restart. `--reissue-server-certificate` refuses with `tls_certificate_expired`. No backup can be taken first, and there is no way back |
| `ca.key` or another of the four files is lost | Cairn serves until the server certificate expires or PostgreSQL has to start without its files, but every `store secrets` run refuses with `tls_bundle_inconsistent`. The procedure skips a missing file. There is no way back |
| `ca.key` may have leaked | Do it at once. Cairn checks no revocation list, so it trusts the old CA until it runs with the new `ca.crt`; from then on it rejects certificates of the old one. Do not go back, and delete the old files as soon as the checks pass. Copies of the secrets directory in older host backups still hold the leaked key, beside other credentials: keep protecting them, and after a restore from one, replace the CA again before Cairn goes back into service. If the whole secrets directory leaked, so did the four database passwords, which this does not change |

Repeat every `--tls-name` that the certificate was made with in the
procedure's `store secrets` commands: without them the new certificate carries
only the default names. The way back checks the default names only; with others,
add them to its check, as in
`validate_tls(Path("/old"), tls_names=("postgres", "127.0.0.1", "db.example.org"))`.

Each replacement needs a set-aside of its own. If the first block refuses because
`retired-tls` exists, find out which replacement left it: after a new leak, an
earlier replacement that was never cleaned up does **not** protect you, even if
Cairn works. The block that deletes the old files shows when the CA in use was
made.

Until the new `ca.crt` is in the volume, an interruption leaves Cairn stopped or
unable to connect; it never changes data.

| Interrupted | State | Go on with |
|---|---|---|
| while the files are set aside | some are in `retired-tls.new`; `store secrets` refuses with `tls_bundle_inconsistent` | the first block |
| before the new files exist | PostgreSQL cannot start, also after a reboot: its certificate files are missing | the second block |
| while they are made | staged; the next run finishes or discards them | the second block |
| before or while `ca.crt` is copied into the volume | Cairn cannot connect to PostgreSQL (`catalogue_unavailable`, `data_unavailable`) | the second block |
| before the old files are deleted | Cairn works; `retired-tls` still holds the old CA's key, and a host backup would copy it | the block that checks and deletes |
| on the way back | the old and new files may be mixed; the second block refuses, for example with `tls_ca_invalid` | the way-back block again |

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
- `jit` needs no setting. Cairn turns it off in its own transactions
  (`SET LOCAL jit = off`) and for the `pg_dump` and `pg_restore` it runs,
  because compiling a recall's statement at every execution costs more than
  it saves. `cairn store migrate` and `cairn serve` neither refuse nor change
  a default stored for a role or the database, and other sessions keep it.
  `cairn store bootstrap` refuses any stored default while it creates the
  database or finishes a pending setup, and accepts this one afterwards.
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
| Port not bound | `http.port` already in use, or `http.host` and `http.port` cannot be bound | 3 | `{"code": "http_bind_failed", "status": "error"}` | none; the start itself succeeded, so the log lines are `runtime_started` and `runtime_stopped` |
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

A read of a fact whose body, or whose invalidation reason, is not valid
UTF-8 fails with `store_value_unreadable`. From v3.2.0, `cairn verify` and
`cairn restore` look for such values and refuse with
`stored_text_unreadable`; `verify` exits 4. The refusal carries
`unreadable_texts`: how many `bodies` and `reasons`, how many `facts` they
belong to, and in `fact_ids` the first 100 of those facts by id. It never
shows a text. From v3.5.0, the check also covers the reasons that belong to no
fact: those of proposals, their rejections, disagreements, resolutions and
abandoned turns. Only when it finds any, `unreadable_texts` also has
`other_reasons`, how many, and `others`, which names the first 100, each by its
`table` and its `proposal_id`, its `relationship_id`, or its `session_id` and
`turn_id`. If the check stops at a timeout after it has found some, the
counts are of those. The check runs last, so any other finding is reported first,
and it judges bodies and invalidation reasons inside PostgreSQL, so none of
those leaves the database. A server's start and the scope-index rebuild do not
make this check, so a damaged text does not stop the server. Before v3.5.0, a
damaged reason that belongs to no fact did, as `proposal_integrity_invalid`,
`memory_value_invalid` or `session_integrity_invalid`, and `cairn verify` did
not name it. From v3.3.0, a start also refuses a fact body or invalidation reason
that PostgreSQL itself cannot read, for example because a stored part of it is
lost. The database is then damaged, and the code is `custody_value_invalid`,
or that of an earlier check that reads the text, such as
`session_integrity_invalid`: restore a backup. The first start
after an upgrade refuses such a text of any age, because it has to read every
older text.

From v3.3.0, while a fact body cannot be read, the other facts are served as
before:

- `recall` leaves the fact out and counts it in `omitted.unreadable`, for a
  caller who may read it; `recall-page` leaves it out and reports
  `selection_complete` false. `retrieve` leaves it out without a count. Each
  such read logs the warning `fact_body_unreadable`, which does not name the
  fact: run `cairn verify` for its ID.
- Projection delivery passes a queued entry of that fact, logs
  `projection_outbox_row_unreadable` with the entry's `work_id` on each pass,
  and keeps the entry. It is delivered once the body has been repaired.
- With semantic search configured, the index repair at a server's start and
  `cairn repair-index` queue one entry for the fact, which waits in the same
  way. The semantic index check, which on such a store runs only with
  `cairn verify --accept-unreadable-texts`, counts it as defective, or as
  missing when it was never indexed.

In v3.2.0 and before, one such body fails every `recall` whose scope covers
the fact, stops projection delivery at its queued entry and fails the index
repair.

From v3.4.0, a fact whose body cannot be read can be invalidated, corrected or
superseded like any other, alone or in a batch: that reads no body. Before,
one such fact failed the whole request. `history`, `suggest`, `disagree`,
`resolve`, `promote` and the proposal operations still fail with
`store_value_unreadable` when they need the fact, but only for a caller who may
read it. Any other caller gets the refusal it gets for an intact fact.

An invalidation reason that cannot be read fails `history`, and a `suggest`
that names the invalidated fact or its replacement in `fact_ids`, whenever
there is no replacement or the caller may read it; `history` even if the budget would have left the correction out.
From v3.5.0, a caller who may not read the replacement gets the `history` it
gets for an intact reason; before, that failed too.

The reason of a disagreement, or of its resolution, that cannot be read fails
no read. `recall`, `recall-page`, `history` and `suggest` leave out the
disagreement with its resolutions, or that resolution alone, and
`disagreement_context_incomplete` is true for its facts. No larger budget
brings it back. For a caller who may read it, each such read logs the warning
`relationship_reason_unreadable` with its `relationship_id`. Any other caller
gets the answer it gets for an intact reason. Before v3.5.0, one such reason
failed the whole request.

From v3.5.0, a proposal's reason that cannot be read, its own or that of its
rejection, fails `proposal-read`, `proposal-accept`, `proposal-reject` and a
repeated `propose` only for a caller who may read the proposal. Before, its
own reason failed them for any caller, which told that the proposal exists.
`proposal-list` leaves such a proposal out, counts it in `unreadable` for a
caller who may read it, and pages past it; before, it failed. A source whose
body cannot be read no longer fails `proposal-list`, which shows nothing of
that body; `proposal-read` of such a proposal still fails.

Each page of `proposal-list` that leaves one out logs the warning
`proposal_reason_unreadable` with its `proposal_id`.

The reason of an abandoned turn that cannot be read fails only a `session-read`
of that turn, which its session's own principal alone can make.

From v3.5.0, a repeat of a `remember` with several facts returns its receipt
even when their bodies cannot be read; if the kept hash of such a body in
`cairn.text_hashes` is missing or wrong too, that fact's entry in
`fact_indexes` is null.

Earlier releases only measured the length of these values, so an earlier
release's successful `cairn verify` does not show that they can be read.

`cairn verify --accept-unreadable-texts` accepts this finding and no other:
it exits 0 and reports the same `unreadable_texts`. Use it wherever a
procedure asks for a successful `cairn verify` of a catalogue whose
unreadable texts you have already accepted. Where Cairn compares two stored
texts, for example a proposal's with that of the fact it became, it cannot
compare them once one is unreadable. A change to the other then goes unnoticed
until the first start of v3.3.0 or later. From then on a digest checks them:
that of each write by v3.3.0 or later, in its audit event, and that of all the
older writes of a realm, in the realm's
[checkpoint](#the-first-start-after-the-upgrade). With each digest, the SHA-256
of the bodies and invalidation reasons it covers is kept in `cairn.text_hashes`, and
`cairn verify` and a server's start take that hash in the place of a text that
is not valid UTF-8. So any other change to those rows, or to a stored result
that the digest covers, is refused as `custody_binding_mismatch`, as is a
damaged text whose kept hash is missing or wrong. A text that was already
damaged when the checkpoint was written is the exception: the digest covers it
as it was, so without a right kept hash the server still starts, and
`cairn verify` reports `custody_text_hash_invalid`.

No hash is kept of a reason that belongs to no fact. While one cannot be read,
`cairn verify` and a server's start still judge the rest of its row, its receipt
and its audit event, with these limits:

- While the reason of a proposal or of its rejection is damaged, Cairn proves
  only that the rows, the stored results, the facts and the audit events of that
  proposal and its decision agree with each other, not that they are what was
  written: an edit that keeps them in agreement goes unnoticed until the reason is
  repaired. That includes another source fact, with its classification, or another
  target scope for the proposal; a rejection moved to another proposal; an
  acceptance moved to another proposal of the same source and target whose reason
  is damaged too; and, in a store written before v3.3.0 and not started since, an
  acceptance turned into an ordinary promotion. The digest of the command would
  show these, but it covers the reason and cannot be computed without it.
- The stored result of an abandoned turn repeats the reason, and the digest is
  checked with that copy, in full.
- No digest of a disagreement or a resolution is compared with its reason, damaged
  or not.

Cairn never stores such a text, so the damage came from outside Cairn: find its
cause. Once a digest covers the text, repair it only with the bytes that the
digest covers. Those are its original bytes, unless the text was already
damaged when the checkpoint was written: then it can only stay as it is. Once
it can be read, any other text is `custody_binding_mismatch`, for
`cairn verify` and at a server's start, which then refuses. Without the original bytes, restore a backup from before the
damage, or keep the text as it is and accept it with the option above. The
option does not help after `custody_binding_mismatch`. If only the kept hash
was lost as well, the original bytes turn that finding into
`custody_text_hash_invalid`, whose repair is below; otherwise restore a backup.
A reason that belongs to no fact can be repaired at any time, but only with its
original bytes. Another text is refused as `proposal_integrity_invalid` or
`session_integrity_invalid`, also at a start, or, for a disagreement or a
resolution, goes unnoticed.

To list every affected fact when
there are more than 100, run this as `cairn_owner` on the database, with
Cairn stopped or running. It changes nothing, and prints ids and never a
text:

```sql
SELECT text, fact_id FROM (
  SELECT 'body' AS text, fact_id, body AS value FROM cairn.facts
  UNION ALL
  SELECT 'reason', fact_id, reason FROM cairn.fact_invalidations
) AS texts
WHERE encode(value, 'hex') !~ '^([0-7].|(c[2-9a-f]|d.)[89ab].|e0[ab].[89ab].|(e[1-9a-c]|e[ef])[89ab].[89ab].|ed[89].[89ab].|f0[9ab].([89ab].){2}|f[1-3]([89ab].){3}|f48.([89ab].){2})*$'
ORDER BY fact_id, text;
```

`other_reasons` counts every damaged reason that belongs to no fact, but `others`
names no more than 100. This lists them all, each by its table and by the
ids that `others` gives, those of an abandoned turn as
`<session_id>/<turn_id>`:

```sql
SELECT name, id FROM (
  SELECT 'memory_disagreements' AS name, relationship_id AS id, reason AS value
  FROM cairn.memory_disagreements
  UNION ALL
  SELECT 'memory_proposal_decisions', proposal_id, reason
  FROM cairn.memory_proposal_decisions
  UNION ALL
  SELECT 'memory_proposals', proposal_id, reason FROM cairn.memory_proposals
  UNION ALL
  SELECT 'memory_resolutions', relationship_id, reason
  FROM cairn.memory_resolutions
  UNION ALL
  SELECT 'memory_session_abandonments', session_id || '/' || turn_id, reason
  FROM cairn.memory_session_abandonments
) AS texts
WHERE encode(value, 'hex') !~ '^([0-7].|(c[2-9a-f]|d.)[89ab].|e0[ab].[89ab].|(e[1-9a-c]|e[ef])[89ab].[89ab].|ed[89].[89ab].|f0[9ab].([89ab].){2}|f[1-3]([89ab].){3}|f48.([89ab].){2})*$'
ORDER BY name, id;
```

`cairn verify` and `cairn restore` also check every row of
`cairn.text_hashes`. `verify` refuses a fault as `custody_text_hash_invalid`,
exit 4, with or without `--accept-unreadable-texts`; `restore` refuses the
bundle as `verification_failed`:

```json
{"code": "custody_text_hash_invalid", "status": "error", "text_hashes": {"missing": 0, "rows": [{"fact_id": "<fact_id>", "fault": "uncovered", "text": "reason"}], "uncovered": 1, "wrong": 0}}
```

`rows` names the first 100 faults, each by its fact and by `text`, `body` or
`reason`. The three counts are of all faults, or, if the check stops at a
timeout after it has found some, of those. A `missing` or `wrong` hash is one that a
custody digest covers. An `uncovered` one belongs to a text that no digest
covers: an older one before the first start of v3.3.0 or later, or the reason
of a fact that is still valid.
Cairn writes none of these. The facts and their history are intact, and a
server starts and serves, but:

- if the text of a `missing` or `wrong` hash is damaged later, the finding is
  `custody_binding_mismatch` and the server no longer starts;
- an `uncovered` `reason` stops no write. Once that fact is corrected or
  invalidated, the row is `wrong`, or correct if it is the hash of the new
  reason;
- a bundle taken now cannot be restored. A backup does not make this check, so
  run `cairn verify` before you rely on one.

To repair it, stop Cairn and run `cairn verify` once more: its list is safe to
act on only while nothing has changed since. Then, as `cairn_owner` on the
database, run this for each row, with its `fact_id` in both places. It is for
`body`; for `reason`, write `'reason'` for `'body'` twice, `sha256(reason)` and
`cairn.fact_invalidations`. For an `uncovered` row, leave out the `INSERT`.

```sql
BEGIN;
ALTER TABLE cairn.text_hashes DISABLE TRIGGER trg_text_hashes_no_delete;
DELETE FROM cairn.text_hashes WHERE fact_id = '<fact_id>' AND text = 'body';
ALTER TABLE cairn.text_hashes ENABLE TRIGGER trg_text_hashes_no_delete;
INSERT INTO cairn.text_hashes (fact_id, text, sha256)
SELECT fact_id, 'body', sha256(body) FROM cairn.facts WHERE fact_id = '<fact_id>';
COMMIT;
```

Repeat until `cairn verify` finds no such row, then start Cairn and take a new
backup.

A custody digest covers assertions, facts, invalidations and the stored result, and
only `cairn verify`, a server's start, a restore and the scope-index rebuild
compare it: a read or a replay serves a changed row as it stands. Verification checks the other tables
in their own ways. For evidence records, payload copies, the outboxes,
principals, credentials and grants that is only for legal values and agreement
with each other, and the projection caches are not checked at all. So a change
to one of those can go unnoticed. The
[contract](../specs/cairn-v0.1-contract.md) has the full list.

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
packages three steps, so its head is version 4:

- `drop_projection_caches` (version 2, from v3.2.0) drops
  `cairn.projection_extraction_cache` and
  `cairn.projection_embedding_cache`, unused since v3.0.0, with their grants
  and any rows they still hold.
- `text_hashes` (version 3, from v3.3.0) creates the empty table
  `cairn.text_hashes`, in which each later write keeps the SHA-256 of its fact
  bodies and invalidation reasons. It changes no existing row. The hashes of
  the older texts follow at the
  [first start](#the-first-start-after-the-upgrade).
- `activation_guard` (version 4, from v3.3.0) adds a trigger to
  `cairn.store_activation`, the table of the
  [activation receipt](#who-may-write-the-activation-receipt), that refuses an
  insert by any role but the table's owner. It changes no existing row: a
  receipt already present stays.

`cairn store migrate`
applies every pending step in one transaction and prints, on success,
`"outcome"` `created` (an empty database built to the head), `current`
(already at the head) or `migrated` (with `"previous_schema_version"` and
`"applied"`, the steps' names in order), always with `"schema_version"`,
the version the catalogue now holds. A refused or interrupted migration
rolls back to the version it found. The grants follow in a transaction of
their own, so an error there, or a connection lost at the commit
(`migration_outcome_unknown`), can leave the catalogue migrated without them.
After an upgrade, start-up then refuses it as `catalogue_schema_behind`,
because every write would fail. Running the command again is safe in every
case and applies them. The operator's procedure is
[Upgrading across a schema version](#upgrading-across-a-schema-version). Serving
never migrates, and `cairn store migrate` refuses while Cairn or another
command owns the database (`catalogue_in_use`), as it refuses while a
session such as a running backup holds a lock on a Cairn table past its
lock timeout.

`cairn backup` takes only a catalogue at the head; one behind is refused
as `catalogue_schema_behind`. `cairn restore` accepts a bundle from any
schema version of this release, loads it at that version and applies the
pending steps before it activates the target; a bundle from a later release
is `bundle_incompatible` (see
[Bundles from an earlier schema version](backup-restore.md#bundles-from-an-earlier-schema-version)).

Start-up (`serve`, `verify`, `bootstrap`, `recover`, `rebuild-index`,
`repair-index`) compares the catalogue's definition with each packaged
version's. Each refusal is exit 3, printed by `serve`, `rebuild-index` and
`repair-index` as
`{"code": "data_unavailable", "detail": "<code>", "status": "error"}` and by
`verify`, `bootstrap` and `recover` as
`{"code": "catalogue_unavailable", "detail": "<code>", "status": "error"}`.

| Code | Meaning | Remedy | `cairn store migrate` |
|---|---|---|---|
| `catalogue_schema_behind` | the definition is an earlier version's of this release, or `cairn store migrate` was interrupted before it applied the grants | after an interrupted migration, run `cairn store migrate` with this release again: it prints `current` and applies the grants. Otherwise, stop Cairn and take a backup with the release that last served this database, before switching to this release (this release's `cairn backup` refuses a catalogue behind it as `catalogue_schema_behind`); then run `cairn store migrate` with this release | applies the pending steps |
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

### Who may write the activation receipt

Start-up accepts a catalogue that passes its other checks once
`cairn.store_activation` holds a receipt, and it does not judge who wrote it.
From schema version 4 a trigger refuses an insert, with SQLSTATE `23Q01` and
the message `store_activation_ownership`, unless the current role is the
table's owner, `cairn_owner`. Cairn itself writes the receipt as that role.
The table's privileges alone do not ensure this: a login that is a member of
PostgreSQL's predefined role `pg_write_all_data`, and inherits its rights or
takes them with `SET ROLE`, can insert into every table without a grant on
it, and could so have activated a restored database that
restore had not verified.

The trigger closes that one way and no other:

- `cairn_owner` and a superuser can disable or drop it. Start-up refuses the
  catalogue as `catalogue_definition_mismatch` while it is off, but not once it
  is back. A superuser, or a role granted `SET` on `session_replication_role`,
  can set that parameter to `replica` in its own session, where the trigger
  does not run, and start-up cannot see that afterwards.
- A superuser can act as the owner with `SET ROLE`, and so can a member of
  `cairn_owner` unless the membership was granted `WITH SET FALSE`. Without
  `SET ROLE` they are refused too.
- A member of `pg_write_all_data` can still add rows to Cairn's other tables,
  and change rows no trigger protects. Give that role to no login that can
  connect to Cairn's database.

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
  definition is met before the proof, so a missing `EXECUTE`
  on a routine is not reported for an old database.

## Upgrading across a schema version

Follow this when the release you are moving to has a later
[schema version](#schema-versions) than the one that serves now. v3.0.x and
v3.1.x are at version 1, v3.2.0 is at version 2, and v3.3.0 is the first
release at version 4, which v3.4.0, v3.5.0 and v3.6.0 keep; one run applies
every step in between. From v2.0.x, follow the [v2 upgrade guide](../install.md#upgrade-from-cairn-v2)
instead. A [guided installation](#a-guided-installation) takes another route,
below.

These commands are for the reference Compose project of `deploy/compose`.
For another PostgreSQL deployment, run the same `cairn` commands in the same
order with your own tooling. Keep each release's checkout in its own
directory and keep the old image and the pre-upgrade bundle until you have
accepted the new release: going back needs both.

Set these in a Bash shell, with your own paths, and again in every new shell.
`instance_env` is the env file the project runs with; its `CAIRN_CONFIG_FILE`
must be an absolute path. The configuration file and the database name are read
from it, so the configuration's database line must be plain: two spaces,
`database: ` and the name, without quotes or a comment. The block ends by
printing the live database; if it prints `Stop` instead, correct what it names
before going on. The password files, `$backups`
and a bundle must meet the
[ownership and mode requirements](backup-restore.md#in-the-reference-compose-project)
for UID 65532; the owner password is mounted read-only, for the one command
that needs it. If your project uses further Compose files, add them to the
function.

```sh
old_release=/srv/cairn/v3.2.0
new_release=/srv/cairn/v3.3.0
instance_env=/srv/cairn/instance.env
project=cairn
backups=/srv/cairn/backups
backup_password=/srv/cairn/secrets/cairn-backup-password
owner_password=/srv/cairn/secrets/cairn-owner-password
release="$old_release"
config="$(sed -n 's/^CAIRN_CONFIG_FILE=//p' "$instance_env")"
read_database() { sed -n 's/^  database: \([a-z0-9_]*\)$/\1/p' "$config"; }
database="$(read_database)"
compose() {
  env -i PATH="$PATH" HOME="$HOME" \
    docker --host unix:///var/run/docker.sock compose \
    --env-file "$release/deploy/images.lock" --env-file "$instance_env" \
    -p "$project" -f "$release/deploy/compose/compose.yaml" \
    -f "$release/deploy/compose/compose.postgres.yaml" "$@"
}
take_backup() {
  compose run --rm --no-deps -T \
    -v "$backup_password":/run/cairn-backup-password:ro \
    -v "$backups":/backups \
    cairn backup --config /etc/cairn/config.yaml --output /backups \
    --backup-password-file /run/cairn-backup-password
}
confirm_live() {
  database="$(read_database)"
  container="$(docker --host unix:///var/run/docker.sock ps -aq \
    --filter "label=com.docker.compose.project=$project" \
    --filter label=com.docker.compose.service=cairn \
    --filter label=com.docker.compose.oneoff=False)"
  mounted="$(docker --host unix:///var/run/docker.sock inspect --format \
    '{{range .Mounts}}{{if eq .Destination "/etc/cairn/config.yaml"}}{{.Source}}{{end}}{{end}}' \
    "$container")"
  if [ -n "$database" ] && [ "$mounted" = "$config" ]; then
    echo "Live database: $database"
  else
    echo "Stop: Cairn uses '$mounted'; selected '$config', database '$database'" >&2
    return 1
  fi
}
confirm_live
```

1. Build the new image, under the name its `images.lock` gives. Nothing that
   is running changes. The two releases must name different images, or the
   build would replace the old one.

   ```sh
   image_name() { sed -n 's/^CAIRN_IMAGE=//p' "$1/deploy/images.lock"; }
   if [ "$(image_name "$old_release")" = "$(image_name "$new_release")" ]; then
     echo "Stop: both releases name the same image" >&2
   else
     docker build --pull=false --tag "$(image_name "$new_release")" "$new_release"
   fi
   ```

2. Pause every caller and scheduled job, then take a backup with the current
   image. Copy the bundle off the host and
   [check the copy](guided-installation.md#check-a-bundle). The new image
   cannot take this backup: it refuses the old schema.

   ```sh
   take_backup
   ```

3. Stop Cairn, leave PostgreSQL running, and keep the result of `verify` to
   compare with step 6. If it refuses with
   [`stored_text_unreadable`](#refusals-as-the-operator-sees-them), repair those
   texts now, while Cairn is stopped, and begin again at step 2. Keep the first
   bundle: it is the way back if the repair goes wrong. After step 6
   they can no longer be repaired. v3.0.x and v3.1.x do not make this check:
   coming from one of them, also run the
   [query that lists such texts](#refusals-as-the-operator-sees-them) now.
   Otherwise step 6 is the first to find them.

   ```sh
   compose stop cairn
   compose run --rm --no-deps -T cairn verify --config /etc/cairn/config.yaml
   ```

4. Select the new image. Every later `compose` command in this shell uses it.

   ```sh
   release="$new_release"
   ```

5. Migrate, and act on the outcome (below).

   ```sh
   confirm_live && compose run --rm --no-deps -T \
     -v "$owner_password":/run/cairn-owner-password:ro \
     cairn store migrate --config /etc/cairn/config.yaml \
     --owner-password-file /run/cairn-owner-password
   ```

6. Verify, and go on only if it succeeds: the start fixes the rows as they are
   ([below](#the-first-start-after-the-upgrade)). Until then
   `unbound_write_count` is the number of older writes. If a damaged text
   cannot be repaired, add `--accept-unreadable-texts` to `verify` below. The
   block starts Cairn only if `verify` succeeds. Then check that it is ready
   and runs the new image.
   The `curl` address is the instance's `CAIRN_HOST_PORT`.

   ```sh
   compose run --rm --no-deps -T cairn verify --config /etc/cairn/config.yaml &&
     compose up -d --wait --wait-timeout 300 --no-deps --force-recreate cairn
   compose ps cairn
   curl --fail --silent --show-error http://127.0.0.1:8080/health/ready
   ```

7. Take a backup with the new image and export it, then resume callers. The
   old release cannot restore this bundle.

   ```sh
   take_backup
   ```

| `store migrate` result | Meaning | Next |
|---|---|---|
| exit 0, `"outcome": "migrated"` | the pending steps were applied and committed | step 6 |
| exit 0, `"outcome": "current"`, `schema_version` the new release's (4 for v3.3.0) | already migrated, for example by an earlier run | step 6 |
| exit 0, `"outcome": "current"`, a lower `schema_version` | the old image ran, and nothing changed | steps 4 and 5 |
| exit 0, `"outcome": "created"` | the configuration names an empty database, and an empty catalogue was built in it | stop: this is not your catalogue. Correct the configuration |
| exit 3, `migration_outcome_unknown` | the connection failed during the commit, so the migration may or may not have committed | run step 5 again: it answers `current` if it had, `migrated` if not |
| exit 4, `catalogue_in_use` | Cairn, a running backup or another command holds the database | stop it, then run step 5 again |
| exit 4, `migration_leaves_schemas` with a `hint` | something outside Cairn's schemas changed meanwhile, for example another application's role settings on the same server; nothing was applied | run step 5 again; if it is refused again, find what makes the change |
| any other error | a refusal, or a failure before or after the commit | fix the cause and run step 5 again, which is safe |

The steps and the grants that follow them are two transactions, so an error
does not prove that nothing was migrated. To find out, run `verify` with the
old image: `catalogue_schema_ahead` means that the migration committed. The
new image refuses it as `catalogue_schema_behind` until the grants are applied
too: run step 5 again.

If the new image is started before the migration, it changes nothing: it
exits 3 with `catalogue_schema_behind`, and its restart policy repeats that.
Run `compose stop cairn` and continue at step 5, or, if you have no backup
yet, set `release="$old_release"` and begin at step 2.

### The first start after the upgrade

From v3.3.0 each write's audit event carries a digest of its rows. The first
start on a catalogue with older writes adds one more event to each realm that
has them, its checkpoint: a digest of all those writes as they stand. It is
written after the start's own verification has passed and before anything is
served, and logged as `custody_checkpoint_written` with the realm, the number
of writes and rows, and the time. No other command writes it, and a later start
adds nothing.

- **It cannot be undone.** A later change to an older row, made outside Cairn,
  is then refused as `custody_binding_mismatch`, a repair of a damaged text
  included. So repair such texts before, as in steps 3 and 6 above.
- **It does not look back.** The checkpoint shows that a row has not changed
  since. It cannot show that it was unaltered before.
- **It adds little time.** On the maintainers' machine it took 0.3 seconds for
  5,000 facts and 7 seconds for 100,000, and no measurable extra memory; the
  verification of the same start took 3 and 48 seconds. Readers of the database
  do not wait for it. A session that takes Cairn's write lock does, but while a
  server starts, only something outside Cairn could be one.

All realms are bound together or not at all. A start that is refused or
interrupted before that is complete leaves the catalogue as it was, and the
next start tries again:

| `serve` prints | Meaning | Next |
|---|---|---|
| `custody_checkpoint_failed` | the rows were no longer as this start had verified them, or the checkpoint could not be written; nothing was written | something else changed the database during the start: find it and stop it, then run `cairn verify` and start again |
| `custody_value_invalid` | PostgreSQL cannot read an older row; nothing was written | the database is damaged: restore a backup from before the damage |
| `catalogue_unavailable` or `data_unavailable` | the connection or the ownership was lost, a statement took too long, the server was told to stop, or the outcome of the commit is unknown | start again: it finds the checkpoints or writes them |
| `custody_checkpoint_invalid` | a realm holds a second checkpoint, or one that covers nothing. Cairn writes neither | the audit chain was written to from outside Cairn: restore a backup |
| any other finding | the catalogue did not verify, and no checkpoint was tried | as for `cairn verify` |

A bundle from before this start restores as usual, and the first start on the
restored catalogue writes the checkpoint. A bundle from after it carries the
checkpoint, and gets no other.

### Going back

**Before the migration committed**, select the old image again. Nothing is
lost.

```sh
release="$old_release"
compose up -d --wait --wait-timeout 300 --no-deps --force-recreate cairn
```

**After it committed**, the old release refuses the catalogue with
`catalogue_schema_ahead`, and there is no down-migration. Restore the
pre-upgrade bundle with the old image into a new, empty database beside the
migrated one. This loses every write made since the backup, and every
credential or grant revoked since then is valid again.

1. Pause callers. While the new release still serves, save the later writes you
   want to keep. In each realm, `POST /v1/read-audit-events` with an empty
   `scope_prefix` and with `after_sequence` set to that realm's `sequence` in
   the pre-upgrade backup's `audit_boundary`; repeat with the returned
   `next_after_sequence` until it is null. Events hold no content: read a fact
   by its ID with `POST /memory/v2/history` and a payload with
   `POST /v1/read-evidence`. Note the facts invalidated or corrected too, since
   they come back as they were.

2. Take a last backup, stop Cairn and list the revocations. Keep those later
   than the pre-upgrade bundle. Save this as `revocations.sql`:

   ```sql
   SELECT revoked_at, 'credential' AS kind, credential_id AS id, reason_code
     FROM cairn.credential_revocations
   UNION ALL
   SELECT revoked_at, 'grant', grant_id, reason_code FROM cairn.grant_revocations
   ORDER BY 1;
   ```

   ```sh
   release="$new_release"
   take_backup
   compose stop cairn
   confirm_live && compose exec -T postgres sh -c \
     'PGPASSWORD="$(cat /run/secrets/postgres_password)" exec psql -X -U postgres -d "$1"' \
     sh "$database" < revocations.sql
   ```

3. Choose a name that no database on the server has yet. Save the SQL for
   [a cluster that already has the three roles](backup-restore.md#the-target-a-dedicated-empty-database)
   as `target.sql`, in the variant for the bundle's `pgvector_schema`, and
   create the database:

   ```sh
   new_database=cairn_restored
   sed "s/cairn_restored/$new_database/g" target.sql | compose exec -T postgres sh -c \
     'PGPASSWORD="$(cat /run/secrets/postgres_password)" exec psql -X -q -U postgres -d postgres'
   ```

4. Switch the configuration to it, keeping a copy that names the migrated
   database, and select the old image. Go on only if this prints the new name.

   ```sh
   if [ -n "$database" ] && [ -n "$new_database" ] &&
     [ "$database" != "$new_database" ]; then
     cp -p "$config" "$config.$database" &&
       sed -i "s/^  database: $database\$/  database: $new_database/" "$config"
   fi
   release="$old_release"
   confirm_live
   ```

5. Restore the bundle of step 2 of the upgrade, and verify. Compare the result
   with the one kept in step 3 of the upgrade.
   [`search_drift`](#refusals-as-the-operator-sees-them) with `missing` rows
   is normal until Cairn has served for a while.

   ```sh
   bundle="$backups/cairn-backup-..."   # the directory that backup printed
   compose run --rm --no-deps -T \
     -v "$owner_password":/run/cairn-owner-password:ro \
     -v "$bundle":/backup/bundle:ro \
     cairn restore --config /etc/cairn/config.yaml --bundle /backup/bundle \
     --owner-password-file /run/cairn-owner-password --attest-trusted-source
   compose run --rm --no-deps -T cairn verify --config /etc/cairn/config.yaml
   ```

6. Start the old release with callers still paused. Revoke the listed
   credentials and grants again, and re-enter or invalidate the facts you noted.
   Only then resume callers.

   ```sh
   compose up -d --wait --wait-timeout 300 --no-deps --force-recreate cairn
   ```

The project's own configuration now names the restored database, so a later
upgrade or return starts from it. Keep the migrated database, and the copy of the
configuration that names it, until you no longer need them.

With semantic search, the restored store has no vectors. Facts that were still
waiting for one when the backup was taken are delivered after the start. The
start queues the others by itself only if they are at most
`delivery.repair_cap` (default 50). If there are more, it queues none of them
and logs `projection_repair_over_cap`; with a cap of 0 it does not look and logs
nothing. Search by meaning does not find them until you stop Cairn, run
`cairn repair-index` or raise the cap, and start it again. Every fact is then
[sent to the provider again](backup-restore.md#spend-after-a-restore).

### A guided installation

`cairn-install` has no in-place upgrade. It records the source checkout's path
and content, builds the image from it and writes that image into the
installation's `compose.yaml`. `resume` refuses a changed checkout or another
`--source`, and `resume` and `rollback` refuse an edited `compose.yaml`. Do not
run a newer image's `cairn store migrate` against the installation's database:
the next `resume` puts the old image back, which then refuses the migrated
catalogue with `catalogue_schema_ahead`. `rollback` stops the containers and
keeps the data; it does not undo a migration.

The supported route is to replace the installation: back it up with the old
release, remove it, and restore the bundle with the new release's installer,
which migrates it. Read
[what a restore brings back](guided-installation.md#restore-from-a-backup)
first. It gives a new administrator credential; callers' credentials keep
working. A managed Garden is not in Cairn's bundle. When the new release is
v3.5.0 or later, its `garden-add` brings Garden back from an archive of its own,
which you must take before the old installation is removed: steps 2 and 5. An
earlier release cannot, so an installation whose Garden you must keep then stays
on the old one. `garden-upgrade` changes Garden alone.

1. Leave the old checkout unchanged and put the new release in another
   directory. Pause callers and let Garden's participants finish.
2. With a managed Garden, first run `garden-backup` from the old checkout, with
   `--output` outside the installation's directory, as step 1 of
   [Move Garden to a new installation](managed-garden.md#move-garden-to-a-new-installation)
   shows. Messages sent after it are lost. Then take the
   [backup](backup-restore.md#in-a-guided-installation), and stop Cairn with
   the function that section defines: `installation stop cairn`. Now
   look for damaged texts, which the bundle holds too: run the query under
   [Refusals as the operator sees them](#refusals-as-the-operator-sees-them),
   which works with every v3 release. If it lists any and you have the original
   bytes, repair them while Cairn is stopped, and take another backup. Keep the
   first bundle: it is the way back if the repair goes wrong. What you cannot
   repair, the new installer restores only with `--accept-unreadable-texts`, as
   it is.
3. [Rehearse the restore](#rehearse-the-restore) of that bundle with the new
   release. Go on only if it is accepted: after the blitz, a refusal would leave
   you without an installation. Write down what the install in step 4 needs too:
   `--accept-unreadable-texts`, if you accepted damaged texts, and, if the bundle
   has several realms, `--restore-realm` with the one to recover the administrator
   in. With a managed Garden that is `local`.
4. With a managed Garden, know the way back before you remove anything: an
   installer before v3.5.0 brings back Cairn alone, and cannot add a Garden with
   the same participants to it. Going back with Garden takes the newer installer,
   as shown below. Then follow
   [Replace a damaged installation on the same host](guided-installation.md#replace-a-damaged-installation-on-the-same-host):
   run `status` and `blitz` from the old checkout, and
   `install --restore-from` from the new one, with the options from step 3.
   Between the two, the bundle is the only copy of the data, so check its copy
   first.
5. With a managed Garden, run `garden-add --garden-backup` from the new checkout,
   as step 4 of
   [Move Garden to a new installation](managed-garden.md#move-garden-to-a-new-installation)
   shows. It gives each participant a new credential; the tokens agents already
   have keep working too, unless you revoked them.
6. Take a backup, which the same guided command now makes with the new image,
   then resume callers.

To go back before the blitz, run `./cairn-install resume --name NAME` from the
old checkout. To go back after it, which loses later writes and revocations as
above:

1. Pause callers and save the later writes, as in step 1 of
   [Going back](#going-back).
2. Take a last backup and stop Cairn, as in step 2 above. List the revocations,
   with `revocations.sql` from [Going back](#going-back), before the blitz
   deletes the database:

   ```sh
   installation exec -T postgres sh -c \
     'PGPASSWORD="$(cat /run/secrets/postgres_password)" exec psql -X -U postgres -d cairn' \
     < revocations.sql
   ```

3. Run `status` and `blitz` from the new checkout, then
   `install --restore-from` from the old one, with the bundle taken before the
   upgrade and the options you wrote down in step 3 above. The installer starts
   Cairn itself: keep callers paused. With a managed Garden, run
   `install --restore-from` from the new checkout instead, with
   the same options and `--source /path/to/old/cairn-checkout`, then its
   `garden-add --garden-backup` with the Garden archive from before the upgrade, as the end of
   [Move Garden to a new installation](managed-garden.md#move-garden-to-a-new-installation)
   describes.
4. With the new administrator credential, revoke the listed credentials and
   grants again. Re-enter or invalidate the facts you noted, then resume callers.

#### Rehearse the restore

From v3.5.0 a restore refuses a store that has lost rows, such as the record of a
revocation. Earlier releases give no warning, so find out while the old
installation still exists. The new release's `rehearse-restore` restores the bundle into a
spare database on the old installation's own PostgreSQL server. No Cairn serves
that database, so no credential works on it. Do not try
`install --restore-from` beside the old installation instead: it is refused with
`instance_exists`, because two installations of one instance must never serve.

It proves that the new release accepts this bundle: it loads, migrates and
verifies it. It does not prove that the new installation will start on this
host, and it does not check Garden's archive. You can also rehearse days earlier
with any recent bundle, while Cairn serves; repeat it with the bundle you will
install from.

The old installation's PostgreSQL container must be running. Its server does the
work, so expect load on it for as long as a restore of your store takes. The
restore runs the bundle's SQL as `cairn_owner` on the server that holds your real
database: use only a bundle you took and kept yourself
([Never restore a bundle from an unknown source](backup-restore.md#never-restore-a-bundle-from-an-unknown-source)).
Run this from the **new** release's checkout, v3.6.0 or later, as the user who
installed, with the absolute path of the bundle:

```sh
./cairn-install rehearse-restore --name notes \
  --bundle /backups/cairn-backup-INSTANCE-TIME --attest-trusted-source
```

With `--attest-trusted-source` you state that the bundle is this instance's own
backup and stayed in your custody. If you installed with `--state-root`, add it. If step 2 left damaged texts that you
accept, add `--accept-unreadable-texts`. The bundle is accepted only if you see
`Status: accepted`; the exit status is then 0.

The command first checks that the bundle's manifest can be read and is of this
instance, and that the running PostgreSQL container is the one the installation's
record describes. It asks that again before each step on that server. It shows the
bundle's realms, the sizes and the free space, and refuses with `insufficient_space`
unless PostgreSQL has free:

- three times the larger of two sizes, today's database and five times the bundle's
  archive: for a second copy of the data and for the log PostgreSQL writes while it loads
  it. The archive is compressed, and the bundle does not say how large its database was,
  so five times the archive is an estimate. A bundle from a much larger store than
  today's can still need more: then see to ample space yourself;
- twice the archive, for the copy that restore checks and loads;
- 1 GiB for the new image, about 500 MB, and what its build adds to Docker's cache.

For a database of 250 MiB and an archive of 500 MiB, the larger size is 2,500 MiB, and
the sum is 3 × 2,500 + 2 × 500 + 1,024 = 9,524 MiB.

It asks for the sum because Docker's storage, the installation's directory and
PostgreSQL's data may share one filesystem, which the command cannot tell, and a full
disk would stop the old installation too. Twice the archive must also be free where
the installation's directory is. After the build it checks again, without the 1 GiB: in
the example, for 8,500 MiB.

The restore's container gets a memory limit: what the host has available, less 512 MiB
for PostgreSQL and the rest. If that leaves less than 1 GiB, the command refuses with
`insufficient_memory`. If the restore needs more than its limit, it is ended rather than
the installation, and the bundle was not judged. The command then answers
`out_of_memory`, or, if Docker no longer has the event that shows it, `rehearsal_failed`
with memory as the likely cause. On a host where Docker cannot limit memory, there is no
such protection: the command says so before the build and goes on. Then rehearse only
with ample memory free.

It also compares the archive with the size and digest in the manifest: before the build,
after it, and once more at the very end, when all is removed. If somebody has replaced
the bundle by then, it answers `bundle_changed`, because its verdict, for or against, is
about the bundle as it was. The answer names the bundle by the SHA-256 of its manifest;
compare that with `sha256sum manifest.json` before you install from it.

The release that it shows is the one it builds. If the checkout changes while the image
is built, it refuses with `source_changed`. It runs the image by its ID, which the
answer gives beside the name.

The command then builds the new release's image, creates a database `cairn_rehearsal_`
with 16 random hexadecimal digits, restores into it, and removes it again, also after a
refusal or an interrupt. Like `install --restore-from`, it gives the restore one hour.
It changes nothing of the installation or its record, so the old checkout still operates
it. In the installation's directory it only adds lines to `commands.log`, and keeps a
directory `rehearsal-` with the same digits until it ends. PostgreSQL gets two minutes
to create the database, and refuses to begin later. If the command is interrupted while
that runs, or gets no answer, it waits until the server has finished with it and that
time is over, about two minutes, before it removes everything. If that is not settled
after five minutes, it gives up with `cleanup_failed`, within seven even if Docker or
the server does not answer. A database that the server confirmed is dropped without that
wait; if the server stops answering there, the command gives up after ten minutes,
eleven at most, also with `cleanup_failed`. This goes by the server's clock: do not set
it back meanwhile. If Docker still makes a container for a command that was cut off,
that is never started, and the next run names it. The command holds the installation's
lock: other `cairn-install` commands for that name, `status` too, are refused until it
ends.
Ignore the refusal's advice in
[When restore refuses](backup-restore.md#when-restore-refuses) to drop nothing: that
is for a database that is to serve. The image stays, for the check below. Remove it
when you no longer need it, with `docker image rm` and the name the command shows.

If the command was killed, or answers `cleanup_failed`, something of the rehearsal can
still be there. The next one then refuses with `rehearsal_leftovers` and names it, a
database with the time it was made. This removes it and starts no new rehearsal:

```sh
./cairn-install rehearse-restore --name notes --remove-leftovers
```

It removes the directories `rehearsal-` of killed runs, and a database or container only
if such a directory records that the command made it: names prove nothing. If you
dropped such a database and made another of the same name, that stays: the command
compares the number the server gave its own. For a run that was cut off before it got
that number, it goes by the time instead, and takes a database made within the two and a
half minutes around that request for its own. One made at another time is not dropped,
and its directory stays: a slow or restarted server can cause that, so nobody can show
whose it is. The command names it with the `DROP DATABASE` for it. If nobody needs it,
drop it as shown below and repeat. A directory is the command's only if it holds its
record, the file `run` with the same digits, and in it the command deletes only its own
files. One that holds others too stays with those, and is named; so is a directory of
such a name without that record, unless it is empty. Move or delete those yourself. A
restore still at work in such a container is ended. While a Docker client of a killed
run is still running, which could yet make a container, the command says so and keeps
the directory: repeat it when that client has ended. After a run that was killed while
it created its database, this too can wait for some minutes. If something cannot be
removed, the command goes on with the rest and then names what is left; repeat it. If
PostgreSQL is stopped, it removes nothing and names what it knows. What it cannot
examine, such as a record it may not read, it never takes for gone: it keeps that
directory, names the database and the container that may belong to it, and answers
`cleanup_failed`. Correct the permissions or the disk and repeat. If a record is
damaged, nothing can correct it: remove the named database and container by hand, if
they are there, and then the directory itself, with the `rm -r` and the path that the
command shows. If somebody deleted such a directory or a record in it while the command
ran, it names both too, with the commands to remove them by hand.

A database `cairn_rehearsal_` or a container `cairn-install-notes-rehearsal-` that no
directory records is named and never removed, but a new rehearsal refuses while it is
there. It can be from a rehearsal by hand, such as one with the commands of the v3.5.0
guide. If it is yours, and nobody still uses it, remove the container with the command
shown, or drop the database, with the name shown in the first line here. The server
refuses while somebody is connected to it:

```bash
spare=cairn_rehearsal_DIGITS
postgres="$(docker ps --quiet \
  --filter label=com.docker.compose.project=cairn-install-notes \
  --filter label=com.docker.compose.service=postgres)"
docker exec "$postgres" sh -c \
  'PGPASSWORD="$(cat /run/secrets/postgres_password)" exec psql -X -U postgres -c "$1"' \
  sh "DROP DATABASE $spare;"
```

**If you do not see `Status: accepted`**, do not blitz. The code in brackets after
`error` says where to look. These are verdicts on the bundle:

- `digest_mismatch`, `archive_invalid`, `manifest_invalid`: the bundle itself is
  damaged or incomplete, and no release restores it. Take a new backup and rehearse
  with that one.
- `bundle_incompatible`: this release does not know the bundle's schema or PostgreSQL
  version, as when the bundle is from a later release. Rehearse with a release that is
  no older than the one that took it.
- `instance_mismatch`, `restore_realm_empty`, `bundle_unsupported`: the bundle is not of
  this instance, holds no realm, or is a SQLite backup. Check that you named the right
  one.
- `stored_text_unreadable`: damaged texts; see step 2.
- `verification_failed`: the store has lost or changed something, and the bundle
  has it too. Go on below. The old release still serves the store. If only rows
  are lost, it can also still restore this bundle.
- `audit_boundary_mismatch`, `catalogue_definition_mismatch`,
  `catalogue_history_mismatch`, `catalogue_identity_mismatch`: the archive does not hold
  what its manifest says, or its tables are not those of its schema version. Take a new
  backup and rehearse with that one. If it is refused too, stay on the old release.

With the codes below there is **no verdict** on the bundle, and nothing is known against
it. Correct the cause and repeat the command with the same bundle:

- `bundle_unreadable`: the manifest or the archive is there but cannot be read. Correct
  its permissions, or the disk or network storage it is on.
- `bundle_changed`: the bundle was replaced or removed meanwhile. Put the one you
  checked back. If the message says that the release accepted it, or refused it and with
  which code, that holds for the bundle that was there at the start, and not for what is
  there now.
- `source_changed`: leave the new release's checkout alone while the command runs.
- `insufficient_space`, `insufficient_memory`, `out_of_memory`: make room on this
  host, or add to it.
- `credentials_unavailable`: a password file in the installation's
  `instance/postgres/secrets` is missing or cannot be read.
- `stage_failed`: the copy of the archive could not be written. Check the free space and
  the permissions of the installation's directory.
- `data_unavailable`, `internal_error`, `load_failed`, `load_outcome_unknown`,
  `post_load_failed`, `tool_failed`, `tool_timeout`: PostgreSQL, or a tool that works
  with it, stopped. Look at PostgreSQL's log, and at the disk and the memory. These
  alone can also come from the bundle, which restore cannot tell: if one comes again and
  all of that is in order, this release may be unable to restore it. Keep the
  installation on the old release, take a new backup and rehearse with that one.
- `postgres_not_running`, `rehearsal_leftovers`, `rehearsal_failed`, `interrupted` and
  other refusals of the installer: do what the message says.
- `cleanup_failed`: the message begins with the verdict, if there was one, and names
  what is left.
- Any other: [When restore refuses](backup-restore.md#when-restore-refuses) lists it.

After `verification_failed`, find the reason. If both releases have the same
[schema version](#schema-versions), the new release's `verify` names it, on the
old installation's own database and with Cairn stopped; it changes nothing there
but Cairn's note of who last held the store. With an older schema it only answers
`catalogue_schema_behind`. Use one Bash shell for this block and the ones after it,
and set the first three lines, with the image the refusal named:

```sh
NAME=notes
state_root="$HOME/.local/state/cairn-install"
image=cairn-rehearsal:FINGERPRINT

INSTANCE="$state_root/$NAME/instance"
installation() {
  docker compose --project-directory "$INSTANCE" \
    --env-file "$INSTANCE/compose.env" -f "$INSTANCE/compose.yaml" \
    -p "cairn-install-$NAME" "$@"
}
# Runs the SQL of standard input in database $1.
admin_psql() {
  same_installation </dev/null && installation exec -T postgres sh -c \
    'PGPASSWORD="$(cat /run/secrets/postgres_password)" exec psql -X -q -v ON_ERROR_STOP=1 -U postgres -d "$1"' \
    sh "$1"
}
# The running project must be the one this directory's record describes.
same_installation() {
  recorded="$(python3 -c 'import json, sys
state = json.load(open(sys.argv[1]))
print(state["instance_id"], state["run_id"])' "$state_root/$NAME/state.json")" &&
    running="$(docker inspect --format \
      '{{index .Config.Labels "io.cairn.install.instance"}} {{index .Config.Labels "io.cairn.install.run"}}' \
      "$(installation ps --quiet postgres)")" &&
    [ "$recorded" = "$running" ] ||
    { echo "Stop: $INSTANCE is not the running installation" >&2; false; }
}
ready=
if grep -qx '  database: cairn' "$INSTANCE/config.yaml" && same_installation; then
  ready=yes; echo "Ready: $NAME"
else
  echo "Stop: correct the name and the path, or start PostgreSQL" >&2; false
fi
```

Only if you see `Ready`:

```sh
[ "${ready:-}" = yes ] && docker image inspect "$image" >/dev/null &&
  same_installation && installation stop cairn && same_installation &&
  docker run --rm --network "cairn-install-${NAME}_default" --user "$(id -u):$(id -g)" \
    --mount "type=bind,source=$INSTANCE/postgres/secrets/ca.crt,target=/var/run/secrets/cairn-store/ca.crt,readonly" \
    --mount "type=bind,source=$INSTANCE/postgres/secrets/cairn_app,target=/var/run/secrets/cairn-store/cairn_app,readonly" \
    --mount "type=bind,source=$INSTANCE/config.yaml,target=/etc/cairn/config.yaml,readonly" \
    "$image" verify --config /etc/cairn/config.yaml
```

`authority_row_missing` means that a principal, credential, grant or revocation
which the audit chain names is gone. **A lost revocation is urgent**: what it
revoked works again, on the old installation too. This lists the audited
revocations that have no record, with any schema version. In a Compose project of
your own, made with the [Compose guide](compose-deployment.md), first set `release=`
in `~/cairn/helpers.sh` back to the release you run, load the file, and choose the
instance that serves with `use_instance NAME`. Then run these lines, which read the
database its configuration names:

```sh
ready=
live_database="$(sed -n 's/^  database: "\{0,1\}\([a-z0-9_]*\)"\{0,1\}$/\1/p' "$instance/config.yaml")"
admin_psql() {
  compose exec -T postgres sh -c \
    'PGPASSWORD="$(cat /run/secrets/postgres_password)" exec psql -X -q -v ON_ERROR_STOP=1 -U postgres -d "$1"' \
    sh "$live_database"
}
if [ -n "$live_database" ]; then
  ready=yes; echo "Ready: $instance, $live_database"
else
  echo "Stop: no plain database line in $instance/config.yaml" >&2; false
fi
```

The query, for both:

```sh
[ "${ready:-}" = yes ] && admin_psql cairn <<'SQL'
SET default_transaction_read_only = on;
WITH events AS (
  SELECT event_id, action_code, chain_identity AS realm, recorded_at AS revoked_at,
         convert_from(canonical_event, 'UTF8')::jsonb AS event
    FROM cairn.audit_events
   WHERE action_code IN ('revoke-credential', 'revoke-grant') AND outcome = 'allow'
), revoked AS (
  SELECT 'credential' AS kind, realm, revoked_at,
         convert_from(result_bytes, 'UTF8')::jsonb #>> '{result,credential_id}' AS id
    FROM events LEFT JOIN cairn.idempotency_records ON original_event_id = event_id
   WHERE action_code = 'revoke-credential' AND event ->> 'replay_of_mutation_id' IS NULL
  UNION ALL
  SELECT 'grant', realm, revoked_at, grant_id
    FROM events, jsonb_array_elements_text(event -> 'affected_grant_ids') AS g(grant_id)
   WHERE action_code = 'revoke-grant' AND event ->> 'replay_of_mutation_id' IS NULL
)
SELECT r.kind, coalesce(r.id, 'not known') AS id, r.realm, p.label, r.revoked_at
  FROM revoked r
  LEFT JOIN cairn.credentials c ON r.kind = 'credential' AND c.credential_id = r.id
  LEFT JOIN cairn.grants g ON r.kind = 'grant' AND g.grant_id = r.id
  LEFT JOIN cairn.principals p ON p.principal_id = coalesce(c.principal_id, g.principal_id)
 WHERE NOT EXISTS (SELECT FROM cairn.credential_revocations v
                    WHERE r.kind = 'credential' AND v.credential_id = r.id)
   AND NOT EXISTS (SELECT FROM cairn.grant_revocations v
                    WHERE r.kind = 'grant' AND v.grant_id = r.id)
 ORDER BY r.revoked_at;
SQL
```

`not known` is a credential whose stored answer, which alone names it, is gone. Its
revocation may be lost or still in force: compare your own notes with
`cairn.credential_revocations`. A revocation whose audit event is gone is not
listed. An error instead of a list means a damaged event, and proves nothing. Then:

1. Prepare a request for everything listed, as
   [Remove Garden only](managed-garden.md#remove-garden-only) shows for a
   credential and a grant, with the realm from the list. In your own Compose
   project, send the same path and data with the helper:
   `call PATH 'DATA' --header "Idempotency-Key: $(cat /proc/sys/kernel/random/uuid)"`.
   Close every outside
   route to Cairn's port and to Garden's, such as a reverse proxy: until step 2 is
   done, what was revoked has access.
2. Stay on the old release. If it is stopped, start it again: with
   `./cairn-install resume --name NAME` from the old checkout, or in your own
   Compose project, with `release=` set back as above, with
   `compose up -d --wait --wait-timeout 300`. The new release would refuse the store.
   Send the requests at once, and only then open the routes.
3. Take a new backup and rehearse again. The new release then accepts the store if
   only the record of a grant's revocation was lost. If a credential's was, or a
   stored answer too, `verify` reports `idempotency_invalid`: what you revoked
   again stays revoked, but stay on the old release, as for every finding you
   cannot explain.

## Semantic search: reaching the provider

Cairn calls a compatible provider (`semantic.base_url`) directly from its own
container and ignores the proxy variables there. There is no proxy setting for
it, so the endpoint must be reachable from the container without one. Only the
pinned OpenAI provider, which is used when `semantic.base_url` is not set, goes
through a proxy: the one that `HTTPS_PROXY` names, or else `ALL_PROXY`.
`NO_PROXY` has no effect.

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
still finish, within 10 seconds at most; a check takes about 80 seconds at
most with its confirmation, and a shutdown waits for the request in flight.
Searches, scoring and projection read the refusal again at their last step before a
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

### In diagnose

From v3.2.0, `diagnose` with `include_embedding_drift` true (REST
`POST /memory/v2/diagnose`, the memory MCP tool, or `cairn-memory --profile PATH
check --embedding-drift`) shows the same state to any authenticated caller, whatever
the scope. An index held for a confirmed drift answers, for example:

```json
{"status": "held", "drift_state": "confirmed", "detected_at": "2030-01-01T09:30:00.000000Z", "similarity": 0.5, "canary": 4}
```

`status` is `held` exactly when `cairn_embedding_drift_held` is 1. The other
fields then hold the values of the drift row, as `embedding_drift_held` logs
them: `detected_at` is when a confirmed drift was confirmed, or when a pending
one was first seen; `similarity` is the lowest cosine; `canary` is that canary's
position, the query side's first, then the document side's. Otherwise they are
null and `status` is:

- `not_held`: the index does not refuse semantic search. A mismatch still
  awaiting its confirmation while serving refuses nothing, so it is not shown.
- `undetermined`: semantic search is refused for another reason, for example
  while a start is retried because the provider or the database did not answer.
  The gauge is 0 then; read the `semantic_index_retrying` or
  `semantic_index_refused` line for the reason.
- `no_check`: no configured compatible provider, so no drift check.

The value comes from what the running index holds in memory: `diagnose` reads no
drift row and asks the provider nothing. `rebuild-index` runs with the server
stopped, so the next start shows the hold lifted.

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

A PostgreSQL database on the v2.0.6 baseline, which is schema version 1, opens
on v3.0.x and v3.1.x in place without a schema migration; from v3.2.0,
start-up refuses it until `cairn store migrate` has run. Before running
`cairn derive-descriptors` on a database with v2.0.6's original grants, run
`cairn store migrate` to apply the descriptor writer's grant.

## Semantic search: question vectors

This section is about the questions a writer gave. The statements derived
from long facts follow the same rules under a setting of their own:
[Statement vectors](#statement-vectors).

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
  stored descriptor that does not parse can leave, are deleted at its next
  projection, with no request. A descriptor that does not parse is damage to
  the store all the same: `cairn verify` and the next start refuse the store
  with `custody_value_invalid`.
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

### Statement vectors

```yaml
semantic:
  enabled: true
  statement_vectors: false      # the default
```

With `statement_vectors: true`, delivery also embeds the statements that
`cairn derive-descriptors --recipe statements/v1` stored for a long fact (at
most 16 of 400 bytes), each as a document on its own, and stores one vector
per statement in the same table, `cairn_index.fact_question`, under the
source `statements/v1`. Recall reads those of the request's best 512 facts by
plain vector grade, shared equally among its partitions (the scopes searched
that hold any), whose grade rises half-way to their best statement's; no other
fact's does
([Graded memory recall](semantic-fact-search.md#graded-memory-recall)). The
setting is independent of `question_vectors`, and everything else above holds
for it, read with statements for questions. In particular:

- Statements are embedded after the body and after any questions, in a
  request of their own. If it fails, the body and question vectors stay and
  the retry embeds the statements alone.
- `cairn derive-descriptors` queues nothing. Statements stored for facts
  already indexed make those facts owed to the index, and the start-up repair
  queues them only within `delivery.repair_cap`. After a run over many facts,
  use `cairn repair-index` with `statement_vectors` on, then start Cairn. The
  whole sequence is in
  [Semantic fact search](semantic-fact-search.md#derived-descriptors-cairn-derive-descriptors).
- Switched off, stored statement vectors stay as they are and are neither
  read, written nor audited: ranking uses the plain vector grade again. `rebuild-index` deletes them, and delivery embeds the
  statements again only while the setting is on.
- A projection that meets a stored statements row that does not parse treats
  it as no statements and still embeds the fact's body. That covers only a
  row damaged while the server runs. Every start verifies the store first,
  and such a row makes it refuse to start with `custody_value_invalid`, as
  `cairn verify` does, whether or not `statement_vectors` is on. The database
  is then damaged: restore a backup from before the damage.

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
