# Backup and restore

This runbook covers Cairn's application-consistent bundle, export to an
operator-selected sink, and replacement restore. `backup` and `restore` are
local CLI operations; there is no REST or MCP route for either.

Cairn v3 backs up and restores PostgreSQL. Runtime restore refuses a legacy
`cairn.backup/v1` manifest with `manifest_invalid` before opening any bundle
data file. Cairn v2.0.x retains the legacy restore procedure.
To restore a v2.0.x PostgreSQL bundle into a new v3 installation, follow the
[upgrade restore route](../install.md#restore-into-a-new-guided-installation).

## PostgreSQL backup and restore

`backup` and `restore` use PostgreSQL's own tools (see
[Cairn on PostgreSQL](postgres-store.md)).

Both commands need PostgreSQL 17's `pg_dump` and `pg_restore` at
`/usr/lib/postgresql/17/bin`, which the Cairn image carries, and a
PostgreSQL 17 server. Another major version is refused, normally as
`postgres_version_unsupported` naming the versions found; restore compares
the bundle's pgvector with the target's first, so a restore target that
also differs there is refused as `bundle_incompatible` instead. Each role's
password file must hold the password on one line (a password with a line
break inside it is refused as `tool_password_invalid`) and must be readable
only by the user Cairn runs as (mode 0600 or 0400), like every other Cairn
credential file.

### In a guided installation

A guided installation is one Compose project, `cairn-install-NAME`, whose
files are under `INSTANCE`, the absolute path of
`~/.local/state/cairn-install/NAME/instance` (under `--state-root` instead
if the installation used one): its own `compose.yaml`, an empty
`compose.env`, and the store's generated secrets in
`INSTANCE/postgres/secrets`, owned by the user who installed it with mode
0600. The `cairn` container sees only the CA certificate and the
application role's password, in its store-secrets volume, readable by UID
65532 alone. So these commands run the one-off container as the installing
user and mount that user's copies of the files the command reads over the
volume's. Run them as that user, with `NAME` and `INSTANCE` set:

```sh
NAME=notes-docker
INSTANCE="$HOME/.local/state/cairn-install/$NAME/instance"
installation() {
  docker compose --project-directory "$INSTANCE" \
    --env-file "$INSTANCE/compose.env" -f "$INSTANCE/compose.yaml" \
    -p "cairn-install-$NAME" "$@"
}
```

**Backup.** It may run while Cairn serves. The output directory must be
the installing user's and writable by it:

```sh
backups="$HOME/cairn-backups/$NAME"
install -d -m 0700 "$backups"
installation run --rm --no-deps --user "$(id -u):$(id -g)" \
  -v "$INSTANCE/postgres/secrets/cairn_backup:/run/cairn-backup-password:ro" \
  -v "$INSTANCE/postgres/secrets/ca.crt:/var/run/secrets/cairn-store/ca.crt:ro" \
  -v "$backups:/backups" \
  cairn backup --config /etc/cairn/config.yaml --output /backups \
  --backup-password-file /run/cairn-backup-password
```

The `bundle` it prints is the container's path, under `/backups`; on the
host it is the directory of the same name under `$backups`. Without the
`ca.crt` mount the command answers `data_unavailable`: the volume's copy is
not readable by the installing user.

