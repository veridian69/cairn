# Guided Cairn installation and recovery

`cairn-install` teaches and runs a new Cairn installation from a trusted source
checkout. It installs Cairn as a Docker Compose project on Linux x86_64; that
is its only mode. Each named installation has durable private state, so an
interrupted run can reconcile what already happened before it continues.

**The installer supports Linux only.** macOS is not supported.

An installation can also manage a shared Garden server. Add
`--garden-config /absolute/path/garden.json` when creating the installation;
the [managed Garden guide](managed-garden.md) covers TLS, participant credentials,
remote adapters and the same preserving recovery/removal lifecycle.

This installer does not upgrade or adopt an existing installation. To move one
to a release with a later catalogue schema, replace it from a backup:
[Upgrading a guided installation](postgres-store.md#a-guided-installation). Its
`disposable` and `native` modes, and with them its macOS support, were removed
in v3.0.0; see
[Disposable and native modes were removed](#disposable-and-native-modes-were-removed).
Its Kubernetes mode was removed in v3.0.0; see
[Kubernetes mode was removed](#kubernetes-mode-was-removed). Its
`garden-server` mode was removed in v3.0.0 too; see
[Garden server mode was removed](#garden-server-mode-was-removed).

## Requirements

Run as the ordinary user who will own the installation, on Linux x86_64. Keep
the checkout and state on a native Linux filesystem rather than a WSL-mounted
path such as `/mnt/c`. The source launcher needs Python 3.12–3.14. Every
installation needs an unused numeric loopback port and access to the locked
dependencies. On any other operating system every operation except `ls` and
`status` is refused with `unsupported_platform` before it touches anything,
and preflight refuses any other architecture.

The tools the installer runs, such as `docker`, inherit your
proxy and package-index configuration, so a proxied or mirrored host works as
it does for you; loopback is always exempt from proxies, and the variables
that would relocate the installer's own runtime (`CAIRN_*`, `COMPOSE_*`,
`UV_PROJECT`, `UV_PROJECT_ENVIRONMENT`, `UV_PYTHON`, `UV_SYSTEM_PYTHON`,
`UV_NO_SYNC`) are not passed on.

The installer requires Docker Engine 25.0 or newer, Compose 2.20.2 or newer
and trusted access to the Docker daemon. The PostgreSQL store, the only one,
also needs rootful Docker without user-namespace remapping and a state root
outside any Git work tree. Attic needs no external key. The installer checks local
prerequisites before preparing Cairn.

For detailed host checks and operational trade-offs, see the
[installation prerequisites](../install.md#get-missing-prerequisites),
[quickstart](../quickstart.md) and the
[reference Compose files](../../deploy/compose/README.md). Cairn v3.0.0
removed the manual native and Compose procedures, which ran on SQLite.

## Start the interactive wizard

From the root of the trusted checkout:

```sh
./cairn-install
```

The wizard asks for a unique lowercase installation name and a port.
Every installation is **Attic only**; managed Garden is added with
`--garden-config`. The wizard prints the complete configuration before it
creates or starts installation resources. Read that configuration: the name,
port, store and source become fixed for the named installation.

## Run without prompts

Automation must use `--non-interactive` and `--name`. It never waits for
stdin. Port 8000 is the default when `--port` is omitted. `--mode` is
optional: `docker` is the only mode and the default, so `--mode docker` is
accepted and changes nothing.

```sh
./cairn-install --non-interactive --name notes --port 8123
```

An installation keeps its catalogue in PostgreSQL, in a container of the
same Compose project; the installer generates its passwords and TLS bundle
and provisions the database. That needs rootful Docker without user-namespace
remapping and a state root outside any Git work tree. PostgreSQL is the only
store: `--store postgres` is accepted and changes nothing, and `--store
sqlite` is refused as an invalid argument
([The SQLite store was removed](#the-sqlite-store-was-removed)). The store is
recorded when the installation is first recorded, and `status` and
`ls --verbose` name it. The store is recorded before preflight runs, so if
preflight refuses the daemon, `blitz` that installation and install again on
a rootful Docker daemon without user-namespace remapping.

The source launcher uses its own checkout. A packaged `cairn-install` command
cannot infer the application source, so give it an explicit trusted checkout:

```sh
cairn-install --non-interactive --name notes \
  --source "$HOME/projects/cairn"
```

Use `--state-root /absolute/linux/path` only when the default private state root
is unsuitable. It is primarily useful for isolated tests.

## Disposable and native modes were removed

Cairn v3.0.0 removed the installer's `disposable` and `native` modes, its
`--keep-running` option and its `stop` stage, and with them all macOS support.
`--mode disposable` and `--mode native` are refused as invalid arguments.
The manual native installation and disposable script were removed in
v3.0.0 too; Cairn v2.0.x keeps them.

An installation recorded in disposable or native mode by Cairn 2.x, on Linux
or macOS, is still listed by `ls`, and `status` prints its recorded fields.
This installer refuses every operation that would change it (`install` with
the same name, `resume`, `rollback`, `blitz` and the Garden operations) with
`mode_removed`, before it changes any file, service or process.
If you need its data, follow the
[v2-to-v3 upgrade preparation](../install.md#sqlite-v1-and-retired-installation-modes)
and prove the new installation before retiring the original.
Roll it back or blitz it with the `cairn-install` from Cairn 2.x.

## Kubernetes mode was removed

Cairn v3.0.0 removed the installer's `kubernetes` mode and its `--kube-*`
options. The manual Kubernetes deployment path was removed in v3.0.0 too,
because it ran on SQLite only; see
[Kubernetes deployment was removed](../install.md#kubernetes-deployment-was-removed).
Cairn v3.0.0 runs on Docker Compose.

New Docker Garden configurations refuse `kubernetes_service_type` and
`allowed_cidrs`. Docker never enforced these options and `allowed_cidrs`
applied no restriction. See managed Garden for
[access restrictions](managed-garden.md#restrict-access-to-garden) and
[retained Docker records](managed-garden.md#kubernetes).

An installation recorded in Kubernetes mode by Cairn 2.x is still listed by
`ls`, and `status` prints its recorded fields, including the port-forward
command it recorded as its endpoint. This installer refuses every operation
that would change it (`install` with the same name, `resume`, `rollback`,
`blitz` and the Garden operations) with `mode_removed`, before it changes any
file, cluster object or container.
Its catalogue is SQLite. If you need its data, follow the
[v2-to-v3 upgrade preparation](../install.md#sqlite-v1-and-retired-installation-modes)
and prove the new installation before retiring the original. Roll it back
or blitz it with the `cairn-install` from Cairn 2.x.

## Garden server mode was removed

Cairn v3.0.0 removed the installer's `garden-server` mode, which installed
Garden as system services against an existing Cairn server, and its
`--server-config` option. Managed Garden on a Docker installation, added
with `--garden-config`, is unchanged; see the
[managed Garden guide](managed-garden.md).

An installation recorded in `garden-server` mode by Cairn 2.x is still listed
by `ls` with the features `Garden server`, and `status` prints its recorded
fields: the Cairn binding, the installed file digests and the backup hook. It
names the administrator token file but does not read it, and it does not
inspect the host. This installer refuses every operation that would change
it (`install` with the same name, `resume`, `rollback`, `blitz` and the Garden
operations) with `mode_removed`, before it changes any file or runs any
command. Cairn 2.x never offered `rollback` or `blitz` for this mode: remove
its Garden with `garden-remove` from the `cairn-install` from Cairn 2.x. That
revokes participant credentials and grants, stops and disables the Garden
units and removes unchanged installed files. It keeps `/var/lib/garden`, the
service account, directories and exported backups, and the record stays,
with status `rolled_back`.

No `cairn-install` deletes that record, so its name stays taken until you
remove its directory under the state root by hand. Do that only once the 2.x
`garden-remove` has finished and `status` shows `rolled_back`: before then
the directory is the only record of the units, files and accounts, and no
installer can remove them without it. First remove the sudo policy if you
installed it. Cairn 2.x wrote `garden-server.sudoers` beside `state.json` for
you to review and install, `garden-remove` does not take it out, and it is
root-equivalent: it lets your user install files staged under that directory
as root, including systemd units. Then copy out anything you still need from
`instance/garden-upgrades`, which holds the cold copies of Garden's data that
2.x upgrades took; they are not exported backups and go with the directory.

Until `garden-remove` runs, the installed units and any backup hook keep
running. The `cairn-install` from Cairn 2.x still runs `garden-upgrade` for
such a record, and `garden-backup` when the record has a backup hook; prefer
that to a hand upgrade. A hand upgrade replaces files the record holds
digests of. Afterwards the 2.x `garden-remove`, `garden-upgrade` and
`garden-backup` refuse with "Installed file digests changed", and `resume`
refuses with "Refusing to adopt existing server file" and marks the record
`failed`. Run `garden-remove` first if you mean to remove it at all. If you
do upgrade by hand, a hook written by `cairn-install` v0.8.0 or later exits 1
without stopping Garden while `/etc/garden/upgrade-in-progress` exists, so its
failure alert fires instead. A hook that started earlier is not stopped by the
flag, so a hand upgrade keeps this order: create the flag as root; run
`systemctl is-active garden-backup.service` and continue only when it prints
`inactive` or `failed` (otherwise wait for the backup to finish); then stop
Garden. Remove the flag once the upgraded Garden is verified. A hand-built
hook ignores the flag, so with one, schedule hand upgrades clear of its backup
timer.

## The SQLite store was removed

Cairn v3.0.0 removed the installer's SQLite store: `--store sqlite` is refused
as an invalid argument before any state is created, and every new
installation uses PostgreSQL.

A Docker installation recorded on SQLite by Cairn 2.x, with `--store sqlite`
or before `--store` existed (its record has no store and is read as SQLite),
is still listed by `ls`, and `status` prints its recorded fields with the
store `sqlite` and a `store_removed` note. This installer refuses every
operation that would change it (`install` with the same name, `resume`,
`rollback`, `blitz` and the Garden operations) with `store_removed`, before it
changes any file, container or volume. Operate it with the `cairn-install`
from Cairn 2.x: its `rollback` keeps the catalogue volume and its `blitz`
deletes it. Cairn v3.0.0 cannot open that catalogue, so to keep its memories,
move the catalogue to PostgreSQL with `cairn store-move` on v2.0.x before any
`blitz`.
[Upgrade from Cairn v2](../install.md#sqlite-v1-and-retired-installation-modes)
describes how to continue from the resulting PostgreSQL catalogue.
Moving the catalogue does not convert the record: it still says
SQLite, this installer keeps refusing it, and the installation is still
operated and removed with the Cairn 2.x installer. An installation made by
this installer is always a new one.

## Never use a 2.x installer on a 3.x installation

Do not run the `cairn-install` from Cairn 2.x on an installation made by
Cairn 3.x. Both use the same default state root and the 2.x installer does not
recognise a 3.x record as foreign, so check which checkout you are in before
`rollback` or `blitz`. This is what v2.0.6 does with one:

- `status` works and changes nothing.
- `rollback` is refused: `recorded Docker volume is missing`. The record then
  says `failed`; run the 3.x `resume`.
- `blitz` normally stops with `Recorded Docker volume ownership is malformed`.
  It has deleted nothing, and Cairn keeps running, but the record now says
  `blitzing`: the 3.x `resume` and `rollback` refuse with
  `This instance is being deleted`.
- `blitz` on a record that lists no volumes (tried with the list emptied by
  hand) reports `deleted`. It removes the installation directory with the
  database passwords, but leaves the volumes `cairn-install-NAME_pgdata` and
  `cairn-install-NAME_store-secrets`. No record names them any more; remove
  them with `docker volume rm`.

To get an installation back after the `malformed` refusal, do not run `blitz`
again: the 3.x `blitz` would finish the deletion. Copy `state.json` from the
installation's directory under the state root, then change its top-level
`"status": "blitzing"` to `"status": "failed"` and keep the file's mode
`0600`. Then run the 3.x `resume`. If it refuses because a Garden command is in
progress, run the command it names again, with that command's original options.
This was tried with and without Garden, and with an unfinished
`garden-upgrade`; other unfinished Garden commands were not tried. Do this
only if that 2.x refusal set the status, never after a 3.x `blitz`, which may
already have deleted something.

## Output and diagnostics

The default display is deliberately quiet: it shows the chosen configuration,
stage progress, failures and a final summary with the endpoint, state and
credential paths. A successful `blitz` instead prints only the deleted
installation's name and status, because its former paths and endpoint are no
longer usable. Detailed prerequisite probes, commands and command output still
go to the owner-only `commands.log`, with credentials redacted.

Install, resume, rollback and `rehearse-restore` finish with one copyable `Transcript: /absolute/path`
line pointing to that command transcript. Failed operations also print this line
when a transcript was created. File-generation details appear in the transcript
and verbose output. Successful blitz removes its transcript with the instance;
it does not print a path to a deleted file. Read-only `ls` and `status` do not
create a transcript or append that footer to their output.

Displayed commands share a current directory: `cd` appears on the first visible
command and when that directory changes. Hidden diagnostics do not change the
displayed directory. The log retains the complete working directory for every
command; quiet mode does not repeatedly announce omitted diagnostics.

Add `--verbose` to show those detailed diagnostics in the terminal and print
the full result JSON after install, resume, rollback or blitz. Probe output is
never used to disclose credentials.

```sh
./cairn-install resume --name notes --verbose
```

`status` prints a human-readable configuration block followed by its full
recorded result as JSON, without requiring `--verbose`. Its complete output is
not a standalone JSON document. Colour is limited to headings and outcome
labels on a terminal.
Set `NO_COLOR` (even to an empty value), set `TERM=dumb`, or redirect the output
to receive plain text with no ANSI escape sequences.

## Installation stages

The stage names below are the same names stored in `state.json` and shown by
`status`. A completion bit alone is never trusted on resume; the installer
checks the owned resource's real postcondition before another mutation.

### preflight — Check prerequisites and ownership

Checks the platform, runtime or Docker versions, port, source inputs and any
recorded resource ownership. Existing unowned services, projects and files are
refused rather than adopted or overwritten.

### garden_files — Prepare Garden files and participant credentials

When managed Garden is selected, validates the Garden configuration and writes
the owner-only TLS, server and participant files the Garden needs.
Installations without managed Garden skip this stage.

### garden_reconfigure — Attach Garden to the running Cairn installation

Used only when a Garden is added to an installation that is already verified.
Attaches the Garden runtime to the existing Cairn installation before Cairn is
started again. Docker recreates the Cairn container, so Cairn is briefly
unavailable; the installer announces this and asks for confirmation first.

### prepare — Prepare runtime and configuration

Builds the owned image and protected configuration. From v3.5.0 the configuration
of a new installation sets `mcp.instructions_realm` to `local`, or to the
recovery realm of a restore, so that agents are told which realm to use. An
existing configuration [stays as it is](#tell-agents-which-realm-to-use). Compose manifests are materialised in the private
installation directory rather than run from mutable checkout files.

This stage also generates the PostgreSQL passwords and TLS bundle with `cairn store secrets` into the
owner-only `instance/postgres/secrets` directory and writes the server's
client authentication file. Secrets are generated once: if a generated file
later goes missing, the installer stops rather than make a replacement that
no longer matches the database. The store is fixed when the installation is
first recorded.

### store — Provision the PostgreSQL store

Runs for every installation: PostgreSQL is the only store.
Starts the project's PostgreSQL service,
which is not published on a host port, and waits until it is healthy. It then
runs `cairn store bootstrap` and `cairn store migrate` in one-off containers
on the project network, as your own user, and publishes the CA certificate
and Cairn's own password into the volume only Cairn mounts. Each step is
recorded before and after it runs, so resume repeats only a step that did not
finish, and neither command recreates a database it has already provisioned.
This store needs rootful Docker without user-namespace remapping, and a state
root outside any Git work tree; preflight refuses anything else before the
store is prepared.

The store's TLS server certificate is valid for 397 days and its CA for 825.
The installer does not renew them: once the server certificate expires, Cairn
can no longer connect to its store. Note the date of installation,
[reissue the server certificate](postgres-store.md#reissuing-the-server-certificate)
in time and [replace the CA](#replace-the-stores-certificate-authority) before
it expires.

### bootstrap — Verify catalogue and retain administrator credential

Checks the catalogue offline (the store stage migrated it), then establishes the stable Cairn
identity and captures the administrator credential in a protected file. An
ambiguous post-commit result stops for explicit credential recovery; it does
not silently bootstrap again or issue a replacement.
Docker logging is disabled for the credential-minting one-off on first install
and on restore. Compose still passes its output to the installer's private capture.

If you interrupt the installer while that one-off runs, it waits up to 30
seconds for the one-off to finish, so that the credential is captured and
`resume` can use it. A second interrupt ends the wait. The installer then
removes the one-off (`cairn-install-NAME-mint`) before it exits. If the
installer itself was killed, the next `resume` or `rollback` gives a one-off
that is still running the same 30 seconds and then removes it. Closing the
terminal counts as one interrupt, and losing only the output, for example a
pipe to `tee`, does not stop the installer: `commands.log` stays complete. A
one-off cut off after it added the administrator but before it printed the
credential still ends in `needs_credential_recovery`.

The capture stays until `blitz` deletes the installation. `resume` after
`rollback` compares it with `admin.token` and refuses without it, and it holds
the identifiers needed to revoke a lost credential. It contains the same token
as `admin.token`, in the same private directory: protect both alike.

If the error is `needs_credential_recovery`, first use `rollback` with the same
name to stop owned services. Keep the whole private installation directory.
Its `instance/credentials/bootstrap.json` (or the `bootstrap_intent` path in
`state.json`) is the protected one-time capture; `instance/credentials/admin.token`
is the retained administrator credential. Never paste either file into an issue
or a terminal transcript. A complete capture can be reconciled by `resume`;
an existing realm with no usable capture cannot be safely bootstrapped again.

This exceptional case needs an operator to use Cairn's explicit offline
`recover` procedure, which creates an audited replacement principal and
credential. Follow the
[lost-token recovery procedure](../../deploy/compose/README.md#recover-a-lost-administrator-token),
which runs `scripts/recover-admin-token` with this installation's own Compose
invocation, gives that invocation for a guided-installer installation and says
where its bootstrap result keeps the lost credential's identifier.
That script refuses an installation with a managed Garden: recovering a
Garden-enabled installation is not yet supported by a scripted procedure.
The installer does not adopt a manually recovered credential or rewrite its
ownership record automatically. Preserve the record for diagnosis and use
the recovered credential with the [client guide](../clients.md#credentials).
Keep the recorded instance UUID and catalogue intact.
For a verified replacement installation, follow [Restore from a backup](#restore-from-a-backup).

### start — Start Cairn

Starts only the Compose project whose ownership is recorded for this
installation name. When `resume` starts a verified installation, it first
rebuilds images that were [pruned](#inspect-and-resume).

### verify — Verify identity and exact saved data

Authenticates the recorded Cairn identity and submits one stable synthetic
Attic write, then checks the exact bytes read back. Submission receipts and idempotency keys are
saved so resume does not ingest a committed check twice.

### garden_prepare — Prepare Garden runtime and configuration

When Garden is selected, prepares the owned Garden runtime and configuration
after Cairn has passed its own verification. It does not replace or adopt a
pre-existing Garden service.

### garden_import — Load Garden's data from the backup archive

From v3.5.0, used only by `garden-add --garden-backup`. Loads the data from the
installer's own copy of the checked archive into Garden's volume before Garden
first starts, then deletes the copy. A rerun after an interruption finishes the load or confirms
it. See [Move Garden to a new installation](managed-garden.md#move-garden-to-a-new-installation).

### garden_start — Start Garden

Starts the Garden container recorded for this installation and keeps
its endpoint within the configured TLS and ownership boundary.

### garden_verify — Verify Garden endpoint and participant bindings

Checks the authenticated Garden endpoint and verifies every configured
participant binding and adapter bundle. A Cairn verification does not imply
Garden verification.

### garden_restart — Restart Garden and verify the same bindings

Used only when a Garden is added. Restarts Garden alone, then repeats the
endpoint and participant-binding checks. Cairn keeps its generation and its
saved data.

### restart — Restart and verify the same saved data

Restarts the owned service and performs read-only checks against the same
identity and saved receipt. A run is reported as `verified` only after these
checks actually pass.

### rollback — Stop Cairn and preserve its data

Stops or disables only the proved-owned Cairn resources for an explicit
rollback operation. It retains the catalogue, credentials, configuration,
evidence and persistent storage so `resume` can restore the same instance.

### garden_rollback — Stop Garden and preserve its data

For an explicit rollback of a managed Garden installation, stops the proved-owned
Garden resources and closes its endpoint while retaining Garden data,
credentials and configuration for resume.

### garden_revoke — Revoke Garden participant credentials and grants

Used by `garden-remove`. Asks Cairn's catalogue which of the credentials and
grants issued to the participants are live, and revokes those. A rerun after an
interruption asks again and revokes only what is left.

### garden_detach — Detach Garden runtime and preserve requested data

Used by `garden-remove`. Removes the Garden runtime from the installation and
keeps Garden's data unless `--delete-data` was requested. Cairn is then verified
against its retained data before the Garden record is archived in
`garden_history`.

### garden_stage — Build and check the new Garden release

Used by `garden-upgrade`. Builds the Garden image from `--source`
beside the current one and checks that it reports the expected version. The
running Garden is not touched.

### garden_copy — Stop Garden and take a cold copy of its data

Used by `garden-upgrade`. Stops Garden and writes its data to a tar file under
`instance/garden-upgrades/`, recording the file's size and SHA-256.

### garden_swap — Switch Garden to the selected release, keeping the other

Used by `garden-upgrade`. Points Garden at the new release and keeps the
previous one for `--rollback`; a rollback swaps back the same way.

### garden_restore_data — Restore Garden data from the cold copy

Used by `garden-upgrade --rollback --restore-data`. Moves the current data
aside, keeping it, and restores the cold copy taken before the upgrade.

### garden_snapshot — Stop Garden and take a validated snapshot

Used by `garden-backup`. Stops Garden, takes a snapshot with the installed
release and starts Garden again.

### garden_archive — Write and verify the Garden backup archive

Used by `garden-backup`. Writes the snapshot and deployment files to one
archive with a SHA-256 sidecar and verifies it before removing the staged
snapshot.

## Inspect and resume

List recorded installations:

```sh
./cairn-install ls
```

The table shows name, mode, recorded status, port and features. Features are
`Attic only`; managed Garden is appended as `; Garden` when the installation
owns a Garden configuration. It does not
start services or probe live health. An unfinished blitz remains listed even if
only its recovery journal survives. Unreadable or malformed instance records
appear as unavailable while other instances remain visible. A missing state
directory produces an empty list without creating anything. Use `--state-root`
for a different installer state directory, or `--verbose` for JSON rows.

Each name defaults to
`~/.local/state/cairn-install/NAME/`. `state.json` records immutable options,
stable run and instance UUIDs, stage state, ownership receipts and verification
receipts. `commands.log` contains the explained commands and scrubbed output.
Credentials and installation files live below `instance/`.

Inspect the durable record without probing or changing the service:

```sh
./cairn-install status --name notes
```

`status` takes a shared lock on the instance record so it never reads a
half-written state. While another installer process holds that record, which
means an install, resume, rollback, blitz or Garden operation still running, it stops immediately
with `another installer is using this instance; wait for it to finish` rather
than waiting. `ls` reads the records without locking and stays available.

An installation recorded by Cairn 2.x with semantic search (Graphiti and
FalkorDB) still appears in `ls` and `status` as `Attic plus semantic search`.
This installer refuses every operation that would change it, with
`semantic_removed`; roll it back or blitz it with the `cairn-install` from
Cairn 2.x.
A Docker installation recorded on SQLite is refused the same way, with
`store_removed`; see [The SQLite store was removed](#the-sqlite-store-was-removed).
Any other Docker installation made by Cairn 2.x has a
configuration with a `graphiti:` block, which Cairn 3 refuses to load. This
installer refuses to rewrite that configuration, with `graphiti_removed`;
roll the installation back or blitz it with the `cairn-install` from
Cairn 2.x.
An installation recorded in disposable, native, Kubernetes or `garden-server`
mode is refused the same way, with `mode_removed`; see
[Disposable and native modes were removed](#disposable-and-native-modes-were-removed),
[Kubernetes mode was removed](#kubernetes-mode-was-removed) and
[Garden server mode was removed](#garden-server-mode-was-removed).

Resume after correcting the reported problem:

```sh
./cairn-install resume --name notes
```

When a new installation is refused for a reason `resume` would only meet again,
such as rootless Docker, the summary gives the `blitz` command that removes the
record instead. Nothing has been installed at that point.

A command refuses a record with a damaged field it needs, before it changes
the installation; repair `state.json` and run it again. `rollback` needs only
what stopping the services reads and `blitz` only what deletion reads. `blitz`
also compares the recorded resources with Docker before it marks the
installation as being deleted, so a refusal at that point leaves `resume` and
`rollback` available.

Resume requires the recorded source path and installation-relevant source
content to remain unchanged. It reuses the same run UUID, Cairn instance UUID,
credential, options and verification receipts. If the source or fixed options
differ, restore the recorded checkout instead of starting over under the same
name.

For a previously verified instance, resume starts the owned Compose project
and repeats
authenticated identity and saved-data reads before reporting
success. It does not submit another verification write.

Rollback removes the containers, so a later `docker image prune -a` can delete
the installation's images. `resume` rebuilds the Cairn and Garden images from
the recorded source, after checking that the source is unchanged, and Compose
pulls the PostgreSQL image again by its digest. This takes minutes and needs
access to the image and package registries. An image that is still there must
carry this installation's labels and recorded identity, or `resume` refuses.
After a build that did not finish there is no recorded identity; the image must
then carry the digest of the recorded source. Once `garden-upgrade --rollback`
has returned Garden to the release it was installed with, `resume` rebuilds that
image like any other. The image of an upgraded Garden came from another checkout, so `resume` cannot
rebuild it, and the same prune usually takes the earlier release that
`garden-upgrade --rollback` needs. Do not run `docker image prune -a` while such
an installation is rolled back, or first keep copies with `docker image save`.

Retained bootstrap captures must agree with the administrator token; contradictory
or missing captures require credential recovery rather than a new bootstrap.

## Tell agents which realm to use

Cairn sends its working instructions to memory MCP clients only if its
configuration names a realm in `mcp.instructions_realm`. Without them an agent
does not know which realm to pass. New installations have the setting from
v3.5.0. The installer never adds it to an earlier one by itself.

To add it, use the `cairn-install` of a v3.5.0 or newer checkout, and keep using
it for this installation from then on. The checkout that the installation was
made from must still be there, unchanged. Replace `notes` in all three places. If
you installed with `--state-root`, add it to both commands and change the path in
the first line. If `ls` shows a recovery realm, write that name in place of
`local`. Cairn is stopped for a short time:

```sh
config="$HOME/.local/state/cairn-install/notes/instance/config.yaml"
if [ ! -f "$config" ]; then
  echo "Stop: there is no $config; nothing was changed" >&2; false
else
  ./cairn-install rollback --name notes &&
    { grep -q '^mcp:' "$config" ||
      printf 'mcp:\n  instructions_realm: "local"\n' >> "$config"; } &&
    ./cairn-install resume --name notes
fi
```

You should see `Status: verified`. Then reconnect the agents. `Stop: there is no`
means that the path is wrong, or that the installation was interrupted before it
had a configuration: finish it with `resume` first, then run the block again.

The installer accepts exactly this addition, with the installation's own realm and in quotes,
and records it. After any other edit it refuses with `Owned file changed`: undo
the edit and run the block again.

## Replace the store's certificate authority

The private certificate authority (CA) of the installation's PostgreSQL store
cannot be renewed, only replaced. [Replacing the CA](postgres-store.md#replacing-the-ca)
says when to do it, and what to add if a file was lost or leaked. Cairn and
Garden stop for a few minutes. Facts, passwords, credentials and Garden's own
certificate stay as they are.

`./cairn-install status --name NAME` must show `verified`, `rolled_back`, or
`failed` because `resume` could not start Cairn with an expired certificate:
finish any other operation first. You also need the checkout that the
installation was made from, unchanged, because the procedure ends with
`resume`. The commands work with every 3.x release. Unless the certificate has
already expired, take a [backup](backup-restore.md#in-a-guided-installation)
first.

Work in Bash, in that checkout, as the user who installed, with the same
`DOCKER_HOST` and Docker context. Set the name, and change `state_root` if you
installed with `--state-root`. In a new shell, repeat this block:

```bash
NAME=notes
state_root="$HOME/.local/state/cairn-install"
INSTANCE="$state_root/$NAME/instance"
image="$(sed -n '/^  cairn:$/,/^    image:/s/^    image: "\(.*\)"$/\1/p' "$INSTANCE/compose.yaml")"
installation() {
  docker compose --project-directory "$INSTANCE" \
    --env-file "$INSTANCE/compose.env" -f "$INSTANCE/compose.yaml" \
    -p "cairn-install-$NAME" --profile garden "$@"
}
```

Set the old files aside:

```bash
if [ ! -d "${INSTANCE:?first run the block that sets the name}/postgres/secrets" ]; then
  echo "Stop: there is no $INSTANCE/postgres/secrets" >&2; false
elif [ -d "$INSTANCE/retired-tls" ]; then
  echo "Stop: $INSTANCE/retired-tls exists, so nothing was set aside now:" \
    "finish that replacement first" >&2; false
else
  installation stop && install -d -m 0700 "$INSTANCE/retired-tls.new" &&
    (for name in ca.key ca.crt server.key server.crt \
      .tls-ca.staging .tls-leaf.staging .tls-leaf.reissue; do
      [ ! -e "$INSTANCE/postgres/secrets/$name" ] ||
        mv "$INSTANCE/postgres/secrets/$name" "$INSTANCE/retired-tls.new/" || exit 1
    done) &&
    mv "$INSTANCE/retired-tls.new" "$INSTANCE/retired-tls" && echo "Set aside"
fi
```

You should see `Set aside`. `Stop: ... retired-tls exists` has two meanings. If
you were interrupted in this replacement, go on with the next block. If an
earlier replacement was never finished, **nothing has been replaced for this
incident**: finish the earlier one with the two blocks after this one first,
then run this block again. After any other error, correct the cause and run it
again. Do not run `resume` by itself now: it cannot start PostgreSQL without
the files.

The next block makes a new CA and certificate, gives Cairn the new `ca.crt`, and
starts the installation:

```bash
if [ ! -d "${INSTANCE:?first run the block that sets the name}/retired-tls" ]; then
  echo "Stop: first run the block that sets the old files aside" >&2; false
else
  installation stop &&
    docker run --rm --network none --user "$(id -u):$(id -g)" \
      --mount "type=bind,source=$INSTANCE/postgres/secrets,target=/secrets" \
      "$image" store secrets --dir /secrets &&
    installation run --rm --no-deps -T --entrypoint sh store-secret-init -euc \
      'install -o 65532 -g 0 -m 0400 /source/ca.crt /target/ca.crt' </dev/null &&
    ./cairn-install resume --non-interactive --name "$NAME" --state-root "$state_root"
fi
```

You should see `"created"` with exactly `ca.key`, `ca.crt`, `server.key` and
`server.crt`, and at the end `Status: verified`. If the block stops, or you are
not sure that it finished, run it again: `"created"` then lists only what was
still missing. An empty `"created"` at the **first** run means that nothing was
replaced: go back to the block that sets the files aside. Mode `0400` matters:
the installer refuses the file with any other. `resume` also gives Garden a new
container, which it needs after every restart of Cairn, and checks its
endpoint.

If one of the new files is lost before the old ones are deleted, delete all four
new ones in `$INSTANCE/postgres/secrets` (never those in `retired-tls`) and run this block again.

Take a backup again. When that works, the next block checks the replacement and
deletes the old files. Run it the same day:

```bash
if [ ! -d "${INSTANCE:?first run the block that sets the name}/retired-tls" ]; then
  echo "Stop: there are no old files to delete" >&2; false
elif ! ls "$INSTANCE/postgres/secrets/ca.key" "$INSTANCE/postgres/secrets/ca.crt" \
  "$INSTANCE/postgres/secrets/server.key" "$INSTANCE/postgres/secrets/server.crt" >/dev/null; then
  echo "Stop: the new files are not complete" >&2; false
elif cmp -s "$INSTANCE/retired-tls/ca.crt" "$INSTANCE/postgres/secrets/ca.crt"; then
  echo "Stop: the CA in use is still the old one" >&2; false
else
  docker run --rm --network none --user "$(id -u):$(id -g)" \
    --mount "type=bind,source=$INSTANCE/postgres/secrets,target=/secrets" \
    "$image" store secrets --dir /secrets &&
    installation exec -T cairn cat /var/run/secrets/cairn-store/ca.crt </dev/null |
    cmp - "$INSTANCE/postgres/secrets/ca.crt" &&
    started="$(docker inspect \
      --format '{{.State.StartedAt}}' "$(installation ps --quiet cairn)")" &&
    log="$(installation logs --no-log-prefix --since "$started" cairn)" &&
    grep -F '"runtime_started"' <<<"$log" &&
    rm -r "$INSTANCE/retired-tls" &&
    echo "Old files deleted. In use: the CA made on $(date -r "$INSTANCE/postgres/secrets/ca.crt")"
fi
```

It refuses if the CA did not change, if the new files are incomplete or
invalid, if Cairn's copy of `ca.crt` is another one, or if Cairn has not
started completely; it then deletes nothing. You should see a `runtime_started`
line and then `Old files deleted`, with the time of **this** replacement, not
of an earlier one. If it refuses, correct the cause and run the block before it
again.

**The way back** exists only until the old files are deleted, and must not be
used after a leak. This block first checks that the old files are complete and
still valid, and changes nothing if they are not; then go forward instead, with
the block that makes the new files. If it is interrupted, run **this** block
again, not that one: the files may be a mixture until it finishes.

```bash
old="${INSTANCE:?first run the block that sets the name}/retired-tls"
if ! ls "$old/ca.key" "$old/ca.crt" "$old/server.key" "$old/server.crt" >/dev/null ||
  ! docker run --rm --network none --user "$(id -u):$(id -g)" \
    --mount "type=bind,source=$old,target=/old,readonly" --entrypoint python \
    "$image" -c 'from pathlib import Path
from cairn.catalogue.pg_secrets import validate_tls
validate_tls(Path("/old"))'; then
  echo "Stop: the old files are not complete and valid; nothing was changed" >&2; false
else
  installation stop && rm -rf "$INSTANCE/postgres/secrets/".tls-* &&
    cp -p "$old/ca.key" "$old/ca.crt" "$old/server.key" "$old/server.crt" \
      "$INSTANCE/postgres/secrets/" &&
    installation run --rm --no-deps -T --entrypoint sh store-secret-init -euc \
      'install -o 65532 -g 0 -m 0400 /source/ca.crt /target/ca.crt' </dev/null &&
    ./cairn-install resume --non-interactive --name "$NAME" --state-root "$state_root" &&
    rm -r "$old" && echo "The old CA is in use again"
fi
```

You should see `The old CA is in use again`. The new files and `retired-tls`
are gone, so a later replacement begins with the block that sets the files
aside.

## Preserving rollback

Rollback stops or disables only resources whose recorded ownership still
matches. It refuses modified or foreign containers and projects.

```sh
./cairn-install rollback --name notes
```

It does not need the original source checkout. It retains catalogue data,
Attic, bootstrap capture, credentials, identity, configuration, evidence and
Docker volumes: it stops the owned Compose project without deleting its
volumes. The command prints the retained paths. A later `resume` restores the
same instance rather than creating a new UUID or token.

## Permanently remove a named installation

`blitz` is the destructive counterpart to preserving rollback. It permanently
removes everything recorded as owned by one named installer instance: its
dedicated containers, networks and volumes, persistent catalogue and
Attic data, configuration, credentials, verification
evidence, logs and installer state. Resource-ownership checks refuse foreign
containers and volumes, while path checks refuse unsafe
filesystem boundaries. Installer-owned local files are deleted even if their
contents changed after installation.

Review the [backup and restore procedure](backup-restore.md) first. Then run:

```sh
./cairn-install blitz --name notes
```

The command prints an irreversible-deletion notice and requires you to type the
exact installation name. `--yes` bypasses that prompt. Automation must use both
`--non-interactive` and `--yes`; without `--yes`, non-interactive blitz fails
without deleting anything:

```sh
./cairn-install blitz --non-interactive --yes --name notes
```

A successful blitz cannot be resumed or rolled back. It does not need the
original source checkout. If deletion fails or is interrupted, recovery
information records the deletion phase; correct the reported problem and run
`blitz` again with the same name. Do not use `resume` for a partially deleted
instance.

Blitz leaves shared inputs and caches alone: the source checkout, installed
toolchains and pulled images are not owned by one named installation.

Deletion follows normal filesystem semantics. It makes no claim
of secure erasure from storage media, snapshots or backups.

## Restore from a backup

A backup bundle of a guided installation, taken as
[backup and restore](backup-restore.md#in-a-guided-installation) describes,
restores only as a new installation that takes the bundle's instance ID.
The installer provisions pgvector 0.8.7 in `public`. The bundle must match
that version and schema, and its catalogue schema version must be one the
installing release packages; an earlier one is migrated. Guided restore recovers
catalogue custody and Attic. The installer has no semantic search option.
For v2.0.x bundles, see the
[guided upgrade restore](../install.md#restore-into-a-new-guided-installation).
Read what it brings back before you run it:

- Writes made after the backup are lost.
- A bundle is not encrypted and holds every credential verifier of the
  instance: protect it as you protect a credential store.
- Every credential issued before the backup works again through the API,
  because the bundle holds its verifier: the original installation's
  `admin.token`, client tokens, and any revoked after the backup. Revoke
  those again once the restore is verified. Credentials revoked before the
  backup stay revoked, and expiry still applies.
- The original installation of this instance must never serve again, on
  this host or any other. If two do, both accept every credential issued
  before the backup, their audit chains fork under one instance ID, and
  their writes and revocations diverge silently: Cairn cannot detect it.
  Stopping the original is not enough: a guided installation's `postgres`
  and `cairn` services use `restart: always`, so a stopped installation
  starts again whenever its Docker daemon restarts. The installer refuses
  an instance ID held by an installer record or unfinished blitz under the
  same state root, or by a container or volume of the same Docker daemon
  carrying its instance label. It cannot see another state root, a manual
  Compose deployment, another daemon or another host; the attestation and
  the confirmation carry that.
- Garden is not in the bundle. From v3.5.0, `garden-add --garden-backup`
  brings a managed Garden back afterwards, with its messages, participants and
  read positions, from an archive `garden-backup` took before you deleted the
  original installation: see
  [Move Garden to a new installation](managed-garden.md#move-garden-to-a-new-installation).
  Without that archive, the same participants cannot be added again. A
  catalogue Garden used holds a principal for each of its participants,
  labelled `garden-NAME`, and principal labels can never be reused. From v3.5.0,
  a plain `garden-add` with a participant name the old Garden had is refused
  before anything is changed. An earlier installer refuses it only after it was
  recorded, and the way on is `blitz` and the restore again. With new
  participant names, `garden-add` starts an empty Garden. Either way the installation
  must be recovered in `local`; the
  installer cannot attach a managed Garden to one recovered in another realm.
  A Garden run manually under its own runbook is unaffected by these
  restrictions. The old participants' credentials are restored with the
  catalogue and authenticate again wherever their tokens survive, until they
  expire. To prevent that, run `garden-remove` on the original installation
  before you take the bundle, or list and revoke them as
  [Remove Garden only](managed-garden.md#remove-garden-only) shows. Credentials
  the original had itself inherited from a restored bundle need the second way.
- The installer's administrator is new: `cairn recover` adds a principal
  `restored-admin-SUFFIX`, a suffix of eight hexadecimal digits the
  installer chooses and records before it mints, so a backup of a
  restored installation restores again under another label.

Keep beside each bundle a note of the Cairn release that took it: a bundle
restores with any release that packages its migration history, which
migrates it forward if the release's schema is later; a release whose
packaged history ends before the bundle's refuses it (`bundle_incompatible`).
The bundle's
files must be owned by the user who installs: the installer reads no file
another user owns, and the guided backup command leaves them so. Keep the
bundle outside every installer state root: the installer refuses one
under its state root or the default one (`bundle_in_state_root`), because
a blitz there can delete it.

```sh
./cairn-install install --name notes --restore-from /backups/cairn-backup-INSTANCE-TIME \
  --attest-trusted-source
```

The usual install options apply, and `--non-interactive` needs `--yes`
here too.

Before anything is created, the installer reads the bundle's
`manifest.json` and selects the recovery realm from its realm audit heads.
It uses a sole realm automatically. For multiple realms, pass
`--restore-realm NAME` with a name held in the bundle. If the flag is
missing for a multi-realm bundle (`restore_realm_required`) or names a
realm absent from a bundle that has realms (`restore_realm_unknown`),
the installer stops and lists up to ten realm names and the number of any
remaining realms. A bundle with zero
realms stops with `restore_realm_empty` because there is no realm in which
to recover an administrator.

The installer prints the instance ID and recovery realm and asks for
confirmation. It records that realm alongside the manifest digest and uses
the recorded value on resume. It checks the
instance ID again under an exclusive lock on the state root, so one of two
concurrent restores of a bundle is refused.

The installation then runs the normal stages in their order: prepare,
store, bootstrap, start and verify. The store stage runs `cairn restore`
where `store migrate` would run. Restore sees two read-only files and
nothing else from the bundle: a private copy of the manifest that was
confirmed, and the bundle's archive. It loads the archive only if its
digest matches that manifest, and replacing either file on the host after
the restore starts changes nothing it reads, so the bundle restored is the
one confirmed. Restore checks the manifest's audit boundary against the
loaded catalogue before activation.

The bootstrap stage mints no realm: the bundle brought it. Instead
`cairn recover` adds the new principal `restored-admin-SUFFIX` in the
selected realm, and its token
becomes the installation's `credentials/admin.token`: the installer never
reads or uses a token from before the backup. As for first bootstrap,
the installer records the minting before it runs and keeps its output, which
holds the token, in an owner-only capture under `credentials/`. A run cut
off before `admin.token` is written resumes from that capture. If no
complete capture survives, resume mints again only when the offline check
shows the earlier attempt added no principal, and otherwise stops with
`needs_credential_recovery`. Every attempt uses the same recorded label. So
the new administrator exists before Cairn first starts. In the verify stage it grants itself, once, at the realm root, the
data operations and audit reading first bootstrap gives (`cairn recover`
grants only grant management), and then the stage writes its one synthetic
check fact into that realm, as for a new installation.

`status` shows the bundle, its manifest digest, when it was taken, the
restore's run ID, the recovery realm and the administrator's label under
`restored_from`. The recovery realm also appears in `ls`. The
run ID is `null` when an attempt activated the catalogue but was cut off
before the installer recorded its answer: resume then finds the activated
catalogue offline and keeps it, without the run ID.

### Replace a damaged installation on the same host

Use the original installation's installer and state root for its lifecycle
commands. Add `--state-root ROOT` if it used a custom root. During a
[v2-to-v3 replacement](../install.md#restore-into-a-new-guided-installation),
use the v2 installer for the source. Use the v3 installer with separate
state roots for the proof and final replacement. The v3 installer checks for
legacy semantic search first (`semantic_removed`), then retired modes
(`mode_removed`) and Docker records marked SQLite (`store_removed`), even
after a catalogue move.

1. Have a bundle you can restore before you remove anything: take one now
   if the installation still backs up, or pick the newest you have. Copy
   it outside the installation's directory, outside every installer state
   root and outside every Docker volume, since blitz deletes all of those,
   and check that copy, where it lies, as [Check a bundle](#check-a-bundle)
   shows. Keep the Cairn source version that took it. Do the same for any
   Garden archive you need: `garden-backup` writes into the installation's
   directory unless given `--output`. Without one, a managed Garden cannot be
   brought back.
2. Read [what a restore brings back](#restore-from-a-backup), Garden
   included. Prove the restore on an isolated host or Docker daemon with a
   separate state root before a v2-to-v3 replacement. Keep the source fenced
   while the proof serves, and fence the proof before starting the replacement.
3. Immediately before removal, run
   `./cairn-install status --name notes --state-root ROOT` with the original
   installer. Proceed only if the JSON field `state` is
   `ROOT/notes/state.json` for the intended root and `instance_id` matches
   the value in the bundle's `manifest.json`.
4. Run `./cairn-install blitz --name notes --state-root ROOT` with the same
   installer, name and root. With v3, check that the warning names `'notes'
   under ROOT (instance ID)`, with the root and ID verified in step 3.
   Confirm by typing `notes`.
5. Install with `--restore-from` from the copy you checked, under the same
   name or another one. Use the installer and state root chosen for the
   replacement.
6. If the installation had a managed Garden, add it from its archive, as
   [Move Garden to a new installation](managed-garden.md#move-garden-to-a-new-installation)
   shows (from v3.5.0).

### Check a bundle

The manifest's digest must be the one `status` shows under
`restored_from.manifest_sha256` (or, before an install, the one you
recorded), and the archive must have the sha256 and length the manifest
names:

```sh
BUNDLE=/backups/cairn-backup-INSTANCE-TIME
sha256sum "$BUNDLE/manifest.json"
python3 -c 'import json, sys; m = json.load(open(sys.argv[1]))["members"][0]; print(m["sha256"], m["bytes"])' "$BUNDLE/manifest.json"
sha256sum "$BUNDLE/catalogue.pgdump"; stat -c %s "$BUNDLE/catalogue.pgdump"
```

This checks the bundle's bytes. Prove restorability with a restore into the
version you intend to run, which must have compatible packaged migrations. While
the original installation still runs, `cairn-install rehearse-restore` of that
version, v3.6.0 or later, does it in a spare database: see
[Rehearse the restore](postgres-store.md#rehearse-the-restore).

### When restore stops

Some messages print an installer command to run next, written as
`cairn-install VERB --name NAME --state-root ROOT`. From a source checkout,
which is how this guide runs the installer, type it with the launcher's
path: `./cairn-install VERB --name NAME --state-root ROOT`, in the checkout
the installation was made from. Keep the `--state-root` the message prints:
the same name can be recorded under two state roots.

Errors before anything is created, each of which leaves nothing to undo.
`instance_exists` has one message for each thing that can hold the name
or the instance ID; none of them is a reason to remove something you have
not identified:

- `An installation named NAME is already recorded for another instance, or
  cannot be read`: the name is taken. Choose another `--name` and leave
  that installation alone.
- `Instance ID is already installed as NAME`: an installation of the
  bundle's instance exists under this state root. If it works, you need no
  restore. If it is damaged, follow
  [Replace a damaged installation on the same host](#replace-a-damaged-installation-on-the-same-host),
  which starts with a checked bundle, before any blitz.
- `An unfinished blitz of NAME under ROOT still holds instance ID`: a blitz
  of that installation did not finish. Run the command the message prints,
  which names that state root, as
  [Permanently remove a named installation](#permanently-remove-a-named-installation)
  describes, and go on only if the confirmation shows the same state root
  and instance ID; then restore.
- `Cannot read the record NAME`: an installer record under this state root
  cannot be read, so its instance ID is unknown. The `ls --verbose` command
  the message prints lists it; inspect it before restoring.
- `No record under this state root holds instance ID, but Docker containers
  (or volumes) labelled with it exist`: something this state root does not
  record holds the instance, such as an installation under another
  `--state-root`, a deployment made by hand or a leftover. The message
  names the containers or volumes; `docker inspect` shows their labels,
  including the Compose project. Find out what they are before you remove
  anything: if they can serve, they may be the original installation.
- `bundle_in_state_root`: the bundle lies under the state root in use or
  the default one, where a blitz can delete it. Copy it elsewhere, check
  the copy and restore from that.
- `manifest_invalid`: `manifest.json` is not a valid `cairn.backup/v2`
  manifest; `bundle_unsupported`: it is a SQLite (`cairn.backup/v1`)
  bundle. Move a SQLite instance to PostgreSQL with `cairn store-move`
  while on Cairn 2.0.x and back that up.
- `invalid_arguments`: a missing `--attest-trusted-source` (restore runs the
  bundle's SQL as the database owner, so restore only this instance's own
  backup, kept in your custody), or `--garden-config` given too.

Errors later; `resume --name notes` is the next step for each unless it
says otherwise, and resume first checks the database offline: an activated
catalogue of this instance is kept, an empty database is restored into, and
an answer it cannot read changes nothing.

- `bundle_changed`: the bundle's `manifest.json` no longer has the
  confirmed digest, or the archive does not match it. Put the confirmed
  bundle back and resume.
- `bundle_unreadable`: restore could not read the bundle: its archive, or
  the copy of its manifest that the installer hands to restore. It does not
  say which. The database is untouched. Restore runs in a container as the
  user and main group that run the installer, without that user's other
  groups. Check that the bundle's files can be read that way and that their
  storage is healthy, or put a copy of the confirmed bundle back at the same
  path, then resume.
- `restore_refused`: restore refused before loading, or loaded and was
  rolled back (`load_failed`); the database is untouched. Fix the cause
  and resume. `bundle_incompatible` is one such refusal: the bundle's
  catalogue schema is from a later release, or is not one this release
  knows, or the PostgreSQL major version or the pgvector version or schema
  differs from the bundle's. A bundle from an earlier release is not
  refused: restore migrates it to this release's schema. An installation's
  source cannot change, so blitz it (nothing was loaded) and install again
  from a checkout of a release at least as new as the one that took the
  bundle.
- `restore_owner_check_required`, `restore_outcome_unknown`: restore did
  not report a usable outcome, or resume could not read the database's
  state. Resume; these are often transient. If `restore_outcome_unknown`
  persists, run the owner checks below. A load that committed before its
  grants were applied answers the offline check this way every time.
- `restore_target_dirty`: the database holds a loaded but unactivated
  restore. See [Before you blitz a restore](#before-you-blitz-a-restore).
  If the message says that the bundle holds texts that cannot be read, it
  names up to 100 of the affected facts, and up to 100 of the damaged reasons
  that belong to no fact, each by its table and ids. Restoring the same bundle again
  stops in the same way. Use a bundle from before the damage, or, after the
  blitz, install again with `--accept-unreadable-texts` beside
  `--restore-from`: everything is restored, and `status` shows how many
  texts cannot be read under `restored_from.unreadable_texts`. Cairn then
  starts. While a fact body cannot be read, `recall` leaves that fact out and
  counts it in `omitted.unreadable`, and a `history` of it fails.
- `needs_credential_recovery`: no complete `cairn recover` capture
  survives and the offline check shows that recover added a principal, so
  `restored-admin` may exist without a saved token. Resume cannot fix it.
  The restored catalogue is intact. Mint a token by hand as
  [Recover a lost administrator token](../../deploy/compose/README.md#recover-a-lost-administrator-token)
  describes for a guided installation. Use the realm shown as
  `restored_from.realm` in `status` for `--realm` (older records used
  `local`), and choose a new label. The installer cannot adopt a token
  minted by hand, so `resume` keeps stopping here.

### The owner checks for a guided installation

These are the read-only checks of
[backup and restore](backup-restore.md#the-two-read-only-owner-checks),
run as `cairn_owner` in a one-off PostgreSQL client container on the
installation's network. Save this as `owner-checks.sql`:

```sql
SELECT count(*) AS restore_sessions FROM pg_catalog.pg_stat_activity
WHERE datname = pg_catalog.current_database() AND usename = current_user
  AND application_name LIKE 'cairn-restore-%' AND pid <> pg_catalog.pg_backend_pid();
BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;
SELECT nspname FROM pg_catalog.pg_namespace WHERE nspname IN ('cairn', 'cairn_index') ORDER BY 1;
SELECT pg_catalog.to_regclass('cairn.store_activation') IS NOT NULL AS loaded \gset
\if :loaded
SELECT 'receipts: ' || count(*) FROM cairn.store_activation;
SELECT run_id, pg_catalog.encode(archive_sha256, 'hex') FROM cairn.store_activation;
\endif
COMMIT;
```

Then run it while the installation's `postgres` container runs. `NAME` is
the name of the installation you are restoring into, not the original's,
and `INSTANCE` is that installation's absolute instance directory, under
`--state-root` instead if you used one. The password stays in a file
inside the container:

```sh
NAME=notes
INSTANCE="$HOME/.local/state/cairn-install/$NAME/instance"
docker run --rm -i --network "cairn-install-${NAME}_default" --user "$(id -u):$(id -g)" \
  -v "$INSTANCE/postgres/secrets/cairn_owner:/run/cairn-owner:ro" \
  -v "$INSTANCE/postgres/secrets/ca.crt:/run/ca.crt:ro" \
  --entrypoint sh "$(docker inspect --format '{{.Config.Image}}' "cairn-install-${NAME}-postgres-1")" -c \
  'umask 077; printf "postgres:5432:cairn:cairn_owner:%s\n" "$(cat /run/cairn-owner)" > /tmp/pgpass
   PGPASSFILE=/tmp/pgpass exec psql --no-psqlrc -X -q -A -t -v ON_ERROR_STOP=1 "host=postgres port=5432 dbname=cairn user=cairn_owner sslmode=verify-full sslrootcert=/run/ca.crt target_session_attrs=primary"' \
  < owner-checks.sql
```

Read the output only if the command exited with status 0: otherwise the
checks did not all run, and what they printed proves nothing. The first
line is the number of restore sessions still open: if it is above 0, a
restore is still running; wait and run the checks again. Then:

- No schema listed: nothing is loaded. Resume.
- `cairn` and `cairn_index` listed, `receipts: 1`: the database is
  activated. Resume; the offline check keeps it.
- `cairn` and `cairn_index` listed, `receipts: 0`: loaded but not
  activated, with or without its grants. See
  [Before you blitz a restore](#before-you-blitz-a-restore).

### Before you blitz a restore

Blitz a restored installation only to repeat a restore that left a loaded
but unactivated database, and only when all of these hold. In each
command, add `--state-root ROOT` if the installation used one; the
installer's `restore_target_dirty` message prints the blitz command with
its state root and the instance ID.

1. The installer reported `restore_target_dirty`, or the owner checks
   above show `cairn` and `cairn_index` with `receipts: 0`.
2. Cairn never started on this database: `./cairn-install status --name
   notes` shows no `start` entry under `steps`. The stages before start
   are prepare, store and bootstrap, and the installer reports
   `restore_target_dirty` only from the store stage, so this holds for
   that error; check it anyway.
3. You hold a copy of the bundle outside the installation's directory,
   outside every installer state root and outside every Docker volume, and
   that copy, where it lies, is complete and unchanged
   ([Check a bundle](#check-a-bundle)).
4. No restore is still running: the owner checks show 0 restore sessions,
   and `docker ps --filter label=io.cairn.install.instance=ID --format
   '{{.Names}} {{.Label "com.docker.compose.service"}}'` lists no container
   without a service name (a one-off restore).

The database was created empty by this installation and Cairn never
served it, so everything in it came from the bundle, and a blitz loses
nothing the bundle does not hold. Then run `./cairn-install blitz --name
notes`. Check the state root and instance ID in the warning before typing
`notes` to confirm. Install again with `--restore-from` from the
copy you checked. If the record shows a recovery realm, pass that name
with `--restore-realm`.
