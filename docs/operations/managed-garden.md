# Install Garden with Cairn

On Linux, add `--garden-config /absolute/path/garden.json` to a new native, Docker or
Kubernetes installation. Garden becomes part of the named installation's
`status`, `resume`, `rollback` and `blitz` lifecycle. Disposable mode remains a
Cairn-only smoke test. This option does not adopt an existing Garden installation.
**Garden is not supported on macOS.** Run Garden on Linux. macOS native mode
supports Cairn catalogue memory and Attic without Garden.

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
./cairn-install --mode docker --garden-config "$HOME/garden-tls/garden.json"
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

The expiry is intentional. Resume checks existing credentials and permissions;
it does not extend expiry, undo revocation or mint replacement credentials behind
your back. If a one-time credential response is lost before protected capture,
installation stops with recovery information rather than claiming success.

## Native and Docker

From the trusted Cairn checkout, choose one:

```sh
./cairn-install --non-interactive --mode native --name team \
  --garden-config "$HOME/garden-tls/garden.json"

./cairn-install --non-interactive --mode docker --name team-docker \
  --garden-config "$HOME/garden-tls/garden.json"
```

Native mode builds Garden from the included `garden` Go module and needs its Go
toolchain dependencies. The build stamps the release version from
`pyproject.toml` (`instance/garden/bin/garden --version`), and keeps Go's build
and module caches under `instance/garden/go-build` and
`instance/garden/go-mod` in the installation state directory, so `blitz`
removes them with everything else. The Go toolchain's own telemetry directory
(under the user's config directory) is outside installer control; disable it
with `go telemetry off` if your policy requires. Native mode installs a
separate systemd user unit alongside Cairn's unit. Both use the existing
dedicated installer account; separate directories do not provide an
operating-system security boundary between those same-user processes. The
ordinary native lingering/login requirements apply.

Docker builds a separate Garden image and stamps the release version from
`pyproject.toml`. Guided builds record `io.cairn.source.digest` as the source
fingerprint; a clean checkout also records its Git commit under
`org.opencontainers.image.revision`. Dirty or history-free sources do not claim
a VCS revision. Garden shares Cairn's network namespace,
so credential diagnosis goes to `127.0.0.1:8000`; it receives its own data and
TLS/configuration mounts. Garden's TLS port is published by the Cairn container,
which owns that namespace. Cairn's own host publication remains loopback-only.
Permit the Garden port through the host firewall and route the configured DNS
name to it. The installer does not alter your firewall or public DNS.

## Kubernetes

Use the existing [Kubernetes installer prerequisites](guided-installation.md).
Garden supports either a registry-published image or a locally built image
staged into the eligible nodes' containerd caches. Both paths require an
immutable image digest. `--kube-preloaded-image` controls Cairn only; Garden's
local path requires its own `--kube-garden-receipt`.

For a registry, build `garden/Dockerfile` with `garden/` as its context, publish through
your normal image pipeline, and arrange node pull access. Without a Garden
receipt the installer uses `imagePullPolicy: Always`.

### Build and stage Garden without a registry

Run from the trusted Cairn checkout on Linux/amd64 with Docker, Python 3,
`kubectl`, SSH and the [node staging prerequisites](../../deploy/falkordb/README.md).
Nodes must be Ready, schedulable Linux/amd64 containerd nodes, with no
`NoSchedule` or `NoExecute` taints. The storage class must support
`ReadWriteOncePod` and use `WaitForFirstConsumer`. Select nodes that can mount
the instance's volumes. The installer constrains Cairn and Garden placement to
these nodes before creating or binding their storage.

Set the actual context and Kubernetes-node-to-SSH mapping; the names need not
match. Add a separate `--node NODE=SSH_ALIAS` argument for every eligible node
you select. Each SSH alias needs the documented non-interactive sudo access.
The example uses `reference` for both names; replace it for another cluster.

```bash
set -eu
kube_context=kubernetes-admin@kubernetes
kube_node=reference
node_ssh=reference
if test -n "$(git status --porcelain --untracked-files=all)"; then
  printf 'Build from a clean trusted checkout so the image revision is accurate.\n' >&2
  exit 2
fi
garden_version="$(uv run --locked python -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
docker build --build-arg VERSION="$garden_version" \
  --build-arg REVISION="$(git rev-parse HEAD)" \
  --tag cairn-garden:local --file garden/Dockerfile garden
garden_digest="$(docker image inspect cairn-garden:local --format '{{.Id}}')"
garden_tag="cairn.local/garden:build-${garden_digest#sha256:}"
garden_image="cairn.local/garden@$garden_digest"
mkdir -p build
garden_stage_dir="$(mktemp -d "$PWD/build/garden-image-stage.XXXXXX")"
docker image tag cairn-garden:local "$garden_tag"
docker image save --output "$garden_stage_dir/image.tar" "$garden_tag"
python3 scripts/kubernetes_image_stage.py \
  --context "$kube_context" --archive "$garden_stage_dir/image.tar" \
  --image "$garden_image" --node "$kube_node=$node_ssh" \
  --output "$garden_stage_dir/kubernetes-receipt.json"
printf 'Garden staging directory: %s\n' "$garden_stage_dir"
```

Each run creates a fresh staging directory; keep its printed path in your installation record.
Keep the archive and receipt. The staging helper verifies the archive, imports
it into each selected node's containerd `k8s.io` namespace, verifies the exact
image and records the node names and UIDs. It does not publish an image.
The receipt is private and must not be writable by group or others; do not
hand-edit it. At installation and resume, the installer checks current node
identity and eligibility and executes the exact Garden image on each recorded
node with `imagePullPolicy: Never`. It rejects missing caches or replaced nodes
before proceeding. The stored archive checksum records staging provenance;
installation does not re-read the archive.

### Complete the configuration and install

Add these fields to the Garden configuration using the
resulting immutable digest (`$garden_image` for local staging) and the actual
client/ingress source networks:

```json
{
  "image": "registry.example.net/garden@sha256:REPLACE_WITH_64_HEX_DIGEST",
  "kubernetes_service_type": "LoadBalancer",
  "allowed_cidrs": ["192.0.2.0/24"]
}
```

These are additional fields in the same JSON document, not a second document.
`192.0.2.0/24` is a documentation network; replace it. Choose `ClusterIP` when
using an existing ingress or TCP proxy instead. That choice alone does not make
Garden reachable from another machine. Forward TLS without dropping end-to-end
certificate verification, and configure policy CIDRs for the source addresses
the cluster actually observes.

For the locally staged path, the block below adds all three fields to the
existing TLS configuration: the exact image reference from the receipt, the
Service type and the allowed source networks. Set `garden_stage_dir` to the
staging directory the previous block printed; it is a fresh `mktemp` path, so
it cannot be retyped from this guide. Give `garden_allowed_cidrs` as a
comma-separated list of the source networks the cluster observes.

```bash
garden_config="$HOME/garden-tls/garden.json"
garden_stage_dir='REPLACE_WITH_PRINTED_STAGING_DIRECTORY'
garden_service_type=ClusterIP
garden_allowed_cidrs='192.0.2.0/24'
case "$garden_stage_dir:$garden_allowed_cidrs" in
  *REPLACE_WITH_*|*192.0.2.0/24*)
    printf 'Set the printed staging directory and the real client source networks before running\n' >&2
    exit 2
    ;;
esac
test -s "$garden_stage_dir/kubernetes-receipt.json"
python3 - "$garden_config" "$garden_stage_dir/kubernetes-receipt.json" \
  "$garden_service_type" "$garden_allowed_cidrs" <<'PYCONFIG'
import json
import os
from pathlib import Path
import sys

config = Path(sys.argv[1])
value = json.loads(config.read_text())
value["image"] = json.loads(Path(sys.argv[2]).read_text())["image"]
value["kubernetes_service_type"] = sys.argv[3]
value["allowed_cidrs"] = [cidr.strip() for cidr in sys.argv[4].split(",") if cidr.strip()]
os.chmod(config, 0o600)
config.write_text(json.dumps(value, indent=2) + "\n")
PYCONFIG
```

Set the remaining site values, then choose **one** installation command below:

```sh
kube_context='YOUR_CONTEXT'
kube_namespace='YOUR_PREPARED_NAMESPACE'
kube_storage_class='YOUR_RWOP_STORAGE_CLASS'
kube_image='YOUR_CAIRN_IMAGE_WITH_SHA256_DIGEST'
# Local staging: kube_image="$cairn_image" from the guided guide's staging block.
case "$kube_context:$kube_namespace:$kube_storage_class:$kube_image" in
  *YOUR_*)
    printf 'Replace every Kubernetes value with a reviewed site value before running\n' >&2
    exit 2
    ;;
esac
```

For a registry-published Garden image:

```sh
./cairn-install --non-interactive --mode kubernetes --name team-k8s \
  --kube-context "$kube_context" --kube-namespace "$kube_namespace" \
  --kube-storage-class "$kube_storage_class" \
  --kube-image "$kube_image" \
  --garden-config "$HOME/garden-tls/garden.json"
```

For local staging, after setting the Kubernetes values above and completing
`garden.json`, run the full command with the receipt:

```sh
./cairn-install --non-interactive --mode kubernetes --name team-k8s \
  --kube-context "$kube_context" --kube-namespace "$kube_namespace" \
  --kube-storage-class "$kube_storage_class" \
  --kube-image "$kube_image" --kube-preloaded-image \
  --garden-config "$garden_config" \
  --kube-garden-receipt "$garden_stage_dir/kubernetes-receipt.json"
```

This example assumes Cairn was also staged using the linked Kubernetes guide,
whose Cairn preloaded path requires exactly one schedulable node. On a
multi-node cluster use a registry-accessible Cairn image; Garden can still use
its independently staged image and multi-node receipt.
Omit `--kube-preloaded-image` when Cairn itself comes from a registry. Add the
semantic and FalkorDB receipt arguments from that guide if semantic retrieval
is required; the Garden receipt does not replace them.

The `image` in `garden.json` must exactly match the receipt. This selects
`Never` for Garden independently of Cairn's pull policy. Resume reuses the
saved receipt when the argument is omitted and refuses a different supplied
receipt. If a recorded node loses its cache, restage the retained archive to
the same node identity, writing any new receipt to a fresh output path, then
resume. A recreated node has a different UID and requires a new installation;
do not modify the recorded state to bypass that check. Rollback and blitz do
not erase shared node image caches. An administrator may remove staged images
only after checking that no remaining workload needs them.

Garden runs in Cairn's Pod and diagnoses credentials over loopback. It has a
separate retained PVC, TLS Secret, configuration, Service and ingress policy.
Cairn starts first so enrolment can finish before the installer adds Garden.
The offline Cairn bootstrap holder never receives Garden storage or TLS keys.

Garden-enabled pods use `fsGroupChangePolicy: OnRootMismatch` to preserve strict
private file modes across restarts. CSI drivers that implement
`VOLUME_MOUNT_GROUP` override Kubernetes' permission handling; validate an actual
restart with that driver. The installer does not automatically repair altered
file permissions or rebind existing Garden data. See the [Kubernetes volume
permission policy](https://kubernetes.io/docs/tasks/configure-pod-container/security-context/#configure-volume-permission-and-ownership-change-policy-for-pods).

The installer needs namespace permission to manage these additional resources
and patch its owned StatefulSet; it does not provision cluster infrastructure.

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
The profile examples beside it remain for `garden doctor` below. Only native
installation supplies a host-side binary at `instance/garden/bin/garden` under the
named installation state directory. Docker and Kubernetes installations run
Garden in a container; install the adapter binary separately on the machine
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

These operations work on a verified native or Docker installation. Kubernetes
refuses them for now; for a Garden server against an existing Cairn, see the
[guided installation guide](guided-installation.md#install-garden-against-an-existing-cairn-server).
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

#### Upgrade a garden-server installation

> **Experimental.** Upgrading a garden-server installation has been tested
> against fakes only; it has not yet been run on a real host. Take your own
> backup of `/var/lib/garden` and `/etc/garden` first, and be ready to finish or
> roll back by hand. Until a real-host rehearsal is recorded, the hand procedure
> remains the reference.

The same commands work for `--mode garden-server`. Before Garden stops, the
installer rewrites `garden-server.sudoers` and asks `sudo -n -l` about every
command it will run; if any is not granted it refuses, and you install the new
snippet with `visudo` and run the command again. The release files (binaries,
deploy files, the install manifest and both units) move together; `garden.json`,
TLS files, `config.yaml`, the requires drop-in and the backup hook are kept.
During the change `/etc/garden/upgrade-in-progress` exists, so the backup hook
exits 1 and its alert fires instead of touching Garden; the upgrade refuses
while `garden-backup.service` is running. Both units are disabled while Garden
is stopped, so a reboot mid-change leaves Garden down rather than half
upgraded; run the command again to finish. The cold copy is taken and restored
by the Garden account itself (`sudo -u garden tar`), never by root, and lands
under `instance/garden-upgrades/` as for other modes. `--restore-data` moves the
current data to `/var/lib/garden/.garden/data.pre-restore`; a second restore is
refused until you move that away. A hook installed before v0.8.0 lacks the flag
check and is refused: upgrade that Garden by hand.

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
snapshot the newer data.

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
in the owned Garden configuration (`host.json`, or `/etc/garden/garden.json`
for garden-server, whose installed copy is also checked), it refuses with
`memory_cutover_required` before any work on Garden. With no unfinished
upgrade, Garden is still running and no journal is written. An unfinished
upgrade left by an installer without this check is refused at every phase,
and the message names the way back: `garden-upgrade --name team --rollback`,
with `--restore-data` once the new release has been started. Rollback is not
checked, and returns the earlier release with its unchanged configuration.
The new release may have changed Garden's data before its gateway refused the
configuration: on garden-server, for example, the daemon starts and opens its
store first. `--restore-data` brings back the cold copy taken before the
upgrade and sets the live data aside for recovery, as `data.pre-restore-<id>`
beside the data directory, or `/var/lib/garden/.garden/data.pre-restore` for
garden-server, as described above. Run
`garden-upgrade` from a checkout of this release or later, because older
installers lack the check.

Use the installer checkout an installation was made from for its ordinary
`resume`. On a verified native or Docker installation made before this
release, `resume` from this release's checkout reaches participant enrolment,
which calls `/memory/v2/diagnose` on a Cairn that serves only `/memory/v1`, and
fails there before it reaches the Garden configuration. On an installation
that was never verified, it stops Garden for the bootstrap before failing the
same way, and leaves Garden stopped.

For native and Docker installations made before this release, Cairn stays at
the release it was installed from, which serves only `/memory/v1`, and this
installer does not upgrade an existing installation. Keep Garden on a release before memory v2,
where `garden-upgrade` works as before, or create a new installation from this
release; the installer does not move Cairn's catalogue or Garden's data into
it. For garden-server, Cairn is a separate server, but the installer cannot
change the recorded `garden.json`, and editing it by hand makes `resume` and
later upgrades refuse the changed file. There is no supported in-place cutover
for an existing installation yet.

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

### Remove Garden only

```sh
./cairn-install garden-remove --name team --yes
./cairn-install garden-remove --name team --yes --delete-data
```

`garden-remove` revokes every participant's credential and grant, removes the
Garden runtime and verifies Cairn again; distributed participant tokens stop
working. Garden's data is kept unless `--delete-data` is given. Cairn and its
catalogue are untouched; `garden-add` can add Garden again later.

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
Resume can recreate the owned runtime against that retained data.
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
  capture under `instance/garden/` is missing, altered or does not match the
  enrolment receipt, so the participant's `agent.token` cannot be proved.

There is no in-place re-issue path. Recover by starting the Garden lifecycle
again with a corrected configuration:

```sh
./cairn-install rollback --name team --non-interactive
# Fix garden.json: a future expires_at, and the same endpoint/participants
# unless you intend a new deployment identity.
./cairn-install blitz --name team
./cairn-install --non-interactive --mode native --name team \
  --garden-config "$HOME/garden-tls/garden.json"
```

`blitz` deletes Garden history and inbox state along with Cairn's catalogue,
and the reinstall enrols fresh principals, credentials and grants. Distribute
the new participant bundles; the previous tokens and profiles stop working.

If an interrupted Kubernetes run reports that `pod/cairn-bootstrap` is still
terminating, wait for that Pod to disappear in the recorded context/namespace,
then rerun `resume`. The installer refuses to replace a still-terminating UID;
do not force-delete the holder or alter its ownership journal.

`blitz` is the destructive removal operation:

```sh
./cairn-install blitz --name team
```

It removes proved-owned Garden runtime resources and storage together with Cairn,
including the catalogue containing Garden's principals/grants. It does not remove
externally managed DNS, certificates, namespace or infrastructure. Interrupted
deletion retains its recovery journal; rerun the same command. A replaced unit,
container, PVC or Kubernetes object is not adopted or deleted merely because its
name matches.