**Restore, and its boundary.** To return to service from a bundle, the
installer restores it as a new installation that takes the bundle's
instance ID: `./cairn-install install --name NAME --restore-from BUNDLE
--attest-trusted-source`, described under
[Restore from a backup](guided-installation.md#restore-from-a-backup).
Guided restore recovers catalogue custody and Attic, and requires a
bundle whose schema version the installing release packages (an earlier one is
migrated) and pgvector 0.8.7 in `public`.
The installer recovers its administrator in the bundle's sole realm. For a
bundle with multiple realms, add `--restore-realm NAME` and choose a realm
from the bundle. Guided restore requires at least one realm.
An existing installation keeps the database its `INSTANCE/config.yaml`
names. To recover a damaged installation, replace it
([Replace a damaged installation on the same host](guided-installation.md#replace-a-damaged-installation-on-the-same-host)).
What the commands here add is restoring into a new, empty database on the
installation's own server, for inspection and for checking the bundle,
while the original keeps serving. To try a bundle with a newer release before an
upgrade, use
[Rehearse the restore](postgres-store.md#rehearse-the-restore) instead:

1. Create the target as the PostgreSQL superuser, with the SQL under "The
   target: a dedicated empty database" below in the variant for the
   bundle's `pgvector_schema` (`public` for a guided installation), saved
   as `target.sql` and naming the database `cairn_restored`:

   ```sh
   installation exec -T postgres sh -c \
     'PGPASSWORD="$(cat /run/secrets/postgres_password)" exec psql -X -q -U postgres -d postgres' \
     < target.sql
   ```

2. Write a configuration for it, the installation's own with only the
   database changed, readable by UID 65532 and the installing user:

   ```sh
   sed 's/^  database: cairn$/  database: cairn_restored/' \
     "$INSTANCE/config.yaml" > "$HOME/cairn-restored.yaml"
   chmod 0644 "$HOME/cairn-restored.yaml"
   ```

3. Restore the bundle into it. Restore also checks the result as the
   application role, so it reads that role's password too:

   ```sh
   bundle="$backups/cairn-backup-..."   # the directory the backup printed
   installation run --rm --no-deps --user "$(id -u):$(id -g)" \
     -v "$HOME/cairn-restored.yaml:/etc/cairn/config.yaml:ro" \
     -v "$INSTANCE/postgres/secrets/cairn_owner:/run/cairn-owner-password:ro" \
     -v "$INSTANCE/postgres/secrets/ca.crt:/var/run/secrets/cairn-store/ca.crt:ro" \
     -v "$INSTANCE/postgres/secrets/cairn_app:/var/run/secrets/cairn-store/cairn_app:ro" \
     -v "$bundle:/backup/bundle:ro" \
     cairn restore --config /etc/cairn/config.yaml --bundle /backup/bundle \
     --owner-password-file /run/cairn-owner-password --attest-trusted-source
   ```

   Without the `cairn_app` mount it answers `credentials_unavailable`.

4. Check it offline with `verify`, the same `run` with the configuration,
   `ca.crt` and `cairn_app` mounts and
   `cairn verify --config /etc/cairn/config.yaml` as the command. Its
   `attic_search` reports `search_drift` with `missing` rows: a restore
   carries no Attic search rows, and only a server's delivery loop fills
   them ([Cairn on PostgreSQL](postgres-store.md)). It is not a finding.

An installation cannot be switched to serve this database; to serve the
bundle's data, restore it as a new installation as above. Drop the target
when it is no longer needed:
`DROP DATABASE cairn_restored` in the same `psql` form as step 1.

### In the reference Compose project

This is the project of `deploy/compose`, with its own secrets directory and
instance env file, not a guided installation (above). An instance made with
[Set up your own Compose deployment](compose-deployment.md) has shorter
commands of its own there, for backup and for restore. The commands here run in a
one-off Cairn container, as UID 65532, with the project's `compose.yaml` and
`compose.postgres.yaml`. That container's root
file system is read-only. The configuration comes from the project's own
instance configuration bind (`/etc/cairn/config.yaml`), and the CA
certificate and the application role's password from its store-secrets
volume, which restore reads as UID 65532. Everything else is mounted for
the one command. Every command uses the prefix from the header of
`deploy/compose/compose.postgres.yaml`, run from `deploy/compose`: an
environment of `PATH` and `HOME` alone, the local Docker socket named
explicitly, `--env-file` for `deploy/images.lock` (which supplies
`CAIRN_IMAGE` and `POSTGRES_IMAGE`) and for the instance's env file, `-p`
for the intended project, and both `-f` files:

```sh
images_lock=/srv/cairn/checkout/deploy/images.lock
instance_env=/srv/cairn/instance.env
project=cairn
backup_password=/srv/cairn/secrets/cairn-backup-password
backups=/srv/cairn/backups
env -i PATH="$PATH" HOME="$HOME" \
  docker --host unix:///var/run/docker.sock compose \
  --env-file "$images_lock" --env-file "$instance_env" -p "$project" \
  -f compose.yaml -f compose.postgres.yaml \
  run --rm --no-deps -T \
  -v "$backup_password":/run/cairn-backup-password:ro \
  -v "$backups":/backups \
  cairn backup --config /etc/cairn/config.yaml --output /backups \
  --backup-password-file /run/cairn-backup-password
```

The `bundle` the backup prints is the container's path, under `/backups`;
on the host it is the directory of the same name under `$backups`.

For a restore, the target project is already created, its `postgres`
service is up and provisioned empty (below), its store-secrets volume is
filled, and Cairn is not started in it. Run, with the target project's
env file and project name:

```sh
images_lock=/srv/cairn/checkout/deploy/images.lock
instance_env=/srv/cairn/restored.env
project=cairn-restored
owner_password=/srv/cairn/secrets/cairn-owner-password
# The host directory of the bundle printed as /backups/cairn-backup-...:
bundle=/srv/cairn/backups/cairn-backup-11111111-1111-4111-8111-111111111111-20261210T120000Z
env -i PATH="$PATH" HOME="$HOME" \
  docker --host unix:///var/run/docker.sock compose \
  --env-file "$images_lock" --env-file "$instance_env" -p "$project" \
  -f compose.yaml -f compose.postgres.yaml \
  run --rm --no-deps -T \
  -v "$owner_password":/run/cairn-owner-password:ro \
  -v "$bundle":/backup/bundle:ro \
  cairn restore --config /etc/cairn/config.yaml --bundle /backup/bundle \
  --owner-password-file /run/cairn-owner-password --attest-trusted-source
```

The requirements, as facts:

- the output directory must be writable by UID 65532, and a bundle
  directory and its two files readable by it;
- the two password files must be readable by UID 65532 inside the
  container and by nobody else on the host. Give the owner password copy
  mode 0400 and ownership by UID 65532 as seen by the one-off container;
- restore stages the archive in a private directory under `TMPDIR`, and
  without `TMPDIR` under `/tmp`, which in this container is a 256 MiB
  tmpfs (`compose.yaml`). For an archive larger than that, mount a
  directory writable by UID 65532 with room for the archive and set
  `TMPDIR` to it (`-v <dir>:/stage -e TMPDIR=/stage`). For scale, a store
  of 3,469 facts and 50,840 audit events gave a 17 MB archive.

### Command-line and configuration refusals

Before any engine runs, both commands can refuse in three steps, each
exit 2, each with nothing read or created beyond the configuration file:

1. the command line itself: a missing required option (`--output`,
   `--bundle`) or an unknown one is
   `{"code": "invalid_arguments", "status": "error"}`, before the
   configuration is read;
2. the configuration, read next: a refusal carries the configuration's own
   code, with `field` or `variable` where it has one, for example
   `{"code": "store_value_invalid", "field": "store.user", "status": "error"}`;
   a configuration without `store:` is refused as `store_required`, with
   its hint, as by every other command;
3. the role's password file: a missing `--backup-password-file` or
   `--owner-password-file` is
   `{"code": "invalid_arguments", "status": "error"}`.

None of these carries `recovery`: restore has not started, and the target
is untouched. Every later line comes from the engine's refusals or from the
command's own codes: `internal_error` (the engine could not be loaded, or
failed without a code of its own), `backup_interrupted` and
`restore_interrupted` (Ctrl-C while the engine ran), and
`backup_report_failed` and `restore_report_failed` (the operation succeeded
but standard output was closed or broken, so its result line could not be
written).

Each command writes exactly one result line. Once the engine has finished,
Ctrl-C is ignored until that line is written. If whatever reads the
command's output has stopped reading, the write waits; end the command
with `SIGTERM` (as `docker stop` and `systemctl stop` send), which leaves no
line. A Ctrl-C that lands in the instant between the engine's return and
the command starting to ignore it is reported as `backup_interrupted` or
`restore_interrupted`. When a command ends with one of those codes or with
no line at all, inspect before acting: the output directory for a backup,
the owner checks for a restore.

### Taking a backup while serving

```sh
cairn backup --config /etc/cairn/config.yaml \
  --output /var/backups/cairn \
  --backup-password-file /run/secrets/cairn-backup-password
```

The password file is the `cairn_backup` role's. The backup takes no lease
and no barrier, so it runs beside a serving instance and holds back no
write. It opens one read-only `REPEATABLE READ` transaction as
`cairn_backup`, exports its snapshot, and reads the audit boundary, the
instance identity, the catalogue definition and the migration history in
that snapshot; `pg_dump` then dumps the same snapshot. Writes that commit
meanwhile are not in the bundle, and the bundle's audit boundary is the
snapshot's. The backup is refused before anything is written if the
configured `instance_id` is not the database's (`instance_mismatch`), if
the database is at an earlier schema version of this release
(`catalogue_schema_behind`: back it up with the release that serves it,
before `cairn store migrate`), or if its definition or migration history is
otherwise not the one this release ships (`catalogue_definition_mismatch`,
`catalogue_history_mismatch`), so take backups with the release that serves
the database.

On success it prints one JSON line on standard output, for example:

```json
{"audit_boundary": [{"chain_identity": "acme", "chain_kind": "realm", "head_digest": "…", "sequence": 41}], "bundle": "/var/backups/cairn/cairn-backup-<instance_id>-<UTC-timestamp>", "instance_id": "<instance_id>", "members": [{"bytes": 1048576, "name": "catalogue.pgdump", "sha256": "…"}], "operation": "backup", "status": "ok", "store": "postgres"}
```

Capture it, and use its `bundle`; do not reconstruct the directory name.
There is no `barrier_ms`.

`backup_report_failed` is not a failed backup. It means the bundle was
published and only this line could not be written; the command prints
`{"bundle": "<path>", "code": "backup_report_failed", "status": "error"}`
on standard error and exits 3. Keep that bundle: check its archive against
its `manifest.json` and use it:

```sh
# The "bundle" value from the backup_report_failed line:
bundle=/var/backups/cairn/cairn-backup-11111111-1111-4111-8111-111111111111-20261210T120000Z
(cd "$bundle" && jq -r '.members[] | "\(.sha256)  \(.name)"' manifest.json \
  | sha256sum --check)
```

Every other failure prints one line on standard error,
`{"code": "<code>", "status": "error"}`, with `detail` only for
`postgres_version_unsupported`. The line names no directory, so give each
manual run its own fresh, empty output directory: a failed run's directory
is then the only one in it. Never delete a directory that holds a
`manifest.json` whose member checksum verifies (the `sha256sum --check`
above): it is a good bundle.

- `backup_interrupted` means the publication is uncertain: the interrupt
  may have come before or after `manifest.json` was renamed into place, or
  just after the engine returned. Inspect before deleting, as above.
- `bundle_exists` means a directory of that name was already there, for
  example from another backup in the same second. The backup created
  nothing, and that earlier directory is left as it was.
- A refusal before the bundle directory is reserved (the server, the
  snapshot checks, the output path) creates no bundle directory.
- A failure after the bundle directory was created leaves that directory,
  and the backup removes the files it created in it. What it cannot
  promise is that the removal succeeds: the directory can be empty, can
  hold one file and no `manifest.json` (an interrupt at one exact moment),
  or, when the failure came after `manifest.json` was renamed into place
  and could not be withdrawn, can still hold `manifest.json` with its
  archive. Delete only the directory this failed run created in its own
  fresh output directory, unless its `manifest.json` verifies, and take
  another backup.

| Exit | Codes |
|---|---|
| 0 | success |
| 2 | `invalid_arguments` and configuration refusals (above) |
| 3 | `data_unavailable` (the server cannot be reached, or a failure without its own code), `tool_failed` (`pg_dump` or `pg_restore` exited non-zero), `tool_timeout`, `backup_interrupted`, `backup_report_failed`, `internal_error` |
| 4 | every other code: a refusal of the database, the output or the environment, such as `instance_mismatch`, `bundle_exists`, `output_unavailable`, `member_copy_failed`, `manifest_write_failed`, `tool_unavailable` |

### What the bundle holds and excludes

```text
cairn-backup-<instance_id>-<UTC-timestamp>/
├── catalogue.pgdump    # pg_dump custom format, schemas cairn and cairn_index
└── manifest.json       # cairn.backup/v2, written last
```

The manifest records the instance identity, the creation time, the server
version, pgvector's version and schema, the catalogue definition digest,
the migration history, the audit boundary, and the archive's byte count and
SHA-256. The migration history and the definition digest identify the
bundle's schema version (see "Bundles from an earlier schema version"
below). The archive holds every table definition of both schemas and the
data of every `cairn` table, the Attic's payloads (`cairn.attic_payloads`)
included.

It excludes:

- all `cairn_index` data: the semantic index's vectors, its embedding
  references and drift rows, and the Attic's search rows. A restored store
  re-embeds (see "Spend after a restore" below);
- the instance gate and the activation receipt, which belong to the target
  database;
- roles, passwords, database privileges and the `vector` extension, which
  the target's administrator provides;
- the Cairn configuration and credentials. Back them up separately.

Copy the whole bundle directory to the backup sink.

### Never restore a bundle from an unknown source

`pg_restore` runs the archive's SQL as `cairn_owner` in the target
database. Restore checks the manifest, the archive's digest and its table
of contents, but it cannot prove that an archive's SQL is harmless. Give
`--attest-trusted-source` only for a bundle that came from this instance's
own backups and stayed in your custody throughout. Without the flag,
restore refuses with `provenance_unattested` after the identity check and
before it reads anything but the manifest.

### The target: a dedicated empty database

Restore loads only into a database that holds no Cairn schema and no event
trigger, never into the database that is serving. An event trigger can run
code inside the load, as `cairn_owner` or, for a `SECURITY DEFINER` function,
as that function's owner. Restore therefore refuses any event trigger,
disabled ones included, with `target_not_empty` and names each in `detail`;
drop them, or use another database, and run restore again. Restore checks only that the
`cairn` and `cairn_index` schemas and every event trigger are absent, not
that the database holds nothing else, so create a new database for every
restore and use it for nothing else.

The database administrator prepares it as for a new installation
([Provision a team PostgreSQL database for Cairn](postgres-dba.md)), with
two differences: nobody runs `cairn store migrate` on it, and pgvector goes
into the schema the bundle records (`pgvector_schema` in `manifest.json`;
`cairn_vector` for a source provisioned with that script, `public` for one
made by the test rig's provisioner).

- **On a new cluster**, run the provisioning script; it creates the three
  roles, the database, the extension and the database privileges. For a
  bundle whose `pgvector_schema` is `cairn_vector`, run it as it stands.
  For one whose `pgvector_schema` is `public`, first delete the script's
  `CREATE SCHEMA cairn_vector;` line and write `public` for `cairn_vector`
  in its `CREATE EXTENSION` and `GRANT USAGE` lines. For any other schema
  name, write that name for `cairn_vector` in all three lines.
- **On an instance's own PostgreSQL that `cairn store bootstrap` provisions**,
  use neither script: give that command the bundle's `pgvector_schema` as
  `--vector-schema`. It cannot move pgvector later: on a database that already
  has it in another schema, the command refuses with `extension_invalid`.
- **On a cluster that already has the three roles** (the script refuses
  existing roles), run the rest of it as a superuser, from the maintenance
  database, with the new database's name and, here, a bundle whose
  `pgvector_schema` is `cairn_vector`:

  ```sql
  \set ON_ERROR_STOP on
  CREATE DATABASE cairn_restored TEMPLATE template0 ENCODING 'UTF8'
      LOCALE_PROVIDER libc LC_COLLATE 'C' LC_CTYPE 'C';
  \connect cairn_restored
  BEGIN;
  REVOKE CREATE ON SCHEMA public FROM PUBLIC;
  CREATE SCHEMA cairn_vector;
  CREATE EXTENSION vector WITH SCHEMA cairn_vector VERSION '0.8.7';
  GRANT USAGE ON SCHEMA cairn_vector TO "cairn_owner", "cairn_app", "cairn_backup";
  REVOKE ALL ON DATABASE cairn_restored FROM PUBLIC;
  GRANT CONNECT, CREATE ON DATABASE cairn_restored TO "cairn_owner";
  GRANT CONNECT ON DATABASE cairn_restored TO "cairn_app";
  GRANT CONNECT ON DATABASE cairn_restored TO "cairn_backup";
  COMMIT;
  ```

  The schema lines change exactly as for a new cluster: for `public`,
  leave out `CREATE SCHEMA` and use `WITH SCHEMA public` and
  `ON SCHEMA public`.

Either way the database must meet every rule under "The database" in
[Cairn on PostgreSQL](postgres-store.md): role attributes and memberships,
no default privileges, no stored role or database settings of the pinned
parameters, durability settings on. Restore checks the roles, the database
privileges, the encoding and pgvector before it loads, and the remaining
serving conditions before it activates; a database that fails one after the
load is left loaded and unusable (`restore_target_dirty` below). A target
whose server is not version 17 and whose pgvector also differs from the
bundle's is refused as `bundle_incompatible`, before the version check.

Write a Cairn configuration for the target: the same `instance_id`, and a
`store:` block naming the new database with the `cairn_app` login.

### Restoring

```sh
bundle=/var/backups/cairn/cairn-backup-11111111-1111-4111-8111-111111111111-20261210T120000Z
cairn restore --config /etc/cairn/config-restored.yaml \
  --bundle "$bundle" \
  --owner-password-file /run/secrets/cairn-owner-password \
  --attest-trusted-source
```

Set `bundle` to the `bundle` value the backup printed. The password file is
the target's `cairn_owner` role's; the configuration's `password_file` is
its `cairn_app` role's. Restore copies the archive once into a private
temporary directory (under `TMPDIR`, which needs room for it), checks it,
loads it in one transaction as `cairn_owner`, checks the loaded definition,
history, identity and empty local tables, applies any pending migration
steps (below), applies the grants, verifies
custody as `cairn_app` (every Attic payload's digest and length included,
and the audit heads against the manifest), and then writes the activation
receipt. Restore itself makes no embedding call. The load may take ten
minutes plus one second for every 256 KiB of archive; past that, restore
stops `pg_restore` and reports `load_failed` or `load_outcome_unknown`, as
for any failed load. Until the receipt is
written, an otherwise sound target is refused at start: `serve` prints
`{"code": "data_unavailable", "detail": "store_not_activated", "status": "error"}`
and `verify` prints
`{"code": "catalogue_unavailable", "detail": "store_not_activated", "status": "error"}`;
an earlier start-up check that fails is reported first.

On success it prints one JSON line on standard output:

```json
{"bundle": "/var/backups/cairn/cairn-backup-<instance_id>-<UTC-timestamp>", "instance_id": "<instance_id>", "operation": "restore", "pending_projection": 3, "run_id": "<run_id>", "status": "ok", "store": "postgres"}
```

`run_id` is the activation receipt's.

A bundle whose catalogue v3.3.0 or later has not yet served, one of an earlier
release included, holds writes that no custody digest covers. Restore accepts
it. `cairn verify` then counts them in `unbound_write_count`, and the first
start [writes their checkpoint](postgres-store.md#the-first-start-after-the-upgrade).

### Bundles from an earlier schema version

A bundle records the schema version it was taken at as its migration
history and definition digest; the format stays `cairn.backup/v2`. Restore
accepts a bundle whose history is exactly this release's packaged history
up to some version and whose definition digest is that version's pin. It
checks the archive's tables against that version's table set, loads the
archive at that version, and then, in the same owner transaction that
checks the loaded state, seeds the gate and applies the grants, applies
every pending step as `cairn store migrate` would, under the lease restore
already holds. The steps' history rows carry the restore's time. The
grants, verification and activation then see the head, as for a bundle at
the head. A bundle at the head applies no step.

Restore refuses, as `bundle_incompatible` and before it stages the archive,
a bundle from a later release (a history past this release's head), a
history that is not this release's packaged prefix, and a definition digest
that is not its version's pin. An archive whose tables are not its
version's set is `archive_invalid`, before the lease. Neither changes the
target (`fix_and_retry`). To restore a later release's bundle, use that
release.

The load and the steps are two transactions. A step that fails, or whose
result differs from its pin, rolls back the whole post-load transaction:
restore reports `post_load_failed` (`restore_target_dirty`), and the target
holds the loaded bundle at its own version, with no gate row, no grants and
no activation receipt; start-up refuses it (`catalogue_schema_behind`).
Do not run `cairn store migrate` on it: drop it, create it again empty,
and restore again, with this release once the cause is fixed or with the
release that took the bundle. A lost reply to that transaction's commit is
settled as for any post-load commit (`post_load_outcome_unknown` or, once
known committed, restore continues), and an interrupt is held for the
settlement as described above; the steps commit with the grants and the
gate or not at all. `pending_projection` is the number of
projection rows the source still had queued when the backup was taken. If
the target was activated but this line could not be written, the command
prints
`{"code": "restore_report_failed", "recovery": "preserve_target", "run_id": "<run_id>", "status": "error"}`
on standard error and exits 3: the restore is complete.

### Freeze the target from the load until activation

Restore detects what it can see: user sessions in the target database (a
session with no user identity, such as an autovacuum worker, does not
count), and any change to the pending projection count or the audit heads
between verification and the receipt. The operator's freeze of the target,
from the load until activation commits, covers everything else, and
explicitly includes role membership and privilege changes issued from any
database in the cluster and Cairn's own `cairn store bootstrap`, whose
maintenance-database phase runs outside the lease. Keep every client,
`psql` included, out of the target database while `cairn restore` runs, and
do not start Cairn on it until the command has exited.

Ctrl-C is held while restore settles a commit, about 40 seconds at most,
and then ends restore with the commit's true outcome in its output. Once
restore has finished, Ctrl-C is ignored until its result line is written
(see "Command-line and configuration refusals" above). A `SIGTERM` (as
`docker stop` and `systemctl stop` send), a `SIGKILL` or a lost host ends
restore at once, with no line. If the command printed no line, the target
is in an unknown state, and the owner checks below decide it.

### When restore refuses

An engine refusal prints one line on standard error, with sorted keys:
`{"code": "<code>", "recovery": "<recovery>", "status": "error"}`, and
`detail` for `postgres_version_unsupported` (the versions found), for
`target_not_empty` caused by event triggers (`event_triggers=` and their
names, quoted as identifiers where needed, separated by `, `) and for an
unknown activation outcome (`run_id=<run_id> archive_sha256=<digest>`).

**The `recovery` the command prints is authoritative.** When restore
recorded the outcome of its last commit, that outcome decides the recovery
for any code, not only for an interrupt: `preserve_target` once the
activation committed, `restore_target_dirty` once the load committed and
activation did not, and `owner_check_required` with the run ID and digest
in `detail` when the activation's outcome is unknown. Without a recorded
outcome the recovery follows the code (table below); restore does not
report which step refused, so a code that can come from before and after
the load carries the weaker guarantee.

The `recovery` values:

- `fix_and_retry`: this run left nothing in the target. Either it refused
  before the load, or (`load_failed`) the load ran and was rolled back and
  restore confirmed that no Cairn schema and no load session remain. Fix
  the cause and run the same command again against the same database.
- `restore_target_dirty`: the load committed and restore stopped before
  activation. The target holds the bundle's data, has no activation
  receipt and is refused at start-up. Restore cannot continue on it. If you
  created this database empty for this restore, drop it, create it again
  empty and restore again.
- `owner_check_required`: restore cannot tell whether the target was
  loaded, or whether its last commit landed. Keep the target out of
  service, drop nothing, and run the owner checks below; they decide what
  to do.
- `preserve_target`: the target carries an activation receipt. If it is
  this run's, the restore is complete; otherwise another run activated it.
  Keep it, and never drop it or restore into it again.

| Code | Exit | Recovery |
|---|---|---|
| `archive_invalid`, `bundle_incompatible`, `bundle_unreadable`, `credentials_unavailable`, `digest_mismatch`, `load_failed`, `manifest_invalid`, `postgres_version_unsupported`, `provenance_unattested`, `restore_called_while_handling_error`, `stage_failed`, and the `tool_` codes except the two below | 4 | `fix_and_retry` |
| `tool_failed`, `tool_timeout` | 3 | `fix_and_retry` |
| `activation_failed`, `audit_boundary_mismatch`, `catalogue_definition_mismatch`, `catalogue_history_mismatch`, `catalogue_identity_mismatch`, `catalogue_not_migrated`, `catalogue_schema_ahead`, `catalogue_schema_behind`, `post_load_failed`, `store_default_privileges`, `store_durability_invalid`, `store_not_activated`, `store_public_create`, `store_role_defaults`, `stored_text_unreadable`, `target_in_use`, `verification_failed`, `verification_superseded` | 4 | `restore_target_dirty` |
| `post_load_outcome_unknown` | 3 | `restore_target_dirty` |
| `activation_receipt_conflict` | 4 | `preserve_target` |
| `restore_report_failed` | 3 | `preserve_target` |
| `catalogue_in_use`, `client_encoding_not_utf8`, `instance_mismatch`, `packaged_migrations_invalid`, `server_encoding_not_utf8`, `store_environment_override`, `store_extension_invalid`, `store_role_invalid`, `store_role_mismatch`, `store_value_invalid`, `target_not_empty`, `target_privileges_invalid` | 4 | `owner_check_required` |
| `data_unavailable`, `load_outcome_unknown`, `activation_outcome_unknown` | 3 | `owner_check_required` |
| `restore_interrupted`, `internal_error` | 3 | `owner_check_required`, or `fix_and_retry` when the interrupt or failure came before restore started |

`bundle_unreadable` means that restore could not open or read the manifest
or the archive: a file is missing, is not a regular file (a symbolic link
counts as one that is not), is not readable by the user that Cairn runs as,
or its storage returned an error. It says nothing against the bundle. Check
those, and run the same command again with the same bundle.
`digest_mismatch` means that the archive was read and does not have the size
or digest in its manifest.

`target_not_empty` usually means the configuration names a database that
already holds a Cairn catalogue. With `detail`, it means the database has
the event triggers named there. Restore never loads into such a database:
it refuses before the load. Whatever any output says, never drop a
database you did not create empty for this restore.

### The two read-only owner checks

Run them only once `cairn restore` has exited, as `cairn_owner` on the
target database, and close the session before running restore again (an
open session makes restore refuse with `target_in_use`). Connect with the
same server, database and TLS settings as the `store:` block, and to the
writable primary, as Cairn does (`target_session_attrs=primary`): a
readable standby can lag and miss a receipt the primary has committed.
Interpret an absent receipt only from a read on that same primary. For
example:

```sh
psql --no-psqlrc \
  "host=db.example.org port=5432 dbname=cairn_restored user=cairn_owner sslmode=verify-full sslrootcert=/etc/cairn/root.crt target_session_attrs=primary"
```

Give the password at the prompt, or in a file named by `PGPASSFILE` that
only you can read (mode 0600); never on the command line or in
`PGPASSWORD`.

**First, wait for every restore session to end.** Run this on its own,
outside any transaction, and repeat it until it returns 0:

```sql
SELECT count(*) FROM pg_catalog.pg_stat_activity
WHERE datname = pg_catalog.current_database()
  AND usename = current_user
  AND application_name LIKE 'cairn-restore-%'
  AND pid <> pg_catalog.pg_backend_pid();
```

While it is above 0, a transaction of the original restore (its load, its
grants or its activation) has not settled, and a read cannot yet establish
its result: it can still commit. Wait; do not drop anything.

**Then read the state in a fresh transaction**, explicitly `READ COMMITTED`
so that a session default of `REPEATABLE READ` cannot give an older
snapshot:

```sql
BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;
SELECT nspname FROM pg_catalog.pg_namespace
WHERE nspname IN ('cairn', 'cairn_index');
-- Only when the cairn schema is listed:
SELECT run_id, pg_catalog.encode(archive_sha256, 'hex') AS archive_sha256
FROM cairn.store_activation;
COMMIT;
```

If a restore session appeared again meanwhile, start over from the wait.
Then:

1. **Neither schema is present:** nothing is loaded. Use the database for
   the same command again.
2. **A receipt is present:** the database is activated. Keep it. If the
   receipt equals the `run_id` and `archive_sha256` restore printed in
   `detail`, this run activated it and the restore is complete. If the
   command died before printing a run ID (a `SIGTERM`, a `SIGKILL`, a lost
   host), a receipt present still means keep the database: it is activated,
   and only its run ID says by which run. A receipt different from the one
   restore printed means another run activated it.
3. **A Cairn schema is present and no receipt:** the database is loaded and
   not activated, and start-up refuses it. If you created this database
   empty for this restore and no other restore or person has used it, drop
   it, create it again empty and restore again. A Cairn schema being
   present does not by itself prove that this run loaded it: another run,
   or a mistaken configuration naming another database, can be the cause.
   When in doubt, keep the database and investigate.

`cairn verify` cannot answer either question: it refuses a database without
a receipt and reports custody, not the receipt.

### Cutover and rollback

The restored database and the original carry the same `instance_id`, and
each database has its own ownership lease: nothing in Cairn stops both from
serving at once, presenting one identity twice. Stop the original serving
instance before Cairn starts on the restored database. Keep it fenced across
host and daemon restarts by disabling its automatic restarts and any
automation that could recreate it. A backup taken while serving does not
hold the writes made after its snapshot, so for a planned move stop the
original first and then take the backup that you restore.

Keep the original database, untouched, until the replacement has passed
`cairn verify`, started, and served authenticated scoped reads; it is the
rollback point. To roll back, stop and fence Cairn on the restored database
before starting the original again.

### A bundle with texts that cannot be read

From v3.2.0, restore refuses a bundle in which a fact body or an
invalidation reason, or from v3.5.0 any other stored reason, is not valid
UTF-8, as `stored_text_unreadable`:

```json
{"code": "stored_text_unreadable", "recovery": "restore_target_dirty", "status": "error", "unreadable_texts": {"bodies": 1, "fact_ids": ["<fact_id>"], "facts": 1, "reasons": 0}}
```

`bodies` and `reasons` count the texts, `facts` the facts they belong to,
and `fact_ids` names the first 100 of those. The other reasons are those of
proposals, rejections, disagreements, resolutions and abandoned turns:
`other_reasons` counts them and `others` names the first 100. Before v3.5.0, one
of them was `verification_failed`. The texts themselves are never
shown. PostgreSQL can only judge them once the bundle is loaded, so the
target then holds the data without an activation receipt and restore cannot
continue on it: drop the database you created empty for this restore and
create it again empty.

If you have a bundle from before the damage, prefer it. Otherwise run the
same command again on the new empty database with
`--accept-unreadable-texts`. Restore then loads everything, the damaged
texts as they are, activates the target, and reports how many cannot be read
under `unreadable_texts` in its success line; keep that line, because the
activation receipt has no room for it. The option accepts this finding
and no other: a further change to what the same custody digest covers, or a
fault in the kept text hashes, is `verification_failed`. If the bundle is from
before the first start of v3.3.0 or later on its catalogue, repair what you can
before you start Cairn on the restored one: that
[start](postgres-store.md#the-first-start-after-the-upgrade) fixes the texts as
they are. Afterwards Cairn starts, and `cairn verify` keeps refusing the
catalogue unless it is given the same option. A bundle taken from the
restored catalogue needs the option again.

While a fact body cannot be read, `recall` leaves the fact out and counts it in
`omitted.unreadable`, projection delivery passes its queued entry, and a
`history` of the fact fails: see
[Refusals as the operator sees them](postgres-store.md#refusals-as-the-operator-sees-them).
In v3.2.0 and before, one such body fails every `recall` whose scope covers it.
An invalidation reason that cannot be read fails a `history` that includes its
fact. No other damaged reason stops the server or fails a read of anything else.

An earlier release is not a way round the refusal: a release that does not
package the bundle's schema version refuses it as `bundle_incompatible`.

[Refusals as the operator sees them](postgres-store.md#refusals-as-the-operator-sees-them)
describes the check and lists every affected fact when there are more than
100. For a guided installation see
[When restore stops](guided-installation.md#when-restore-stops).

### Spend after a restore

Restore makes no embedding call and queues no embedding work. With
`semantic:`, the served instance's first start delivers the projection rows
the source still had pending (`pending_projection` in restore's output),
whatever `delivery.repair_cap` says, so those can make paid provider calls.
Every other fact in the bundle has no vector and no row. Start-up repair
queues them only if their number is at most `delivery.repair_cap`;
otherwise it queues none and logs `projection_repair_over_cap` with the
count (`remaining`). With `repair_cap: 0` the start-up audit does not run at
all and nothing is logged. Either way they wait until the cap is raised or
`cairn repair-index` is run with Cairn stopped (`--dry-run` first to see
the count). The first start also takes the embedding references from the
provider as it is then, as for a new store. With `attic.enabled`, the
Attic's search rows are rebuilt by the delivery loop's missing-row repair,
which resumes where it stopped after a restart.

Before admitting traffic, run `cairn verify` with Cairn stopped. Once the
index has caught up, its `semantic_index` reports `index_consistent` with
no `missing` and no `defective`, its `attic_search` reports
`search_consistent`, and `cairn repair-index --dry-run` reports nothing
`affected` and nothing `unrepairable`.
