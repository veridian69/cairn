# The Compose project

Cairn v3 runs one way: Docker Compose with its catalogue in PostgreSQL. There
are two routes to it. To operate these files yourself, with semantic search if
you want it, follow
[Set up your own Compose deployment](../../docs/operations/compose-deployment.md).
Otherwise use the guided installer. From the checkout root, one command builds
the image, materialises a private Compose project, bootstraps, verifies and
leaves the instance running:

```sh
./cairn-install --non-interactive --mode docker --name notes-docker --port 8124
```

See the [quick install](../../docs/install.md#quick-install-with-the-guided-installer)
for prerequisites and the expected result, and the
[installer reference](../../docs/operations/guided-installation.md) for every
flag, rollback and removal; the installer does not upgrade an existing
installation. Backup and restore are in the
[backup and restore runbook](../../docs/operations/backup-restore.md). Cairn
v3.0.0 removed the manual Compose procedure, which ran on SQLite; an instance
still on SQLite moves to PostgreSQL with `cairn store-move` while on v2.0.x
([Cairn on PostgreSQL](../../docs/operations/postgres-store.md)).

## The files

Your own deployment runs these files as they are. The installer renders its own
project in the same shape and is tested against them.

- `compose.yaml`: the `cairn` service, published on 127.0.0.1 only, with a
  read-only root, no capabilities, its configuration and adapter credentials
  as read-only binds and its data in a project-prefixed named volume.
- `compose.postgres.yaml`: an overlay of `compose.yaml` that adds the
  `postgres` service, reached as `postgres:5432` over TLS with `verify-full`,
  and the volume that carries Cairn's store password and CA certificate, with
  the one-off service `store-secret-init` that fills it. The two files are
  always used together; its header gives the full invocation.
- `postgres/pg_hba.conf`: the database's client authentication, TLS and
  SCRAM only.
- `compose.edge.yaml`: the optional
  [edge mapper for browser connectors](../../docs/operations/cairn-edge.md).
- `config.example.yaml`: the instance's `cairn.config/v1` document, its
  `store:` block naming the `postgres` service. Cairn v3 refuses a
  configuration without `store:`.
- `.env.example`: one instance's parameters. The image pins live in
  `../images.lock` alone, passed as the first `--env-file`. The Cairn and edge
  tags name local builds of the [v3.3.0 source release](../../docs/releases/v3.3.0.md).

`tests/deploy/test_compose_project.py` and
`tests/deploy/test_compose_postgres.py` hold the files' posture.

## Recover a lost administrator token

A transport interruption can occur after the catalogue commits a bootstrap but
before the local capture completes. Keep the retained result and do not
blindly rerun bootstrap: a later `realm_exists` proves that the realm exists
and does not recover the token. Use a retained credential if one exists.

If access is genuinely lost, `cairn recover --label` adds a new human principal
with that label, one credential for it and one realm-root `grant-manage` grant.
A label that a principal in any realm already has is refused with `label_exists`
and nothing is written: choose another.
It restores nothing of the lost credential and revokes nothing. It takes the
same catalogue lease as bootstrap, so the `cairn` service must be stopped while
it runs. [`scripts/recover-admin-token`](../../scripts/recover-admin-token)
does this: it stops only `cairn`, runs `recover`, saves the new token to an
owner-only file and starts the project again. It does not stop other
services, such as `postgres`; Compose starts them first for the one-off if
they are not running. Its `--help` lists every option and exit status.

`recover` prints the token on its standard output, so the script runs that
one-off without Docker logging: a logging driver would keep a copy of the
token. It adds a private Compose override, setting the `cairn` service's
logging driver to `none`, to the `run` call alone, and refuses before the
stop unless the project with that override is otherwise unchanged. Compose
reads only the named files once one `-f` is given, so an invocation passed
after `--` must name the project's files with `-f`.

The script does not handle a Garden-enabled installation. Garden shares the
`cairn` container's network, and a plain stop and start would leave it
detached, so a project with a `garden` service in any profile, or a `garden`
container, is refused before the stop. Recovering a Garden-enabled
installation is not yet supported by a scripted procedure.

The script takes the installation's whole Compose invocation after `--`
and appends each subcommand to it unchanged. For a guided-installer
installation named `NAME`, `INSTANCE` is the absolute path of
`~/.local/state/cairn-install/NAME/instance` (under `--state-root` instead if
the installation used one). Set `REALM` to the recorded recovery realm shown
by `cairn-install status`, or to `local` when it shows no recovery realm.
From the repository root:

```bash
scripts/recover-admin-token --realm REALM --label local-recovery-1 \
  --credential-file "$HOME/.config/cairn/NAME-recovery-1.token" -- \
  docker compose --project-directory INSTANCE \
  --env-file INSTANCE/compose.env -f INSTANCE/compose.yaml \
  -p cairn-install-NAME
```

The script refuses a malformed realm or label, a relative or existing
credential path (a symlink, even to `/dev/null`, counts as existing), an
unsuitable credential directory, a Compose project that `config -q` rejects,
a Garden-enabled project and an invocation it cannot run without Docker
logging. All of these come before Cairn stops, with exit status 3. Refusals
from `recover` itself come after the stop: an unknown realm is
`realm_unknown`, and a label already in use is `internal_error`, because the
catalogue's unique label index rejects the new principal.

As soon as the token is saved, the script prints `principal_id=`,
`credential_id=` and `credential_file=` lines, then starts Cairn and exits 0.
After the stop, any failure or interruption ends with `Start it with:` and the
exact command that starts the project, and removes an unfinished credential
file. The `recover` one-off is named `cairn-recover-` and a random suffix. If
it is cut off, the script removes that container and waits until it is gone
before printing the start command; if it cannot, it names the container and
the `docker rm -f` command to run before starting Cairn. A cut-off `recover`
may already have committed, leaving its label in use without a saved token,
so the next run needs a new label. If only the start fails, the exit status is 5 and the saved credential
is complete and valid. An empty `recover` result is removed. A non-empty result
the script could not accept is kept, owner-only, as `.recover-result.*` in the
credential directory, and the script names it. It may hold a live replacement
token, so do not open, print or copy it. `jq 'del(.token)' FILE` shows it
without the token. If it is a valid result, finish from it with the command
the script prints, of this form, instead of running `recover` again, because
each run mints another principal and credential:

```bash
scripts/recover-admin-token --from-result FILE --realm REALM \
  --credential-file NEW_ABSOLUTE_PATH
```

That installs its token in the new file, prints the identifiers and deletes
`FILE`, without touching Docker.

The recovered credential authenticates: the client guide's
[authenticated instance check](../../docs/clients.md#check-the-instance) works
with `credential_file` set to the new file. It cannot yet read or write
memory. Its one grant is `grant-manage` at the realm root, which may delegate
`retrieve`, `ingest`, `promote`, `invalidate` and `audit-read` but carries none
of them, so memory reads and writes are refused until the recovered
principal holds a grant for them. Create one
with `POST /v1/create-grant`, naming the printed `principal_id`; the client
guide's [REST calls](../../docs/clients.md#rest-calls) lists that route and
`contracts/cairn-openapi-v1.json` defines its body. This guide gives no
runnable procedure for it.

Recovery leaves the lost credential valid. Revoke it with
`POST /v1/revoke-credential`, which needs a realm-root `grant-manage` grant, as
the recovered principal holds, and the lost credential's `credential_id`. That
identifier is the `credential_id` of a retained bootstrap result. An
installer-made installation keeps its result in
`INSTANCE/credentials/bootstrap.json`, unless the installation's `state.json`,
beside `INSTANCE`, records another capture path as `bootstrap_intent`;
`jq -r .bootstrap_intent ~/.local/state/cairn-install/NAME/state.json` prints
that path, or `null`. Read only the identifier, never the whole file:
`jq -r .credential_id FILE`. The identifier is also inside the token itself,
`cairn1.<credential_id>.<secret>`.
