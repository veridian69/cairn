# Install Cairn

Choose one path before installing tools. Every path here runs on Linux
`x86_64`, including WSL with a native Linux checkout; macOS is not supported.
Keep a Linux checkout, Python environment and data on Linux storage, not
`/mnt/c`.

Passing developer tests is separate from following these instructions as a new
user.

## Kubernetes deployment was removed

Cairn v3.0.0 runs on Docker Compose. The Kubernetes deployment path (the
Kustomize manifests, their OpenShift overlay and the manual Kubernetes guides)
was removed in v3.0.0 because it ran on SQLite only, and v3.0.0 removes SQLite.
Cairn v2.0.x keeps that path. A Kubernetes deployment's catalogue is SQLite,
which v3.0.0 cannot restore. To keep its data, follow the
[upgrade preparation](#sqlite-v1-and-retired-installation-modes) before
retiring it. An installation recorded
in the guided installer's Kubernetes mode by Cairn 2.x must be rolled back or blitzed
with the `cairn-install` from Cairn 2.x
([guided installation](operations/guided-installation.md#kubernetes-mode-was-removed)).

## Deprecated: SQLite, Graphiti and FalkorDB

The v2.0 line is the last to run on anything but PostgreSQL. Cairn v3.0.0
removes, with no compatibility period:

- **The SQLite catalogue.** Cairn 2.x used SQLite under `paths.data` when
  `store:` was omitted. Cairn v3 refuses an omitted or null `store:` with
  `store_required`, including when a `semantic:` block is present. Configure
  [PostgreSQL with pgvector](operations/postgres-store.md).
- **The Graphiti index and its FalkorDB service.** The `graphiti:` settings,
  `compose.graphiti.yaml` and the FalkorDB component go. The index is derived
  from the catalogue. See [PostgreSQL semantic search setup](operations/postgres-store.md)
  and [index rebuild](operations/semantic-fact-search.md#rebuild-and-targeted-repair-i-99).
- **Reading SQLite at all**, including by `cairn store-move`. v3.0.0 cannot
  open a SQLite catalogue to move it.
- **The legacy migration tool** (`cairn_migrate`), which imported the
  pre-Cairn system (its FalkorDB graph, Attic SQLite file and journals) into
  Cairn over `/v1`, together with its `falkordb` and `redis` Python
  dependencies. It remains in v2.0.x; run any legacy import from there.

An instance still on SQLite must therefore
[move to PostgreSQL while on v2.0.x](#sqlite-v1-and-retired-installation-modes)
and be verified there before upgrading.
There is no path from a SQLite catalogue straight to v3.0.0. Keep the last
v2.0.x SQLite backup; v3.0.0 cannot restore it.

Garden's own state database is not affected.

## Upgrade between v3 releases

A release with a later schema version refuses the catalogue until it has been
migrated. v3.2.0 is such a release after v3.0.x and v3.1.x, and v3.3.0 is
one after v3.2.0. v3.4.0 and v3.5.0 keep the schema version of v3.3.0. Follow
[Upgrading across a schema version](operations/postgres-store.md#upgrading-across-a-schema-version),
which covers the Compose project, a guided installation and going back.

## Upgrade from Cairn v2

Cairn v3.0.0 runs on Linux with Docker Compose and PostgreSQL. This guide
offers two routes for a v2.0.x PostgreSQL catalogue on the released baseline:

- [Upgrade in place](#keep-the-postgresql-database) on an existing
  PostgreSQL Compose deployment.
- [Restore with `cairn-install`](#restore-into-a-new-guided-installation)
  for catalogue custody and Attic only, with no semantic search. Use this
  route for installer-managed deployments with a compatible bundle.

If you need semantic search, or your bundle has pgvector outside `public`,
upgrade in place, or restore the bundle into a fresh deployment of your own:
[Set up your own Compose deployment](operations/compose-deployment.md#step-9-restore-into-a-new-deployment).
Such a restore has been rehearsed with bundles of the release that restores
them, not yet with a v2.0.x bundle.

Before switching the server, upgrade consumers of the Python client to v3
and check the [client upgrade order](clients.md#upgrade-order-for-memory-predecessors)
for other callers. Check any relay, Garden or proxy that still uses
`/memory/v1` against the [memory v2 client guide](clients.md#moving-to-the-memory-v2-surface).
Existing valid Cairn credentials keep working. Test a known recall query
before and after the switch. With semantic search active, `fused/v2` ranking
can change which facts appear and in what order.

After the switch, refresh every MCP client: refresh or reconnect the
connector in ChatGPT and claude.ai, and start new Claude Code and Codex
sessions. Many clients keep the tool list they fetched when they connected,
so until then they can show the previous release's tool descriptions; that
is not a server fault. Confirm the client shows the new list before judging
it. The memory MCP `diagnose` tool reports the running release as
`product_version`.

Pause writers and background jobs that can change the source. Take and
verify a PostgreSQL bundle with the source release using its backup and
restore instructions. v2.0.0 to v2.0.2 cannot take one: their `cairn backup`
refuses with `not_supported_on_postgres`. From those, move to v2.0.3 or a
later v2.0.x first, which has the same catalogue schema, and take the bundle
there. Keep it separately with the original image, Compose configuration and
credential files until you accept v3.

### Keep the PostgreSQL database

Stop the v2 Cairn service, disable its automatic restart across Docker
daemon restarts and suspend automation that could recreate it. Leave
PostgreSQL running. Run `cairn verify` with v2 and save the result for
comparison. Keep the existing PostgreSQL volume, instance identity, role
configuration and embedding settings.

Select the v3 image for Cairn in the same Compose project. Ensure the
configuration has `store:` and remove any old `graphiti:` block, even if
disabled. Keep Cairn stopped. Use a one-off `cairn` container with the
project's existing configuration and volumes. Set `owner_password_file`
to the absolute path of a protected copy of the owner password file with
mode 0400, owned by UID 65532 as seen by the container. Keep the mount
read-only.
With the project's usual Compose options and `/etc/cairn/config.yaml`
mounted, run:

```sh
docker compose run --rm --no-deps -T \
  -v "$owner_password_file:/run/cairn-owner-password:ro" \
  cairn store migrate --config /etc/cairn/config.yaml \
  --owner-password-file /run/cairn-owner-password &&
docker compose run --rm --no-deps -T \
  cairn verify --config /etc/cairn/config.yaml
```

The PostgreSQL owner password is only needed for the migration. With
v3.0.0, expect `status: ok`, `outcome: current` and `schema_version: 1` from
that command: v3.0.0 has no schema step. A release that packages one reports
`outcome: migrated` and its own
[schema version](operations/postgres-store.md#schema-versions), and the
same-volume return below is then no longer possible. The migration adds
`INSERT` on `cairn.fact_derived_descriptors` for `cairn_app`. Compare the
offline verify result with v2, including custody counts and search health.

If semantic search is enabled, run `cairn repair-index --config
/etc/cairn/config.yaml --dry-run` in a one-off container as for `verify`,
with Cairn still stopped. On a healthy index, `affected`, `targets`,
`queued` and `unrepairable` should all be zero. Resolve any discrepancy
before serving. With the same embedding settings, a healthy in-place index
is reused without re-embedding. This was verified on a v2.0.3 index built
with OpenAI `text-embedding-3-small`.

With callers still paused, recreate Cairn with the Compose options that
select the v3 image and configuration. Run
`docker compose up -d --no-deps --force-recreate cairn`.
`docker compose start cairn` starts the old container with its old image.
Inspect the running container and confirm its image ID matches the selected
v3 image. Check `/health/ready`, authenticate with an existing credential,
and check history, recall and an Attic read if used. Verify a v3 backup
before resuming callers and scheduled jobs.

#### Return to v2

Before either return path, pause callers and scheduled jobs and fence v3
across daemon and host restarts. Disable the v3 Cairn container's restart
policy with `docker update --restart=no CONTAINER`, stop it using the v3
Compose options, and disable any service or automation that could restart
or recreate it. Confirm that the v3 container is stopped with restart
policy `no` before starting v2. The two databases in a separate-target
return hold independent leases under the same instance ID.

- **Same volume.** This return was rehearsed with ordinary v3 writes from
  a v2.0.3 upgrade on a restored production-shaped store and from a v2.0.6
  upgrade on a synthetic store. It requires the unchanged catalogue
  baseline and no derived descriptors, so it is not possible once
  `cairn store migrate` has reported `outcome: migrated`: v2 refuses the
  store. Do not recreate that database, whatever v2's error suggests; use
  the separate target below. Keep `cairn derive-descriptors` off
  while you need this option. Restore the saved v2 Compose configuration,
  image selection and credential mounts. With the v2 Compose options, run
  `cairn verify` offline, then run the v2 owner migration using the
  read-only password mount above to restore v2 grants. Verify again and run
  `docker compose up -d --no-deps --force-recreate cairn` with the saved v2
  options.
- **Separate empty target.** If a schema step was applied, any derived
  descriptor was written, or v2 cannot verify the volume, keep the v3 volume and its service fenced.
  Restore the pre-upgrade bundle with the original v2 image and the
  PostgreSQL restore procedure from that release (see the
  [v2.0.6 procedure](https://github.com/veridian69/cairn/blob/v2.0.6/docs/operations/backup-restore.md#the-target-a-dedicated-empty-database)
  for an example). A restore returns to the backup boundary. Reconcile
  later writes and revocations before promoting the restored instance.

In either case, confirm the running image ID matches the saved v2 image,
check readiness and authenticate while callers are still paused. Check the
[client guide](clients.md#moving-to-the-memory-v2-surface) for releases
that cannot read `cairn.audit/v2` before resuming callers.

### Restore into a new guided installation

Use the v3 `cairn-install install --restore-from` with a verified v2.0.x
PostgreSQL 17 bundle on the v3 catalogue baseline (schema version 1, which a
later release migrates during the restore) that records
`pgvector_version: "0.8.7"` and `pgvector_schema: "public"` in
`manifest.json`. The guided installer provisions that version and schema.

Follow the
[restore procedure](operations/guided-installation.md#restore-from-a-backup)
for `--attest-trusted-source`, target isolation and Garden restrictions. Use
`--restore-realm NAME` if the bundle holds several realms. Keep the source
fenced from serving, including after a daemon restart. The restored service
holds the same instance identity. Use an isolated host or Docker daemon and a
separate v3 `--state-root` to prove the restore while retaining the source
installation. For a same-host replacement, fence the proof instance once
verified and follow the
[installer's replacement procedure](operations/guided-installation.md#replace-a-damaged-installation-on-the-same-host)
with the original v2 installer and its original state root for `status`
and `blitz`. Use the v3 installer and a fresh state root for the final
restore. The v3 installer checks for legacy semantic search first
(`semantic_removed`), then retired modes (`mode_removed`) and Docker records
still marked SQLite (`store_removed`).

### SQLite, v1 and retired installation modes

There is no direct upgrade from v2 SQLite or a v1 installation. Bring a
Cairn SQLite catalogue onto v2.0.x and follow
[Moving a SQLite store to PostgreSQL](releases/v2.0.0.md#moving-a-sqlite-store-to-postgresql).
Prepare a dedicated empty target with the PostgreSQL DBA guide from the
v2 release running `cairn store-move`
([v2.0.6 target preparation](https://github.com/veridian69/cairn/blob/v2.0.6/docs/operations/postgres-dba.md)).
Create the database, roles and extension, then stop before the DBA guide's
`cairn store migrate` step. The move creates the Cairn schemas. Supply a
stopped SQLite `--source-dir` or a supported SQLite `--bundle`, the target
configuration, an owner password file and a receipt directory as described
in the move procedure. If the bundle will be restored by the v3 guided
installer, provision pgvector 0.8.7 in `public` with schema usage for the
three Cairn roles, as in the
[empty-target `public` variant](operations/backup-restore.md#the-target-a-dedicated-empty-database).
For pre-Cairn data, use the separate
[legacy importer on v2](https://github.com/veridian69/cairn/blob/v2.0.6/docs/operations/migration.md).

Verify the PostgreSQL catalogue and a bundle on v2. If the bundle meets the
[guided restore requirements](#restore-into-a-new-guided-installation), use
that route to move from Kubernetes, native or disposable deployments, or
macOS, to Linux with Docker Compose.
If the source is installer-managed, run its lifecycle commands with the
original v2 installer and state root. Moving the catalogue leaves the
installer record unchanged. Keep the old backup and verify the replacement
before retiring the source with its original tools.

## Quick install with the guided installer

Most people should start here. `cairn-install` runs from a
[trusted checkout](#obtain-a-trusted-checkout), checks prerequisites before
preparing the runtime, installs one named Cairn, verifies it, and keeps private state
so it can resume, roll back or remove exactly what it created. It does not
upgrade or adopt an existing installation. The [installer reference](operations/guided-installation.md)
covers every flag and recovery path.

One mode: a persistent Docker Compose project with volumes, **Attic only**.
Its Kubernetes mode was removed in v3.0.0, as was the
[manual Kubernetes path](#kubernetes-deployment-was-removed): roll back or
blitz an installation recorded in that mode with the `cairn-install` from
Cairn 2.x. Its `disposable` and `native` modes and its macOS support were
removed in v3.0.0 too
([guided installation](operations/guided-installation.md#disposable-and-native-modes-were-removed)).
Use the guided installer for a fresh Attic-only deployment. For semantic
search, or to run the Compose project yourself, follow
[Set up your own Compose deployment](operations/compose-deployment.md) instead.

For centrally hosted agent chat, add the optional
[managed Garden component](operations/managed-garden.md) with `--garden-config`.
It supports verified HTTPS for remote adapters, and Garden-aware resume,
rollback and removal.

Prerequisites, all of which the installer checks itself:

- Linux `x86_64`, an ordinary non-root user, the checkout on a native Linux
  filesystem, `python3` 3.12–3.14 to launch the installer, an unused loopback
  port (default 8000) and access to the locked dependencies.
- Docker Engine 25.0 or newer, Compose 2.20.2 or newer and trusted access to
  the Docker daemon. The PostgreSQL store, the only one, also needs rootful
  Docker without user-namespace remapping.

Run from the root of the checkout. `./cairn-install` alone asks each question
interactively; the non-interactive form below makes the same choices explicit
(port 8000 is the default):

```sh
./cairn-install --non-interactive --name notes --port 8123
```

An installation keeps its catalogue in PostgreSQL, which the installer
provisions in the same Compose project. PostgreSQL is its only store: the
SQLite store was removed in v3.0.0, and an installation recorded on SQLite by
Cairn 2.x is refused with `store_removed`
([guided installation](operations/guided-installation.md#the-sqlite-store-was-removed)).

A successful run prints each stage, then a summary that begins with
`Status: verified` and lists the endpoint, the state file and the administrator credential path, followed by
one `Transcript:` line. Verified means the authenticated identity, the exact Attic
bytes and retention across a restart all passed. A fresh write can still return `503 evidence_pending` on its first
read while delivery is queued; retry after the indicated `Retry-After` delay.
The installation is left running on `http://127.0.0.1:PORT`. Continue with the
[client guide](clients.md) using the credential file it named. On any failure,
fix the reported problem and resume:

```sh
./cairn-install ls                      # recorded installations, no live probe
./cairn-install status --name NAME      # configuration, then recorded state JSON
./cairn-install resume --name NAME      # continue after a fix or interruption
./cairn-install rollback --name NAME    # stop owned resources, keep all data
./cairn-install blitz --name NAME       # delete everything owned by NAME
```

`rollback` is preserving: it stops or disables only resources the installer
owns and keeps data, volumes, credentials and evidence, so `resume` later
restores the same instance. `blitz` is destructive: it permanently deletes every
file, container and volume owned by that name after you type the name to
confirm, and it cannot be undone. Retry `blitz` if deletion is interrupted. Take a
[backup](operations/backup-restore.md) first if the data matters.

## Manual procedures were removed

Cairn v3.0.0 removed the manual procedures: the persistent native systemd
installation, the manual disposable script and the manual Docker Compose
procedure. They ran on SQLite, which v3.0.0 refuses. Cairn v2.0.x keeps them.
The Compose procedure on PostgreSQL that replaces the last one is
[Set up your own Compose deployment](operations/compose-deployment.md).
To develop Cairn, follow the [full developer validation](#full-developer-validation);
it does not install a persistent service.

## Obtain a trusted checkout

The public repository on GitHub, [veridian69/cairn](https://github.com/veridian69/cairn),
is the distribution source. Clone it and record the revision you install from;
to install a specific release, check out its tag after cloning and record that
revision instead.

```sh
mkdir -p "$HOME/projects"
cd "$HOME/projects"
git clone https://github.com/veridian69/cairn.git cairn
cd cairn
git rev-parse HEAD
```

If you already have this checkout, open a terminal in its root instead. Unless
a guide explicitly changes directory, commands run from the root containing
`pyproject.toml`, `uv.lock` and `deploy/`. Record the revision printed above for
acceptance. Initial source installation needs access to the locked Python
package indexes; Docker additionally needs access to the image registries.

## Get missing prerequisites

Check versions **before** following a procedure. A missing command is a failed
prerequisite, not a reason to improvise an alias. On Ubuntu 24.04 x86_64, an
administrator can install the common shell tools and native Python with:

```sh
sudo apt-get update
sudo apt-get install --yes git bash coreutils curl jq python3.12
```

The Compose and developer paths also need `make` and `sed`:

```sh
sudo apt-get install --yes make sed
```

Install `openssl` only for managed Garden, whose TLS helper
`scripts/generate-garden-tls` uses it:

```sh
sudo apt-get install --yes openssl
```

For another Linux distribution, have its administrator install the equivalent
packages through its normal package policy.

The source installer accepts the host's `python3` when it is
Python 3.12–3.14; do not replace the system interpreter.

Docker users should follow the official
[Engine installation](https://docs.docker.com/engine/install/) and
[Compose plugin installation](https://docs.docker.com/compose/install/linux/)
for their distribution. Access to the Docker socket is effectively root access.
Have an administrator grant it only to a trusted operator; do not blindly add
users to a privileged group.

## Quick Attic write/read test

After first boot, run the [client credential setup](clients.md#credentials)
with the instance's `base_url` and retained `credential_file`, in the client
terminal at the repository root. These commands use that protected
`curl_config` and the bootstrap administrator's grant at
`local/repository:example`; no model provider is needed.

Commit one small synthetic text payload and read it back byte-for-byte:

```bash
set -eu
umask 077
install -d -m 0700 "$HOME/.local/state/cairn-checks"
evidence_check_dir="$(mktemp -d "$HOME/.local/state/cairn-checks/evidence.XXXXXXXX")"
printf 'Retained evidence verification files: %s\n' "$evidence_check_dir"
printf 'Cairn Attic check: café.\nExact second line.\n' > "$evidence_check_dir/payload.txt"
python3 -c 'import uuid; print(uuid.uuid4())' > "$evidence_check_dir/idempotency-key"
jq -n --rawfile payload "$evidence_check_dir/payload.txt" '{
  scope: {
    realm: "local",
    segments: [{kind: "repository", identifier: "example"}]
  },
  classification: "internal",
  source_type: "human",
  facts: [{body: "The installation has submitted a synthetic Attic payload."}],
  evidence_payload: $payload
}' > "$evidence_check_dir/ingest.json"

if http_status="$(curl --disable --silent --show-error --noproxy '*' \
  --max-time 30 --request POST --config "$curl_config" \
  --header 'Content-Type: application/json' \
  --header "Idempotency-Key: $(cat "$evidence_check_dir/idempotency-key")" \
  --data-binary "@$evidence_check_dir/ingest.json" \
  --output "$evidence_check_dir/ingest-response.json" \
  --dump-header "$evidence_check_dir/ingest-headers" --write-out '%{http_code}' \
  "$base_url/v1/ingest")"; then
  printf 'Ingest HTTP %s\n' "$http_status"
  cat "$evidence_check_dir/ingest-response.json"
  printf '\n'
else
  printf 'Commit uncertain; retain the same request and key in %s.\n' "$evidence_check_dir" >&2
  exit 1
fi
test "$http_status" = 200
jq -e '
  (.outcome == "committed" or .outcome == "replayed") and
  (.mutation_receipt | type == "object") and
  (.audit_receipt | type == "object") and
  (.result.evidence_id | type == "string")
' "$evidence_check_dir/ingest-response.json" >/dev/null
jq -er '.result.evidence_id' "$evidence_check_dir/ingest-response.json" > "$evidence_check_dir/evidence-id"

python3 scripts/verify-retrieval.py \
  --base-url "$base_url" \
  --credential-file "$credential_file" \
  --evidence-id "$(cat "$evidence_check_dir/evidence-id")" \
  --payload-file "$evidence_check_dir/payload.txt" \
  --deadline 120 --request-timeout 10 --max-attempts 30
```

Expect `"status": "verified"` with the saved evidence ID and SHA-256. The helper
checks exact UTF-8 bytes, byte length and digest. It retries only evidence reads,
honours `Retry-After`, and fails after 120 seconds or 30 attempts. Corruption or
mismatched bytes fail immediately. This proves Attic custody and recovery of
this payload, not factual truth.

The payload remains in the persistent store. Retain the printed directory.
After restarting the instance, rerun **only** the final
`python3 scripts/verify-retrieval.py` command with the same saved ID and
payload file. Do not repeat a committed ingest. If the ingest
transport fails, its commit is uncertain: reuse the saved request and key as
explained in the [full round-trip procedure](operations/evidence-verification.md).

## Full developer validation

This path is for changing or validating Cairn, not a prerequisite for using it.
It requires the host tools above, Python 3.12–3.14 (the repository defaults to
3.14), uv 0.12.14, Go 1.26.12+, Node.js 22.18+ (OpenCode plugin tests), make,
a C compiler for Go race tests, and Docker with the Compose plugin. Bubblewrap at
`/usr/bin/bwrap` (verified with 0.9.0),
`/usr/bin/python3`, merged-`/usr` and permitted unprivileged user/PID/mount
namespaces are required for host-isolation tests. Do not disable host security
policy to conceal a failed namespace check. Ask the host administrator for a
supported test environment.

On Ubuntu, the extra build tools are provided by `build-essential`, `golang-go`
and `bubblewrap`. An older packaged Go, from 1.21, downloads the Go 1.26.12
toolchain that both modules name, unless `GOTOOLCHAIN` forbids it; otherwise use
the [Go installation instructions](https://go.dev/doc/install). Docker/Compose
installation is described above.

Install uv 0.12.14 using the
[uv installation instructions](https://docs.astral.sh/uv/getting-started/installation/)
with that pinned version. Review the downloaded script before running it:

```sh
uv_installer="$(mktemp)"
curl --fail --show-error --silent --location --proto '=https' --proto-redir '=https' --tlsv1.2 \
  https://astral.sh/uv/0.12.14/install.sh -o "$uv_installer"
cat "$uv_installer"
sh "$uv_installer"
rm -f "$uv_installer"
export PATH="$HOME/.local/bin:$PATH"
uv --version
```

Expect `uv 0.12.14`. Add `$HOME/.local/bin` to your shell's startup PATH
if needed. From the repository root:

```sh
for tool in git make cc go uv jq docker; do
  command -v "$tool" || exit 1
done
go version
uv --version
docker compose version
/usr/bin/python3 --version
/usr/bin/bwrap --version
/usr/bin/bwrap --unshare-user --unshare-pid --ro-bind / / /usr/bin/true
uv sync --locked
make check
```

Expect every prerequisite command to exit zero, the stated versions, and a
successful `make check`. Contract regeneration and Compose configuration
validation run locally. `make check` requires the PostgreSQL tests to pass
with Docker and the pinned database image. Tests, locked package installation
and dependency auditing may need internet access. Record the actual summary,
revision and environment. Run the installation separately to check the new
user procedure.
