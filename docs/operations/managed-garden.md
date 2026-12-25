# Install Garden with Cairn

Add `--garden-config /absolute/path/garden.json` to a new installation; the
installer makes Docker installations only, on Linux. Garden becomes part of
the named installation's `status`, `resume`, `rollback` and `blitz` lifecycle.
This option does not adopt an existing Garden installation; from v3.5.0,
`garden-add` can take over the data of one from its `garden-backup` archive, see
[Move Garden to a new installation](#move-garden-to-a-new-installation).
**Garden is not supported on macOS**, and neither is the installer. The
installer's native mode, which built Garden on the host, was removed in v3.0.0;
see
[Disposable and native modes were removed](guided-installation.md#disposable-and-native-modes-were-removed).

## Configure HTTPS and participants

Arrange a non-loopback DNS name reachable from the agent machines and a
certificate whose subject alternative names cover it. `localhost`, names under
`.localhost`, and loopback IP addresses are not valid public Garden endpoints. Supply the PEM certificate chain and key
as regular files owned by the installer user; keep the key mode `0600`. An
internal CA is supported: include its PEM bundle as `tls_ca_file`, then install
that CA or use the generated CA setting on each adapter machine. Verification
does not skip certificate or hostname checks.

An internal CA certificate must declare `basicConstraints` with `CA:TRUE` and
`keyUsage` with `keyCertSign` (normally also `cRLSign`). The Garden leaf must
have a DNS subject alternative name for the endpoint host and `extendedKeyUsage`
with `serverAuth`. Python/OpenSSL enforces these properties even when `openssl
s_client` or `curl` accepts a looser chain. The installer reports the endpoint
hostname and the underlying OpenSSL verification reason when this check fails.

`port` is the local Garden listener and must be 1024–65535. The public endpoint
may use a different port, for example `https://garden.example.net/mcp` on 443
through an existing TLS-forwarding ingress to the local listener on 8443.

For a private test or lab CA, the repository helper generates and validates the
CA, server key and certificate chain, then saves a complete `garden.json` beside
them and prints the same configuration:

```sh
scripts/generate-garden-tls garden.example.net "$HOME/garden-tls"
```

The generated file includes absolute certificate paths, port 8443, an
`engineering` Garden scope, Val/Codex and Spike/Claude participants, internal
classification and an expiry one year ahead. Review those choices before use;
pass an optional third argument to set both the listener and endpoint port,
for example `scripts/generate-garden-tls garden.example.net "$HOME/garden-tls-2" 8444`.
Pass the file itself to the installer:

```sh
./cairn-install --garden-config "$HOME/garden-tls/garden.json"
```

Existing certificates, keys and `garden.json` are never overwritten. Run
`scripts/generate-garden-tls` with no arguments to see its usage and a complete
example. Managed sites should use their site PKI.

Example `/home/cairn/garden.json` (replace paths, DNS, scope and expiry):

```json
{
  "endpoint": "https://garden.example.net:8443/mcp",
  "port": 8443,
  "tls_cert_file": "/home/cairn/tls/garden-chain.pem",
  "tls_key_file": "/home/cairn/tls/garden-key.pem",
  "tls_ca_file": "/home/cairn/tls/internal-ca.pem",
  "scope": {
    "realm": "local",
    "segments": [{"kind": "garden", "identifier": "engineering"}]
  },
  "classification": "internal",
  "participants": {
    "spike": "claude",
    "val": "codex",
    "opencode": "opencode"
  },
  "expires_at": "2027-09-01T00:00:00Z"
}
```

Every participant receives its own workload principal, credential and expiring
grant in the new Cairn. The grant covers only the complete configured scope and
classification. Preserve any required job/run scope segments. Participants share
one Garden room; addressed messages route attention, they are not private rooms.
An OpenCode participant name denotes that participant's OpenCode plugin identity, not a model-family
identity: choose the real participant name for the agent running there.

A participant name has 1 to 56 lower-case letters, digits and hyphens, and starts
and ends with a letter or digit; Cairn or Garden refuses any other. From v3.5.0,
the installer refuses such a name when it reads the configuration.

The expiry is intentional. Resume checks existing credentials and permissions;
it does not extend expiry, undo revocation or mint replacement credentials behind
your back. If a one-time credential response is lost before protected capture,
installation stops with recovery information rather than claiming success.

## Docker installation

From the trusted Cairn checkout:

```sh
./cairn-install --non-interactive --name team \
  --garden-config "$HOME/garden-tls/garden.json"
```

The installer builds a separate Garden image and stamps the release version from
`pyproject.toml`. Guided builds record `io.cairn.source.digest` as the source
fingerprint; a clean checkout also records its Git commit under
`org.opencontainers.image.revision`. Dirty or history-free sources do not claim
a VCS revision. Garden shares Cairn's network namespace,
so credential diagnosis goes to `127.0.0.1:8000`; it receives its own data and
TLS/configuration mounts. Garden's TLS port is published by the Cairn container,
which owns that namespace. Cairn's own host publication remains loopback-only.
Route the configured DNS name to the host address that serves Garden. Manage
public DNS and firewall policy separately from the installer.

### Restrict access to Garden

Set `listen_address` in `garden.json` to a specific host IPv4 or IPv6 address
to bind Garden's published port to that address. The default is `0.0.0.0`.
The bind selects the destination address. Source IP restrictions require
forwarding rules, and an IPv6 `listen_address` needs them for IPv6 as well.

Ordinary ufw or firewalld `INPUT` rules do not filter traffic forwarded to
Garden's Docker-published port. Docker redirects published traffic before
ufw's `INPUT` rules. With firewalld integration enabled, Docker puts its
bridges in the `docker` zone with target `ACCEPT` and adds a policy permitting
forwarding to that zone. See Docker's [Packet filtering and firewalls](https://docs.docker.com/engine/network/packet-filtering-firewalls/).

To restrict access by source IP or subnet, filter Garden's forwarded traffic
in Docker's `DOCKER-USER` chain with the iptables backend, or in a base chain
with the `forward` hook in a separate table with the nftables backend. See
Docker's guidance for [iptables](https://docs.docker.com/engine/network/firewall-iptables/#restrict-external-connections-to-containers)
and [nftables](https://docs.docker.com/engine/network/firewall-nftables/#example-restricting-external-connections-to-containers).

## Kubernetes

Cairn v3.0.0 removed the installer's Kubernetes mode, including managed
Garden on Kubernetes and the `image`-based Garden configuration it used. The
installer refuses `kubernetes_service_type` and `allowed_cidrs` on new
`install` and `garden-add` input. Docker never enforced either option. An
`allowed_cidrs` list applied no restriction. See
[Restrict access to Garden](#restrict-access-to-garden).

Existing Docker records retain their saved options. When resupplying a Garden
configuration for an existing installation, you can omit both retired fields.
If you supply them, their values must match the record. For a Docker record
with a non-empty `allowed_cidrs` list, `status` includes a warning in its
output. `resume`, same-name `install`, `garden-add`, `garden-upgrade`,
`garden-backup` and `garden-remove` warn on stderr.

The installer also refuses a `garden.json` with a Garden `image`. Every
changing operation refuses a Cairn 2.x Kubernetes record with
`mode_removed`; roll it back or blitz it with the `cairn-install` from
Cairn 2.x. To keep its data, move it to PostgreSQL on v2.0.x and verify a
backup there first: v3.0.0 cannot open its SQLite catalogue. See
[Kubernetes mode was removed](guided-installation.md#kubernetes-mode-was-removed).

## Garden server

Cairn v3.0.0 removed the installer's `garden-server` mode, which installed
Garden as system services against an existing Cairn server, and its
`--server-config` option. An installation recorded in that mode by Cairn 2.x
is refused by every changing operation, including `garden-upgrade` and
`garden-backup`, with `mode_removed`; remove or upgrade its Garden with the `cairn-install`
from Cairn 2.x, which also backs it up when the record has a backup hook. A
hand upgrade makes those 2.x operations refuse afterwards. See
[Garden server mode was removed](guided-installation.md#garden-server-mode-was-removed).

## Remote adapters and verification

The final result prints Garden's HTTPS endpoint and the private adapter bundle
directory. Give each agent machine only its participant's profile/token and
required CA material through your existing secure transfer mechanism. Keep
tokens private. Do not copy the server TLS key or Cairn administrator token.

Install the `garden` binary and helper scripts on each agent machine using
`garden/scripts/install-user`, then follow the generated bundle README. Each
participant directory's README sets up the Garden home (`~/.garden`, or a new
`GARDEN_HOME` when one already exists), runs `garden home add-identity` with that
participant's `agent.token`, and installs the host plugin from
`garden/plugins/<host>` in the Cairn checkout: a Claude Code or Codex plugin
marketplace entry, or `garden.ts` copied to `.opencode/plugins/` for OpenCode.
The profile examples beside it remain for `garden doctor` below. The
installation runs Garden in a container and supplies no host-side binary;
install the adapter binary separately on the machine
where you run the verification command, including the installation host if
you choose to verify there. Host-local
paths need to refer to that machine. Codex additionally requires the
actual local thread/socket details; generated examples do not guess them.
OpenCode gets no profile: its plugin reads the Garden home. Use `garden-config --host claude|codex --profile ...
--binary ... --config ...` to merge the completed profile into the host's MCP
configuration. See [shared Garden and attention adapters](shared-garden.md) for
the exact host launch, hook and `garden-session` lifecycle procedures.

Managed Garden accepts only the hostname and public port in its configured
`endpoint`. The local listener may use a different port; ingress and proxies
must preserve the public HTTP Host while forwarding TLS. Unknown hosts are
rejected rather than treated as aliases.

Installation's `garden_verify` stage verifies authenticated MCP status for the
exact instance, scope, classification and participant bindings, then checks
again after restart. Local and port-forward verification still validates the
public certificate hostname and sends that endpoint's HTTP Host and public port, even over a local port-forward. This is the server-side deployment check.

Create the working profile in the participant bundle directory before running
`doctor`. For the Claude participant, the generated example needs no edits:

```sh
cd /absolute/path/to/participant-bundle
cp claude.profile.example.json profile.json
chmod 600 profile.json
garden doctor --profile "$PWD/profile.json"
```

For Codex, copy the generated profile example and complete the local thread
and socket details as directed by that bundle's README. An OpenCode bundle has
no profile; follow its README to install the plugin.
`garden doctor --profile /absolute/path/profile.json` verifies the authenticated
Garden binding. Add `--host` only when testing the local attention attachment;
that form requires a live local agent host. An `agent host rejected delivery`
result can represent Garden authentication or attachment rejection, so confirm
the profile's participant and credential before diagnosing either side. The
server-side `garden_verify` result and an HTTPS handshake ending in
unauthenticated `401` establish the deployment before adapter bundles are
distributed; each adapter still needs its own DNS, route and firewall test.

## Add, upgrade, back up and remove Garden

These operations work on a verified Docker installation.
Each one records a journal in the installation state. An interrupted
`garden-add` is finished with `resume --name team`; an interrupted upgrade,
backup or removal continues when you run the same command again, and while it
is in progress `resume`, `rollback` and the other Garden operations refuse.

### Add Garden to an existing installation

```sh
./cairn-install garden-add --name team --garden-config "$HOME/garden-tls/garden.json"
```

The installation must be verified and must not already have Garden. Docker
restarts Cairn to attach Garden; the command announces the outage and asks for
confirmation (`--yes` confirms without a prompt). The result prints the
participant bundle directory, as a fresh install does.

From v3.5.0, `garden-add` refuses participants whose names Cairn already knows
from elsewhere, usually from the Garden of the installation a restored backup
came from. Nothing is changed. Bring that Garden back with `--garden-backup`, as
[Move Garden to a new installation](#move-garden-to-a-new-installation) shows,
or use other names for an empty one. Participants of a Garden that was removed
from this installation can be added again as before. To read the names, Cairn's
PostgreSQL container must be running; if it is not, run `resume` first.

Cairn also refuses a credential to a participant who holds a live grant in a realm
that the installation's administrator does not manage. This shows only while the
add runs, as HTTP 403 from `/v1/issue-credential`. Every such grant has to be
revoked, with that realm's `realm_id`, by whoever issued it or by an administrator
with `grant-manage` at the root of that realm. This ends the participant's access
there, so do it only if nothing else uses the grant. Then run `resume`, before the
configuration's `expires_at`. An add with `--garden-backup` can be given up with
`garden-remove` instead; a plain one cannot.

The optional `stream` setting, `{"max_age": "168h", "max_bytes": 1073741824}`,
limits how long and how much Garden keeps. `max_age` is `"0"`, which sets no
limit, or at least `5m`: Garden cannot start with a shorter one, so the
installer refuses it. Without `stream`, `install` sets no limit and
`garden-add` sets the values shown. If an earlier `garden-remove` kept
Garden's data, `garden-add` uses the settings that data already has, and
refuses a configuration that asks for others before it changes anything:
Garden cannot change the retention of an existing stream. To start with new
settings, the kept data has to go: add Garden with its kept settings, run
`garden-remove --delete-data`, then add it again.

If the Docker volume with Garden's data (`garden-data`) has been deleted
outside the installer, `garden-add` refuses before it records anything;
`resume` and `rollback` refuse too, whether Garden is attached or was removed
with its data kept. The installer does not replace lost data with an empty
volume by itself. First check that Docker's context and `DOCKER_HOST` are those
the installation was made with: another Docker host does not have the volume.
If only Garden's volumes are missing, the refusal prints a
`docker volume create` command for each. Run them only if you accept that
Garden's messages are lost, then repeat the installer command; Cairn is not
affected. `garden-tls` holds no messages, only copies of Garden's TLS files,
which `resume` writes again. If any of Cairn's own volumes is missing too, the
refusal prints no command: that points to another Docker host. `blitz` does not
need the volumes.

An older installer did not compare the settings. Its `garden-add` over kept
data could fail with a Garden TLS error and leave Garden's container
restarting, because Garden refuses its own stream under other settings. No
messages are lost. To finish that add, use this installer from a checkout of
its own:

```sh
git clone https://github.com/veridian69/cairn.git "$HOME/cairn-new"
cd "$HOME/cairn-new"
./cairn-install resume --name team
```

Do not update the checkout the installation was made from. `resume` reads its
path from the record (`source` in `state.json`) and refuses if the path or
Cairn's files in it have changed; if you already updated it, check out the
earlier release there again. The new checkout supplies only the installer:
Cairn and Garden stay at the recorded release.

`resume` reads the settings from the kept stream itself, so it does not matter
whether the first installation was ever verified. It then corrects the add and
finishes it. With `--garden-config`, a `stream` that differs from the kept
settings is refused, and Garden's data and stream settings stay as they are.
Leave out `stream`, or leave out the file.

An older installer also accepted a `max_age` shorter than `5m`. Garden then
never starts and has no stream, so there is no setting to keep. Correct
`max_age` in the Garden configuration and finish the add with this installer,
from a checkout of its own as above: run the same `resume` command and add
`--garden-config` with the corrected file.

`resume` first checks in Garden's data that no stream exists, and refuses if it
cannot read the data. The check runs in the Cairn image, so `resume` first
rebuilds that image if it was pruned. Such a build happens after the options
are checked as far as possible without the data, and only if the installation's
recorded volumes are there. The image stays if the check then leads to a refusal. Only `stream` may differ from the recorded configuration;
without `stream`, the add gets the values `garden-add` sets. Without
`--garden-config`, `resume` refuses and names this command.

A first `install --garden-config` that recorded such a `max_age` and never
finished is corrected with the same command. Here only `max_age` may differ:
keep `stream` in the file, with its recorded `max_bytes`. If Garden already has
a stream, an interrupted correction had reached it: `resume` then only records
that stream's settings, and refuses a file that asks for others. An installation
that finished is not changed.

This cannot help an installation with a SQLite catalogue, which installers
from 3.0.0 on refuse. An older installer cannot correct the add either, and
`garden-remove` refuses an unfinished add. There is no supported repair that
keeps Garden's data there. Cairn itself keeps working; do not run `blitz`,
which deletes the data.

### Upgrade Garden

```sh
./cairn-install garden-upgrade --name team --source /path/to/new/cairn-checkout
```

`--source` is a Cairn checkout carrying the new Garden release; Cairn itself is
not changed. The upgrade builds the new release beside the current one, stops
Garden, takes a cold copy of its data under `instance/garden-upgrades/`, switches
release, starts Garden and checks the same participant bindings and data
generation. It needs free space of twice the data size and refuses data over
8 GiB. A downgrade is refused, the same release is a no-op, and the same version
with different Garden sources is announced as a rebuild. The previous release
and the last two cold copies are kept.

To go back to the previous release:

```sh
./cairn-install garden-upgrade --name team --rollback --restore-data
./cairn-install garden-upgrade --name team --rollback --keep-data
```

Before the new release has started, `--rollback` alone aborts the upgrade.
After that, choose one. `--restore-data` restores the cold copy and moves the
current data aside to `data.pre-restore-<id>`, which is kept: messages since the
upgrade are not lost, but they are no longer in the running Garden.
`--keep-data` keeps the current data with the older binary; `garden-backup`
then refuses until Garden is upgraded again, because the older binary cannot
snapshot the newer data. `--restore-data` also brings back who last held each
identity, so a connected session may be told that its identity was taken over
when nobody took it; restart that session.

### Move Garden to the memory v2 surface

From this release Cairn serves its memory API only under `/memory/v2`, and
`/memory/v1` answers 404. Garden checks each participant through Cairn's
diagnose endpoint, and a Garden of this release refuses to start with a
configuration that names `/memory/v1/diagnose`. Garden and Cairn therefore
change together, and neither order keeps Garden working through the change:

- Garden first: the new Garden calls `/memory/v2/diagnose` on a Cairn that
  serves only `/memory/v1`, receives 404, and every participant fails
  authentication.
- Cairn first: the old Garden calls `/memory/v1/diagnose`, receives 404, and
  fails the same way until Garden changes.

`garden-upgrade` keeps Garden's configuration and never changes Cairn. It reads
the diagnose path the new release requires from that release's
`garden/internal/gardenauth/diagnose_path.txt`; a release without that file
must show the earlier `/memory/v1/diagnose` check in `auth.go` and nothing
else, or the upgrade is refused. When the required path differs from the one
in the owned Garden configuration (`host.json`), it refuses with
`memory_cutover_required` before any work on Garden. With no unfinished
upgrade, Garden is still running and no journal is written. An unfinished
upgrade left by an installer without this check is refused at every phase,
and the message names the way back: `garden-upgrade --name team --rollback`,
with `--restore-data` once the new release has been started. Rollback is not
checked, and returns the earlier release with its unchanged configuration.
The new release may have changed Garden's data before its gateway refused the
configuration. `--restore-data` brings back the cold copy taken before the
upgrade and sets the live data aside for recovery, as `data.pre-restore-<id>`
beside the data directory. Run
`garden-upgrade` from a checkout of this release or later, because older
installers lack the check.

Use the installer checkout an installation was made from for its ordinary
`resume`. On a verified Docker installation made before this
release, `resume` from this release's checkout reaches participant enrolment,
which calls `/memory/v2/diagnose` on a Cairn that serves only `/memory/v1`, and
fails there before it reaches the Garden configuration. On an installation
that was never verified, it stops Garden for the bootstrap before failing the
same way, and leaves Garden stopped.

For Docker installations made before this release, Cairn stays at
the release it was installed from, which serves only `/memory/v1`, and this
installer does not upgrade an existing installation. Keep Garden on a release before memory v2,
where `garden-upgrade` works as before, or make a new installation from a
backup: `install --restore-from` moves Cairn's catalogue and, from v3.5.0,
`garden-add --garden-backup` moves Garden's data. See
[Move Garden to a new installation](#move-garden-to-a-new-installation). There
is no in-place cutover for an existing installation.

### Back up Garden

```sh
./cairn-install garden-backup --name team --output /safe/garden-backups
```

Garden is stopped while its snapshot is taken, then started and verified again
(`--yes` confirms the outage without a prompt). The result is
`garden-backup-<UTC stamp>.tar` with a `.tar.sha256` sidecar, holding the snapshot
and Garden's deployment files; it is verified before the staged snapshot is
removed. Without `--output`, archives go to `garden-backups/` in the
installation's state directory, which `blitz` deletes: copy them elsewhere. The
snapshot label is the installation name with everything except `a-z` and `0-9`
removed (lower-cased), and must be 1 to 16 characters, so `team-1` becomes
`team1`. Backup needs Garden 0.8.0 or later.

### Move Garden to a new installation

A guided installation reaches a newer Cairn by backup, `blitz` and
`install --restore-from`. From v3.5.0, `garden-add --garden-backup` then brings
its Garden back from a `garden-backup` archive. The whole sequence, for an
installation named `team`:

1. Let the participants finish; what they send after the next step is lost.
   With the old checkout, back up Garden outside the installation's directory:

   ```sh
   ./cairn-install garden-backup --name team --output /safe/garden
   ```

2. Optional, and the stricter way: revoke the participants' credentials before
   Cairn's own backup is taken, so that no old token works afterwards. Garden
   is gone from the old installation then.

   ```sh
   ./cairn-install garden-remove --name team --yes
   ```

   This revokes only what this installation issued. If it was itself made this
   way, tokens from the installation before it are still valid: list and revoke
   them too, as [Remove Garden only](#remove-garden-only) shows, before you take
   Cairn's backup.

3. [Back up Cairn](backup-restore.md#in-a-guided-installation), and copy and
   check the bundle, then remove the old installation, as
   [Replace a damaged installation on the same host](guided-installation.md#replace-a-damaged-installation-on-the-same-host)
   describes. `blitz` deletes Garden's and Cairn's data: go on only
   with the archive, its `.sha256` file and the bundle in place.

   ```sh
   ./cairn-install blitz --name team
   ```

4. With the new checkout, v3.5.0 or later, install from the bundle and add
   Garden from the archive:

   ```sh
   ./cairn-install install --name team --restore-from /safe/cairn-backup-INSTANCE-TIME \
     --attest-trusted-source
   ./cairn-install garden-add --name team --garden-config "$HOME/garden-tls/garden.json" \
     --garden-backup /safe/garden/garden-backup-STAMP.tar
   ```

   If the bundle holds more than one realm, add `--restore-realm local` to
   `install`: Garden can only be added to an installation recovered in `local`.

`garden.json` must name the archive's participants, all of them and no others,
and its `scope` and `classification`, and have an `expires_at` in the future.
Leave out `stream`: the messages keep the settings they were stored with, and
others are refused. Keep the `endpoint` if the agents are to go on without a
change. Participants can be changed later with `garden-remove` and
`garden-add`, which keep Garden's data.

- Kept: messages, participants' names, read positions, stream settings, and the
  tokens agents already have, unless step 2 revoked them.
- Issued again: a credential and grant for each participant, and the participant
  bundles. TLS files come from `garden.json`.
- Lost: messages sent after step 1, earlier Garden releases and cold copies, and
  the list of earlier backups.

**A later `garden-remove` does not revoke the old installation's credentials.**
It revokes those `garden-add` issued. The old ones came with Cairn's bundle and
stay valid until they expire: they read and write memories in Garden's scope,
and reach a Garden that has the same participants. This includes a credential
whose grant was revoked but which was not revoked itself: the grant `garden-add`
issues belongs to the participant, not to one credential, so the old token works
again. To end a credential earlier, use step 2, or list and revoke it as
[Remove Garden only](#remove-garden-only) shows.

The installer copies the archive into the installation's directory, checks the
copy before anything is recorded, and loads Garden's data from it; it deletes
the copy when the data is loaded. This needs free space there of twice the
archive's size, and the archive's size again in Docker's volume, which is not
checked. A refused archive leaves Cairn running without a Garden
(`garden_backup_refused`). It must be unchanged, complete and owned by you with
mode `0600`, with its `.sha256` file, also yours, beside it. Its Garden must
belong to this Cairn instance and be release 0.8.0 or later, but not later than
the Cairn checkout. The restored Cairn must hold the participants' principals,
so the bundle has to be from after that Garden was added. An installation that
still has the data of a removed Garden refuses an archive.

If `garden-add` is interrupted, run `resume --name team`; the archive itself is
no longer needed. To give up instead, run `garden-remove --name team`, which
accepts such an unfinished add at any point, revokes what it issued and leaves
Cairn as it was. The same helps if `resume` cannot go on, for example because a
one-time credential was lost (`needs_credential_recovery`) or the TLS key was
renewed meanwhile.

After that, `garden-add` can start again. If the archive's data had already been
loaded, `garden-remove` keeps it, and `garden-add` then refuses an archive:
leave out `--garden-backup` to use the loaded data, which needs no archive. To
load an archive instead, delete that data by running
`garden-remove --name team --delete-data` in the first place, or afterwards by
adding Garden without `--garden-backup` and removing it with `--delete-data`.

To go back to the earlier release, keep its checkout, its bundle and its Garden
archive: a bundle or archive from the newer release is refused there. Remove
the new installation with `blitz` and repeat step 4 with the newer installer
and the earlier files, adding `--source /path/to/old/cairn-checkout` to
`install`; `garden-add` takes the checkout from the record. Everything written
since those backups is lost.

Afterwards, keep using the newer checkout's `cairn-install` for this
installation. The v3.4.0 installer cannot handle a Garden added from an archive:
its `resume` fails with HTTP 400 and marks the installation failed, and its
`garden-remove` followed by its `garden-add` leaves only `blitz`.

### Remove Garden only

```sh
./cairn-install garden-remove --name team --yes
./cairn-install garden-remove --name team --yes --delete-data
```

`garden-remove` revokes every participant's credential and grant, removes the
Garden runtime and verifies Cairn again; distributed participant tokens stop
working. Garden's data is kept unless `--delete-data` is given. Cairn and its
catalogue are untouched; `garden-add` can add Garden again later.

Cairn's catalogue decides what there is to revoke, so an interrupted
`garden-remove` can be repeated, and something you revoked by hand before is no
obstacle. If the catalogue cannot be read, it stops before Garden is detached;
run it again once Cairn's PostgreSQL container works.

It does not revoke credentials another installation issued, which came with a
restored bundle. To find those, list what Garden's participants still hold:

```sh
docker exec cairn-install-team-postgres-1 sh -c \
  'PGPASSWORD="$(cat /run/secrets/postgres_password)" \
   PGOPTIONS="-c default_transaction_read_only=on" \
   exec psql -X -U postgres -d cairn -c "$1"' sh \
  "SELECT label, 'credential' AS kind, credential_id AS id, c.created_at, expires_at
     FROM cairn.credentials c JOIN cairn.principals USING (principal_id)
    WHERE label LIKE 'garden-%' AND credential_id NOT IN
          (SELECT credential_id FROM cairn.credential_revocations)
   UNION ALL
   SELECT label, 'grant', grant_id, g.created_at, expires_at
     FROM cairn.grants g JOIN cairn.principals USING (principal_id)
    WHERE label LIKE 'garden-%' AND grant_id NOT IN
          (SELECT grant_id FROM cairn.grant_revocations)
   ORDER BY 1, 4"
```

While Garden is installed, its own credentials are in the list; their IDs are
`garden.agents.NAME.credential_id` and `grant_id` in the installation's
`state.json`. Revoke one with the administrator's credential. For a grant, use
`/v1/revoke-grant` and `grant_id`:

```sh
curl --disable --silent --show-error --fail-with-body --noproxy '*' \
  --config "$HOME/.local/state/cairn-install/team/instance/credentials/curl.conf" \
  --header 'Content-Type: application/json' \
  --header "Idempotency-Key: $(cat /proc/sys/kernel/random/uuid)" \
  --data '{"realm_id": "local", "credential_id": "ID", "reason_code": "garden_remove"}' \
  http://127.0.0.1:8000/v1/revoke-credential
```

From v3.5.0, `garden-remove` also finds and revokes what an unfinished add with
`--garden-backup` was issued without seeing the answer: Cairn's catalogue keeps the
ID with the request. It refuses any other unfinished add; see
[Recovery](#recovery). If Cairn refuses a revocation, `garden-remove` still removes Garden but
ends with `garden_revocation_incomplete`. It names the ID, whether it is a
credential or a grant, the participant, the principal and until when it is valid.
All of these were issued by this installation, never by one a bundle came from.

`status` shows the same under `garden_unrevoked`, and `status`, `resume` and
`garden-add` end with that error until the matter is settled. Run `resume`, or
`garden-remove` again while Garden is gone: both try again. If Cairn still
refuses, revoke the ID as above and repeat. If that is refused with HTTP 403 too,
the installation's own administrator may no longer revoke: use the credential of
another administrator who may. An expired ID is revoked like any
other, so an entry does not end by itself.

## Recovery and removal

```sh
./cairn-install status --name team
./cairn-install resume --name team --non-interactive
./cairn-install rollback --name team --non-interactive
```

`status` reports retained state and the last recorded verification, without a
network probe. `resume` freshly verifies both services and retained agent
credentials. It uses the original pinned options and copied TLS material;
passing changed options is refused. `rollback` stops/removes owned runtime
resources while retaining Garden history, inbox state, credentials and config.
Resume can recreate the owned runtime against that retained data, and rebuilds
images that were pruned; see
[Inspect and resume](guided-installation.md#inspect-and-resume).
Legacy `garden` snapshot/reset commands do not manage this Garden deployment.

### Recovery

Two conditions stop `resume` from reusing the retained enrolment and need an
operator decision rather than a retry:

- `Garden authority has expired; explicit recovery is required`: the
  `expires_at` in the pinned options has passed. The grants and credentials
  Cairn issued for that window are no longer valid, and the installer never
  extends an authority window in place.
- `needs_credential_recovery` (`Credential plaintext was not captured` or
  `Garden credential capture differs from enrolment`): the one-time credential
  capture `instance/credentials/garden/NAME/issue.json` is missing, altered or
  does not match the enrolment receipt, so the participant's `agent.token`
  cannot be proved.

There is no in-place re-issue path. If Garden's installation or `garden-add` had
finished, remove Garden and add it again with a corrected configuration, with a
future `expires_at` and without `stream`:

```sh
./cairn-install garden-remove --name team --yes
./cairn-install garden-add --name team --garden-config "$HOME/garden-tls/garden.json"
```

Cairn, Garden's messages and its read positions stay. The same participants get
new credentials and grants: distribute the new participant bundles, as the
previous tokens stop working. `garden-remove` refuses a credential file that
was altered, rather than missing; restore the file first.

If the installation or the add never finished, `garden-remove` cannot help,
except for an add with `--garden-backup`; see
[Move Garden to a new installation](#move-garden-to-a-new-installation). Start
again:

```sh
./cairn-install rollback --name team --non-interactive
# Fix garden.json: a future expires_at, and the same endpoint/participants
# unless you intend a new deployment identity.
./cairn-install blitz --name team
./cairn-install --non-interactive --name team \
  --garden-config "$HOME/garden-tls/garden.json"
```

`blitz` deletes Garden history and inbox state along with Cairn's catalogue,
and the reinstall enrols fresh principals, credentials and grants. If Cairn holds
memories you need, back it up first. Distribute
the new participant bundles; the previous tokens and profiles stop working.

`blitz` is the destructive removal operation:

```sh
./cairn-install blitz --name team
```

It removes proved-owned Garden runtime resources and storage together with Cairn,
including the catalogue containing Garden's principals/grants. It does not remove
externally managed DNS, certificates or infrastructure. Interrupted
deletion retains its recovery journal; rerun the same command. A replaced
container is not adopted or deleted merely because its
name matches.
