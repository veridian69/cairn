# Backup and restore

This runbook covers Cairn's application-consistent bundle, export to an
operator-selected sink, and replacement restore. `backup` and `restore` are
local CLI operations; there is no REST or MCP route for either.

Every section up to "Failure and rollback" describes the SQLite catalogue
(a configuration without a `store:` block). For a PostgreSQL catalogue, see
[PostgreSQL backup and restore](#postgresql-backup-and-restore) at the end:
its bundle, commands and recovery are different.

## Safety boundary

- A backup may run beside a serving instance. Restore must never do so.
- Restore retains the immutable `instance_id`; it is not clone, rebind or
  import. The configured ID and bundle ID must match.
- Restore targets an empty replacement volume. It never merges into existing
  data and refuses a non-empty directory (`lost+found` alone is tolerated).
- Quiescence across the original and replacement volumes is an operator rule.
  The data-directory lease cannot enforce it across PVCs or Compose volumes.
- Credentials and FalkorDB are excluded from the bundle. Supply credentials
  separately and rebuild the derived index after restore.
- Keep the quiesced original volume intact until the replacement has passed
  verification and authenticated scoped reads. It is the rollback point.

The disposable kind tier and the `reference` vanilla-Kubernetes target exercised
the replacement sequence. The Compose production suite exercised its own
round trip. None of that is OpenShift target evidence.

## What a backup contains

`cairn backup --config <path> --output <directory>` creates a new directory:

```text
cairn-backup-<instance_id>-<UTC-timestamp>/
├── catalogue.sqlite3
├── attic.sqlite3       # only when Attic is enabled and has created it
└── manifest.json
```

The manifest is `cairn.backup/v1` and records the instance identity, creation
time, catalogue schema version, declared audit boundary, and byte count and
SHA-256 for each member. Treat the directory as one indivisible bundle; the
manifest, not an archive wrapper or CSI snapshot, is its byte-integrity boundary.

Backup success and matching member hashes confirm capture and byte integrity;
they do not establish semantic catalogue validity. A barrier-consistent backup
may preserve corrupt history for diagnosis. Run `cairn verify --config <path>`
on a quiesced catalogue, or follow the verified replacement-restore procedure
below, before admitting recovered data. Offline verification and restore refuse
semantically invalid proposal history even when the bundle's member hashes match.

The command prints JSON containing `bundle`, `barrier_ms` and member digests.
Capture that JSON. Do not reconstruct the generated directory name.

## Barrier trade-off

The backup takes a `BEGIN IMMEDIATE` mutation barrier, reads the audit boundary
and copies the catalogue then Attic through SQLite's online backup API. While
the barrier is held no mutation can commit. A writer which outlasts the
5,000 ms busy timeout receives the typed retryable `dependency_unavailable`
failure.

That bounded mutation unavailability is deliberate: it buys one declared
audit instant across the bundle. Removing the barrier would produce members
from different instants and an audit boundary which never existed. The
barrier is held while the catalogue and the Attic are copied to the output,
so it lasts longer as either grows and as writes to the output slow; a test
run does not predict a grown production instance.
Monitor each backup's emitted `barrier_ms` and mutation retry rate.

## Backup

### Native systemd user service

The [persistent native installation](native-installation.md) uses these fixed
paths:

```text
~/.config/cairn/config.yaml
~/.local/share/cairn/data/
~/.local/share/cairn/credentials/local-operator.token
~/.local/share/cairn/backups/
```

Its authoritative state is the catalogue plus the Attic database in `data`.
The runtime environment is rebuildable. The base procedure leaves semantic
retrieval disabled; its supported optional extension runs FalkorDB separately.
That index remains rebuildable and is not in the Cairn bundle.

A backup may run while the service is active. The following creates an
owner-only recovery directory, validates the completed bundle, and copies the
stable configuration and one-time plaintext token beside it. Those two copies
are recovery material, not bundle members:

```sh
set -eu
umask 077

runtime_dir="$HOME/.local/share/cairn/runtime"
config_file="$HOME/.config/cairn/config.yaml"
credential_file="$HOME/.local/share/cairn/credentials/local-operator.token"
backup_root="$HOME/.local/share/cairn/backups"

test -x "$runtime_dir/bin/cairn"
test -f "$config_file"
test -f "$credential_file"
case "$(stat -c '%a' "$credential_file")" in
  400|600) ;;
  *) printf 'Credential must be owner-only (0400 or 0600)\n' >&2; exit 1 ;;
esac
recovery_dir="$(mktemp -d "$backup_root/recovery.XXXXXXXX")"
chmod 0700 "$recovery_dir"

backup_json="$(
  "$runtime_dir/bin/cairn" backup --config "$config_file" \
    --output "$recovery_dir"
)"
printf '%s\n' "$backup_json" | jq .
printf '%s\n' "$backup_json" |
  jq -e '.status == "ok" and .operation == "backup"' >/dev/null
printf '%s\n' "$backup_json" >"$recovery_dir/backup-result.json"
chmod 0600 "$recovery_dir/backup-result.json"

bundle="$(printf '%s\n' "$backup_json" | jq -er '.bundle')"
case "$bundle" in
  "$recovery_dir"/*) ;;
  *) printf 'Unexpected bundle location: %s\n' "$bundle" >&2; exit 1 ;;
esac
manifest="$bundle/manifest.json"
jq -e '.schema_version == "cairn.backup/v1" and
       (.instance_id | type == "string") and
       (.members | type == "array" and length > 0)' "$manifest" >/dev/null

verified=0
while IFS="$(printf '\t')" read -r member bytes digest; do
  case "$member" in
    catalogue.sqlite3|attic.sqlite3) ;;
    *) printf 'Unexpected bundle member: %s\n' "$member" >&2; exit 1 ;;
  esac
  member_path="$bundle/$member"
  test -f "$member_path"
  test "$(wc -c <"$member_path" | tr -d ' ')" = "$bytes"
  test "$(sha256sum "$member_path" | awk '{print $1}')" = "$digest"
  verified=$((verified + 1))
done <<EOF
$(jq -r '.members[] | [.name, (.bytes | tostring), .sha256] | @tsv' "$manifest")
EOF
test "$verified" -eq "$(jq '.members | length' "$manifest")"
sha256sum "$manifest" >"$recovery_dir/manifest.sha256"

install -m 0600 "$config_file" "$recovery_dir/config.yaml"
install -m 0600 "$credential_file" \
  "$recovery_dir/local-operator.token"
for adapter_credential in falkordb-password openai-api-key; do
  adapter_path="$HOME/.local/share/cairn/credentials/$adapter_credential"
  if [ -f "$adapter_path" ]; then
    install -m 0600 "$adapter_path" "$recovery_dir/$adapter_credential"
  fi
done
printf 'Recovery directory: %s\n' "$recovery_dir"
```

The final path is the unit to export. Transfer the whole recovery directory to
an approved encrypted, access-controlled backup sink. Record its location,
manifest digest, Cairn revision, `instance_id` and `barrier_ms`, then perform a
restore rehearsal under the retention policy. The plaintext token makes this
directory secret; do not commit it, put it in ordinary object storage, or copy
it into command output. A site may instead retain the token in its existing
secret manager and omit the adjacent token copy after proving that independent
recovery path.

### Kubernetes or OpenShift shape

The bundle starts on the Cairn PVC because that is where the local command can
write it. Export the completed directory immediately to the organisation's
encrypted, access-controlled backup sink; a CSI snapshot may supplement this
bundle but never replace it.

```sh
namespace=cairn-example

backup_json="$(
  kubectl exec -n "$namespace" pod/cairn-0 -c cairn -- \
    cairn backup --config /etc/cairn/config.yaml \
      --output /var/lib/cairn/backups
)"
printf '%s\n' "$backup_json" | jq .
bundle="$(printf '%s\n' "$backup_json" | jq -r '.bundle')"
test "$bundle" != null

sink_stage="$(mktemp -d)"
kubectl cp -n "$namespace" -c cairn \
  "cairn-0:$bundle" "$sink_stage/bundle"
manifest="$sink_stage/bundle/manifest.json"
jq -e '.schema_version == "cairn.backup/v1" and
       (.members | type == "array" and length > 0)' "$manifest" >/dev/null

verified=0
while IFS=$'\t' read -r member bytes digest; do
  case "$member" in
    catalogue.sqlite3|attic.sqlite3) ;;
    *) printf 'unexpected bundle member: %s\n' "$member" >&2; exit 1 ;;
  esac
  member_path="$sink_stage/bundle/$member"
  test -f "$member_path"
  test "$(wc -c <"$member_path" | tr -d ' ')" = "$bytes"
  test "$(sha256sum "$member_path" | awk '{print $1}')" = "$digest"
  verified=$((verified + 1))
done < <(jq -r '.members[] | [.name, (.bytes | tostring), .sha256] | @tsv' \
  "$manifest")
test "$verified" -eq "$(jq '.members | length' "$manifest")"
sha256sum "$manifest"
```

Use `oc` in place of `kubectl` on an OpenShift target. The procedure is a
command contract, not evidence that it has run there.

Transfer `$sink_stage/bundle` as a directory to the chosen sink using its
approved encryption, retention and immutability controls. Record the Cairn
revision, target, namespace, emitted `instance_id`, `barrier_ms`, bundle
location and manifest digest in the operator's backup record. Remove the PVC
copy only after the sink copy and a restore rehearsal have been verified under
the organisation's policy.

### Docker Compose

Use the canonical
[Compose backup procedure](../../deploy/compose/README.md#backup-and-restore).
It creates a host `backups/` directory owned by container UID 65532, mounts it
at `/backups`, and runs the same CLI command while Cairn serves. Export the
generated bundle directory to the selected sink and record the same metadata.

Do not run `docker compose down -v`; `-v` deletes the named data volume and is
not a backup command. A copy of the SQLite file made with `cp`, `tar` or a
volume snapshot alone is not an application-consistent Cairn bundle.

## Restore into a replacement

The sequence is invariant across targets:

1. Obtain the complete bundle from the sink and inspect its `manifest.json`.
   The configured replacement must use the same `instance_id`.
2. Quiesce the original and wait for complete termination. Do not allow any
   Route, Ingress, Service selector, reverse proxy or Compose publication to
   point to a replacement yet.
3. Create a fresh empty Cairn data volume. When retrieval is enabled, use a
   fresh FalkorDB volume or the native procedure's complete clear-and-rebuild
   of that derived index. Keep the original authoritative volume retained and
   untouched.
4. Start a non-serving recovery container or Pod with the reviewed Cairn
   image, replacement config, credentials, empty data volume and bundle
   staging volume. It must not expose the Cairn Service port.
5. Copy the bundle into the staging volume and run:

   ```sh
   cairn restore --config /etc/cairn/config.yaml \
     --bundle /backup/bundle
   ```

6. Require exit 0 and JSON `status: ok`. The command validates the manifest,
   identity, member sizes and digests; installs the members; runs catalogue,
   migration, audit, reconciliation and optional Attic integrity checks; and
   reports the verified audit boundary. If semantic verification refuses the
   catalogue, restore retains the installed bytes for diagnosis. Those files
   are not successful restore admission; keep the replacement out of service.
7. If retrieval is enabled, start the fresh FalkorDB only, then run in the
   still non-serving recovery container:

   ```sh
   cairn rebuild-index --config /etc/cairn/config.yaml
   ```

   Require exit 0 and JSON `status: ok`. A `partial` result exits 4 and is not
   an accepted rebuild.
8. Stop and remove the recovery container or Pod. Start one replacement Cairn
   server against the restored volume. Wait for readiness, then verify the
   expected instance identity, catalogue integrity and authenticated scoped
   REST and MCP reads for known pre-backup data.
9. Move traffic only after those checks pass. Retain the quiesced original
   until the operator explicitly accepts the replacement.

### Native systemd user service

This recipe restores the native installation for the same Linux user and fixed
home-directory layout. `recovery_dir` is the complete directory retrieved from
the protected sink. `known_mutation_id` is the mutation UUID recorded from a
successful ingest before the backup; checking it distinguishes recovery of
known application data from mere process health. Replace both assignment
values before running the block. Run all restore blocks in the same
shell; later blocks reuse the validated paths and identities established by
the first.

First validate the recovery material, stop the service and preserve any current
data directory as the rollback point:

```sh
set -eu
umask 077

recovery_dir=/absolute/path/to/recovery.XXXXXXXX
known_mutation_id=00000000-0000-4000-8000-000000000000
runtime_dir="$HOME/.local/share/cairn/runtime"
state_dir="$HOME/.local/share/cairn"
config_file="$HOME/.config/cairn/config.yaml"
credential_file="$HOME/.local/share/cairn/credentials/local-operator.token"
data_dir="$HOME/.local/share/cairn/data"

test -d "$recovery_dir"
test "$known_mutation_id" != 00000000-0000-4000-8000-000000000000
test -f "$recovery_dir/config.yaml"
test -f "$recovery_dir/local-operator.token"
test "$(stat -c '%a' "$recovery_dir/local-operator.token")" = 600

bundle_count="$(find "$recovery_dir" -mindepth 1 -maxdepth 1 -type d \
  -name 'cairn-backup-*' -printf '.\n' | wc -l)"
test "$bundle_count" -eq 1
bundle="$(find "$recovery_dir" -mindepth 1 -maxdepth 1 -type d \
  -name 'cairn-backup-*' -print -quit)"
expected_instance="$(jq -er '.instance_id' "$bundle/manifest.json")"
snapshot_instance="$(awk '$1 == "instance_id:" {print $2}' \
  "$recovery_dir/config.yaml")"
test "$snapshot_instance" = "$expected_instance"

systemctl --user stop cairn.service
! systemctl --user is-active --quiet cairn.service

rollback_stamp="$(date -u +%Y%m%dT%H%M%SZ)"
rollback_material_dir="$state_dir/recovery-rollback.$rollback_stamp"
install -d -m 0700 "$rollback_material_dir"
if [ -f "$config_file" ]; then
  install -m 0600 "$config_file" "$rollback_material_dir/config.yaml"
fi
for credential_name in local-operator.token falkordb-password openai-api-key; do
  current_credential="$(dirname "$credential_file")/$credential_name"
  if [ -f "$current_credential" ]; then
    install -m 0600 "$current_credential" \
      "$rollback_material_dir/$credential_name"
  fi
done
install -d -m 0700 "$(dirname "$config_file")" "$(dirname "$credential_file")"
install -m 0600 "$recovery_dir/config.yaml" "$config_file"
install -m 0600 "$recovery_dir/local-operator.token" "$credential_file"
for adapter_credential in falkordb-password openai-api-key; do
  if [ -f "$recovery_dir/$adapter_credential" ]; then
    install -m 0600 "$recovery_dir/$adapter_credential" \
      "$(dirname "$credential_file")/$adapter_credential"
  fi
done
"$runtime_dir/bin/cairn" check-config --config "$config_file" |
  jq -e --arg expected "$expected_instance" \
    '.status == "ok" and .instance_id == $expected'

rollback_dir=
if [ -e "$data_dir" ]; then
  rollback_dir="$state_dir/data.rollback.$rollback_stamp"
  test ! -e "$rollback_dir"
  mv -- "$data_dir" "$rollback_dir"
fi
install -d -m 0700 "$data_dir"
printf 'Rollback directory: %s\n' "${rollback_dir:-none}"
printf 'Rollback configuration and credential: %s\n' "$rollback_material_dir"
```

The service is now stopped and the restore target is empty. Keep
`rollback_dir` untouched. Restore and perform offline verification:

```sh
set -eu

restore_json="$(
  "$runtime_dir/bin/cairn" restore --config "$config_file" --bundle "$bundle"
)"
printf '%s\n' "$restore_json" | jq .
printf '%s\n' "$restore_json" |
  jq -e --arg expected "$expected_instance" \
    '.status == "ok" and .operation == "restore" and
     .instance_id == $expected' >/dev/null

verify_json="$("$runtime_dir/bin/cairn" verify --config "$config_file")"
printf '%s\n' "$verify_json" | jq .
printf '%s\n' "$verify_json" |
  jq -e --arg expected "$expected_instance" \
    '.status == "ok" and .operation == "verify" and
     .instance_id == $expected' >/dev/null
```

If either command fails, do not start the candidate. Preserve the failed data
directory and command output for diagnosis. The [failure and rollback](#failure-and-rollback)
rules apply; when the error says `delete_data_directory_and_retry`, it means
this new target only, never the retained rollback directory.

If `graphiti.enabled` is true, the derived index must match the restored
catalogue before Cairn serves. If the named index container and volumes were
also lost, recreate only FalkorDB using the volume-init and start blocks in the
[native semantic procedure](native-installation.md#optional-semantic-retrieval)
with the recovered `falkordb-password`; do not generate replacement
credentials. Then run this complete clear-and-rebuild while Cairn remains
stopped:

```sh
graphiti_enabled="$(
  "$runtime_dir/bin/python" - "$config_file" <<'PY'
from pathlib import Path
import sys
import yaml

document = yaml.safe_load(Path(sys.argv[1]).read_text(encoding="utf-8"))
print("true" if document["graphiti"]["enabled"] is True else "false")
PY
)"
if [ "$graphiti_enabled" = true ]; then
  host_uid="$(id -u)"
  index_name="cairn-native-$host_uid-falkordb"
  if [ "$(docker inspect -f '{{.State.Running}}' "$index_name")" != true ]; then
    docker start "$index_name" >/dev/null
  fi
  attempt=0
  until docker exec "$index_name" sh -c \
    '{ sed -n "s/^requirepass /AUTH /p" /etc/falkordb/cairn.conf; echo PING; } | redis-cli -h 127.0.0.1 -p 6379' |
    grep -q '^PONG$'
  do
    attempt=$((attempt + 1))
    test "$attempt" -lt 60
    sleep 2
  done
  rebuild_json="$(
    "$runtime_dir/bin/cairn" rebuild-index --config "$config_file"
  )"
  printf '%s\n' "$rebuild_json" | jq .
  printf '%s\n' "$rebuild_json" |
    jq -e '.status == "ok" and .failed == 0 and .unreadable == 0' >/dev/null
fi
```

`rebuild-index` clears the whole FalkorDB index before projecting the restored
catalogue. A failure or `partial` result leaves Cairn stopped. The original
catalogue remains at `rollback_dir`; returning to it also requires rebuilding
the derived index before that original serves.

Start the restored service and verify health, identity, the retained credential
and the known pre-backup mutation through an authenticated audit read:

```sh
set -eu
umask 077

systemctl --user start cairn.service
attempt=0
until curl --disable --silent --show-error --fail \
  --noproxy '*' --proto '=http' --max-redirs 0 --max-time 2 \
  http://127.0.0.1:8000/health/ready |
  jq -e '.status == "ready"' >/dev/null 2>&1
do
  attempt=$((attempt + 1))
  test "$attempt" -lt 60
  sleep 1
done

curl_config="$(mktemp)"
audit_request="$(mktemp)"
audit_response="$(mktemp)"
trap 'rm -f "$curl_config" "$audit_request" "$audit_response"' EXIT HUP INT TERM
{
  printf 'header = "Authorization: Bearer '
  tr -d '\r\n' <"$credential_file"
  printf '"\n'
} >"$curl_config"
chmod 0600 "$curl_config"

curl --disable --silent --show-error --fail-with-body \
  --noproxy '*' --proto '=http' --max-redirs 0 --max-time 5 \
  --config "$curl_config" \
  http://127.0.0.1:8000/v1/instance |
  jq -e --arg expected "$expected_instance" '.instance_id == $expected'

audit_after=0
audit_page=0
mutation_found=0
while [ "$audit_page" -lt 100 ]; do
  audit_page=$((audit_page + 1))
  jq -n --argjson after "$audit_after" \
    '{realm_id: "local", scope_prefix: [], after_sequence: $after, limit: 500}' \
    >"$audit_request"
  curl --disable --silent --show-error --fail-with-body \
    --noproxy '*' --proto '=http' --max-redirs 0 --max-time 5 \
    --request POST --config "$curl_config" \
    --header 'Content-Type: application/json' \
    --data-binary "@$audit_request" \
    --output "$audit_response" \
    http://127.0.0.1:8000/v1/read-audit-events
  if jq -e --arg mutation_id "$known_mutation_id" \
    '.events | any(.mutation_id == $mutation_id)' "$audit_response" >/dev/null
  then
    mutation_found=1
    break
  fi
  next_after="$(jq -er '.next_after_sequence // empty' "$audit_response")" || break
  test "$next_after" -gt "$audit_after"
  audit_after="$next_after"
done
test "$mutation_found" -eq 1
printf 'Recovered mutation found after %s audit page(s).\n' "$audit_page"
```

The final `true` proves that the restored catalogue contains the named
pre-backup mutation and the retained credential can read its audit scope. It
does not prove semantic retrieval, every fact, production readiness or the
external sink's future availability. Complete any additional known-data reads
required by the recovery objective before accepting the restored directory.

The rebuild block above is mandatory when Graphiti is enabled. When it is
disabled, the audit check proves restored custody without claiming semantic
search. The [Compose recovery procedure](#docker-compose-mechanics) remains the
full-container alternative.

After acceptance, retain or remove `rollback_dir` and `rollback_material_dir`
according to the site's retention and incident policy. Both may contain
sensitive data.

If validation fails and `rollback_dir` exists, return to the original without
overwriting either copy:

```sh
set -eu

systemctl --user stop cairn.service
! systemctl --user is-active --quiet cairn.service
failed_dir="$state_dir/data.failed.$(date -u +%Y%m%dT%H%M%SZ)"
test ! -e "$failed_dir"
mv -- "$data_dir" "$failed_dir"
mv -- "$rollback_dir" "$data_dir"
if [ -f "$rollback_material_dir/config.yaml" ]; then
  install -m 0600 "$rollback_material_dir/config.yaml" "$config_file"
fi
for credential_name in local-operator.token falkordb-password openai-api-key; do
  if [ -f "$rollback_material_dir/$credential_name" ]; then
    install -m 0600 "$rollback_material_dir/$credential_name" \
      "$(dirname "$credential_file")/$credential_name"
  fi
done
graphiti_enabled="$(
  "$runtime_dir/bin/python" - "$config_file" <<'PY'
from pathlib import Path
import sys
import yaml

document = yaml.safe_load(Path(sys.argv[1]).read_text(encoding="utf-8"))
print("true" if document["graphiti"]["enabled"] is True else "false")
PY
)"
if [ "$graphiti_enabled" = true ]; then
  rebuild_json="$(
    "$runtime_dir/bin/cairn" rebuild-index --config "$config_file"
  )"
  printf '%s\n' "$rebuild_json" |
    jq -e '.status == "ok" and .failed == 0 and .unreadable == 0' >/dev/null
fi
systemctl --user start cairn.service
attempt=0
until curl --disable --silent --show-error --fail \
  --noproxy '*' --proto '=http' --max-redirs 0 --max-time 2 \
  http://127.0.0.1:8000/health/ready |
  jq -e '.status == "ready"' >/dev/null 2>&1
do
  attempt=$((attempt + 1))
  test "$attempt" -lt 60
  sleep 1
done
printf 'Failed restored candidate retained at: %s\n' "$failed_dir"
```

Repeat the authenticated identity and known-data checks against the original.
Do not overwrite either data directory in place.

### Kubernetes or OpenShift mechanics

The following mechanics are portable. Replace every `REPLACE_*` value from the
reviewed site render. In particular, use its image digest, CSI storage class,
namespace, instance label and any target-specific Pod security additions.
`ReadWriteOncePod` is supported only by CSI volumes. Do not copy a
vanilla-Kubernetes UID or `fsGroup` into OpenShift; its SCC assigns identity.

First quiesce the original and wait for its Pods to disappear. Stop FalkorDB
too when retrieval is enabled, so the old and rebuilt indexes cannot overlap:

```sh
namespace=cairn-example
kubectl scale -n "$namespace" statefulset/cairn --replicas=0
kubectl wait -n "$namespace" --for=delete pod/cairn-0 --timeout=120s
kubectl scale -n "$namespace" statefulset/falkordb --replicas=0  # retrieval only
kubectl wait -n "$namespace" --for=delete pod/falkordb-0 --timeout=120s  # retrieval only
```

Keep the stable Service off the candidate until verification. This extra
selector intentionally matches neither the stopped original nor the candidate:

```sh
kubectl patch -n "$namespace" service/cairn --type=merge \
  -p '{"spec":{"selector":{"cairn.example.invalid/recovery":"original"}}}'
test -z "$(kubectl get -n "$namespace" endpoints/cairn \
  -o jsonpath='{.subsets[*].addresses[*].ip}')"
```

Copy the original configuration, retaining its `instance_id`. For retrieval,
change only `graphiti.host` to `falkordb-candidate`. Apply the result as a new
ConfigMap and review the diff against the original:

```sh
candidate_config="$(mktemp)"
kubectl get -n "$namespace" configmap/cairn-config \
  -o jsonpath='{.data.config\.yaml}' > "$candidate_config"
$EDITOR "$candidate_config"  # retrieval only: graphiti.host: falkordb-candidate
diff -u <(kubectl get -n "$namespace" configmap/cairn-config \
  -o jsonpath='{.data.config\.yaml}') "$candidate_config" || true
kubectl create configmap cairn-candidate-config -n "$namespace" \
  --from-file="config.yaml=$candidate_config" --dry-run=client -o yaml |
  kubectl apply -f -
```

Save this as `cairn-recovery.yaml`, replace its site values and merge the
target-specific Pod `securityContext` additions from the site render into both
Pod specs. It creates the fresh CSI claim and a non-serving recovery Pod; the
Pod has no Service and therefore cannot receive application traffic. When
retrieval is enabled, also copy the site's accepted non-secret `HTTPS_PROXY`
value into the marked placeholder so `rebuild-index` can reach its provider
through the site's egress path under default-deny. Omit the entire `env` block
when retrieval is disabled:

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: cairn-candidate-data
  namespace: REPLACE_WITH_INSTANCE_NAMESPACE
spec:
  accessModes:
    - ReadWriteOncePod
  volumeMode: Filesystem
  storageClassName: REPLACE_WITH_CSI_STORAGE_CLASS
  resources:
    requests:
      storage: REPLACE_WITH_CAIRN_CAPACITY
---
apiVersion: v1
kind: Pod
metadata:
  name: cairn-restore
  namespace: REPLACE_WITH_INSTANCE_NAMESPACE
  labels:
    app.kubernetes.io/name: cairn
    app.kubernetes.io/instance: REPLACE_WITH_INSTANCE_NAME
    cairn.example.invalid/recovery: candidate
spec:
  restartPolicy: Never
  serviceAccountName: cairn
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: recovery
      image: REPLACE_WITH_REVIEWED_CAIRN_IMAGE
      command:
        - python
      args:
        - -c
        - "import time; time.sleep(86400)"
      # Retrieval only: copy the exact non-secret value from the accepted site
      # render. Omit this env block when retrieval is disabled.
      env:
        - name: HTTPS_PROXY
          value: REPLACE_WITH_SITE_EGRESS_PROXY_URL
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop:
            - ALL
      volumeMounts:
        - name: data
          mountPath: /var/lib/cairn
        - name: bundle
          mountPath: /backup
        - name: config
          mountPath: /etc/cairn
          readOnly: true
        - name: credentials
          mountPath: /var/run/secrets/cairn
          readOnly: true
        - name: tmp
          mountPath: /tmp
  volumes:
    - name: data
      persistentVolumeClaim:
        claimName: cairn-candidate-data
    - name: bundle
      emptyDir: {}
    - name: config
      configMap:
        name: cairn-candidate-config
    - name: credentials
      secret:
        secretName: cairn-credentials
        optional: true
        defaultMode: 0440
    - name: tmp
      emptyDir:
        medium: Memory
        sizeLimit: 256Mi
```

Apply it and prove the claim is empty before copying anything:

```sh
kubectl apply --dry-run=server -f cairn-recovery.yaml
kubectl apply -f cairn-recovery.yaml
kubectl wait -n "$namespace" --for=condition=Ready \
  pod/cairn-restore --timeout=180s
kubectl exec -n "$namespace" pod/cairn-restore -c recovery -- python -c \
  "import os,sys; sys.exit(0 if set(os.listdir('/var/lib/cairn')) <= {'lost+found'} else 1)"
```

When retrieval is enabled, build a fresh index from the pinned FalkorDB
component rather than hand-copying a target workload. Save this
`kustomization.yaml` in an operator-owned `recovery-index/` directory. Point
`components` at the pinned, vendored Cairn source, replace the site values and
add the same target-specific FalkorDB security patch used by the site's
production overlay. The suffix creates a distinct Service, StatefulSet and
fresh `data-falkordb-candidate-0` claim. The explicit patches below replace
only existing instance-label values and add the recovery discriminator only to
the candidate's labels and intended internal selector relationships. Do not
substitute a broad `labels` transformation with `includeSelectors: true`; see
[the instance-label render checks](deployment.md#customise-instance-labels-without-changing-external-destinations).
External DNS/gateway peers and their namespace selectors must remain unchanged:

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: REPLACE_WITH_INSTANCE_NAMESPACE
components:
  - REPLACE_WITH_PINNED_CAIRN_SOURCE/deploy/kustomize/components/falkordb
nameSuffix: -candidate
patches:
  - target:
      kind: Service
      name: falkordb
    patch: |-
      - {op: test, path: /metadata/labels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /metadata/labels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /metadata/labels/cairn.example.invalid~1recovery, value: candidate}
      - {op: test, path: /spec/selector/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /spec/selector/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /spec/selector/cairn.example.invalid~1recovery, value: candidate}
  - target:
      kind: StatefulSet
      name: falkordb
    patch: |-
      - {op: test, path: /metadata/labels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /metadata/labels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /metadata/labels/cairn.example.invalid~1recovery, value: candidate}
      - {op: test, path: /spec/selector/matchLabels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /spec/selector/matchLabels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /spec/selector/matchLabels/cairn.example.invalid~1recovery, value: candidate}
      - {op: test, path: /spec/template/metadata/labels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /spec/template/metadata/labels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /spec/template/metadata/labels/cairn.example.invalid~1recovery, value: candidate}
      - {op: test, path: /spec/volumeClaimTemplates/0/metadata/labels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /spec/volumeClaimTemplates/0/metadata/labels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /spec/volumeClaimTemplates/0/metadata/labels/cairn.example.invalid~1recovery, value: candidate}
  - target:
      kind: NetworkPolicy
      name: cairn-allow-index-egress
    patch: |-
      - {op: test, path: /metadata/labels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /metadata/labels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /metadata/labels/cairn.example.invalid~1recovery, value: candidate}
      - {op: test, path: /spec/egress/0/to/0/podSelector/matchLabels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /spec/egress/0/to/0/podSelector/matchLabels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /spec/egress/0/to/0/podSelector/matchLabels/cairn.example.invalid~1recovery, value: candidate}
      - {op: test, path: /spec/podSelector/matchLabels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /spec/podSelector/matchLabels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /spec/podSelector/matchLabels/cairn.example.invalid~1recovery, value: candidate}
  - target:
      kind: NetworkPolicy
      name: falkordb-allow-cairn-ingress
    patch: |-
      - {op: test, path: /metadata/labels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /metadata/labels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /metadata/labels/cairn.example.invalid~1recovery, value: candidate}
      - {op: test, path: /spec/ingress/0/from/0/podSelector/matchLabels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /spec/ingress/0/from/0/podSelector/matchLabels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /spec/ingress/0/from/0/podSelector/matchLabels/cairn.example.invalid~1recovery, value: candidate}
      - {op: test, path: /spec/podSelector/matchLabels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /spec/podSelector/matchLabels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /spec/podSelector/matchLabels/cairn.example.invalid~1recovery, value: candidate}
  - target:
      kind: NetworkPolicy
      name: falkordb-default-deny
    patch: |-
      - {op: test, path: /metadata/labels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /metadata/labels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /metadata/labels/cairn.example.invalid~1recovery, value: candidate}
      - {op: test, path: /spec/podSelector/matchLabels/app.kubernetes.io~1instance, value: cairn}
      - {op: replace, path: /spec/podSelector/matchLabels/app.kubernetes.io~1instance, value: REPLACE_WITH_INSTANCE_NAME}
      - {op: add, path: /spec/podSelector/matchLabels/cairn.example.invalid~1recovery, value: candidate}
  - target:
      kind: StatefulSet
      name: falkordb
    patch: |-
      - op: add
        path: /spec/volumeClaimTemplates/0/spec/storageClassName
        value: REPLACE_WITH_CSI_STORAGE_CLASS
      - op: replace
        path: /spec/volumeClaimTemplates/0/spec/resources/requests/storage
        value: REPLACE_WITH_FALKORDB_CAPACITY
```

The portable component deliberately fixes no UID. A vanilla-Kubernetes site
must add its already validated `runAsUser`, `runAsGroup`, `fsGroup` and
`fsGroupChangePolicy` patch; OpenShift must retain its SCC-assigned identity.
Render, server-dry-run, apply and wait:

```sh
kubectl kustomize recovery-index > falkordb-candidate.yaml
kubectl apply --dry-run=server -n "$namespace" -f falkordb-candidate.yaml
kubectl apply -n "$namespace" -f falkordb-candidate.yaml
kubectl rollout status -n "$namespace" \
  statefulset/falkordb-candidate --timeout=420s
```

Now copy the sink bundle, restore and verify. Compare the command's verified
audit boundary with the manifest before proceeding:

```sh
sink_bundle=/path/to/cairn-backup-instance-timestamp
kubectl cp -n "$namespace" -c recovery \
  "$sink_bundle" cairn-restore:/backup/bundle

restore_log="$(kubectl exec -n "$namespace" pod/cairn-restore -c recovery -- \
  cairn restore --config /etc/cairn/config.yaml --bundle /backup/bundle)"
restore_json="$(printf '%s\n' "$restore_log" |
  jq -Rrc 'fromjson? | select(.operation == "restore")' | tail -n 1)"
jq -e '.status == "ok"' <<<"$restore_json"
test "$(jq -c '.audit_boundary' <<<"$restore_json")" = \
  "$(jq -c '.audit_boundary' "$sink_bundle/manifest.json")"

verify_log="$(kubectl exec -n "$namespace" pod/cairn-restore -c recovery -- \
  cairn verify --config /etc/cairn/config.yaml)"
verify_json="$(printf '%s\n' "$verify_log" |
  jq -Rrc 'fromjson? | select(.operation == "verify")' | tail -n 1)"
jq -e '.status == "ok"' <<<"$verify_json"
```

For retrieval, rebuild against the fresh candidate FalkorDB and require a
complete result:

```sh
rebuild_log="$(kubectl exec -n "$namespace" pod/cairn-restore -c recovery -- \
  cairn rebuild-index --config /etc/cairn/config.yaml)"
rebuild_json="$(printf '%s\n' "$rebuild_log" |
  jq -Rrc 'fromjson? | select(.projected != null)' | tail -n 1)"
jq -e '.status == "ok" and .failed == 0 and .unreadable == 0' \
  <<<"$rebuild_json"
```

Delete the recovery Pod before starting the candidate server; the PVC permits
one Pod only:

```sh
kubectl delete -n "$namespace" pod/cairn-restore --wait=true
```

Save the following as `cairn-candidate.yaml` and replace its site values. Copy
the original site render's non-secret provider proxy setting when retrieval is
enabled, and merge the same target-specific Pod security additions used by the
site's accepted Cairn StatefulSet. This is a one-replica StatefulSet using the
fresh restored claim, plus a separate pre-cutover Service:

```yaml
apiVersion: v1
kind: Service
metadata:
  name: cairn-candidate
  namespace: REPLACE_WITH_INSTANCE_NAMESPACE
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: cairn
    app.kubernetes.io/instance: REPLACE_WITH_INSTANCE_NAME
    cairn.example.invalid/recovery: candidate
  ports:
    - name: http
      port: 8000
      targetPort: http
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: cairn-candidate
  namespace: REPLACE_WITH_INSTANCE_NAMESPACE
spec:
  replicas: 1
  serviceName: cairn-candidate
  selector:
    matchLabels:
      app.kubernetes.io/name: cairn
      app.kubernetes.io/instance: REPLACE_WITH_INSTANCE_NAME
      cairn.example.invalid/recovery: candidate
  template:
    metadata:
      labels:
        app.kubernetes.io/name: cairn
        app.kubernetes.io/instance: REPLACE_WITH_INSTANCE_NAME
        cairn.example.invalid/recovery: candidate
    spec:
      serviceAccountName: cairn
      automountServiceAccountToken: false
      terminationGracePeriodSeconds: 60
      securityContext:
        runAsNonRoot: true
        seccompProfile:
          type: RuntimeDefault
      initContainers:
        - name: migrate
          image: REPLACE_WITH_REVIEWED_CAIRN_IMAGE
          args:
            - migrate
            - --config
            - /etc/cairn/config.yaml
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop:
                - ALL
          volumeMounts:
            - name: data
              mountPath: /var/lib/cairn
            - name: config
              mountPath: /etc/cairn
              readOnly: true
            - name: tmp
              mountPath: /tmp
      containers:
        - name: cairn
          image: REPLACE_WITH_REVIEWED_CAIRN_IMAGE
          args:
            - serve
            - --config
            - /etc/cairn/config.yaml
          ports:
            - name: http
              containerPort: 8000
          startupProbe:
            httpGet:
              path: /health/startup
              port: http
            periodSeconds: 5
            failureThreshold: 60
          readinessProbe:
            httpGet:
              path: /health/ready
              port: http
            periodSeconds: 10
          livenessProbe:
            httpGet:
              path: /health/live
              port: http
            periodSeconds: 20
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop:
                - ALL
          volumeMounts:
            - name: data
              mountPath: /var/lib/cairn
            - name: config
              mountPath: /etc/cairn
              readOnly: true
            - name: credentials
              mountPath: /var/run/secrets/cairn
              readOnly: true
            - name: tmp
              mountPath: /tmp
      volumes:
        - name: data
          persistentVolumeClaim:
            claimName: cairn-candidate-data
        - name: config
          configMap:
            name: cairn-candidate-config
        - name: credentials
          secret:
            secretName: cairn-credentials
            optional: true
            defaultMode: 0440
        - name: tmp
          emptyDir:
            medium: Memory
            sizeLimit: 256Mi
```

Render this site artefact before applying if it has target patches. Then
server-dry-run, apply and wait:

```sh
kubectl apply --dry-run=server -f cairn-candidate.yaml
kubectl apply -f cairn-candidate.yaml
kubectl rollout status -n "$namespace" \
  statefulset/cairn-candidate --timeout=420s
```

The candidate's pre-cutover endpoint is `cairn-candidate:8000` inside the
namespace. Port-forward it without changing the stable Service:

```sh
kubectl port-forward -n "$namespace" service/cairn-candidate 18080:8000
```

Against `http://127.0.0.1:18080`, require `/health/ready`, the expected
`instance_id`, catalogue verification, and authenticated scoped REST **and**
MCP reads of known pre-backup data. Use the operator's approved client which
reads its bearer token from a file; do not put the token on argv. Record those
results before cutover.

Only after verification, move the stable Service to the candidate and confirm
its endpoint is the candidate Pod:

```sh
candidate_ip="$(kubectl get -n "$namespace" pod \
  -l 'app.kubernetes.io/name=cairn,cairn.example.invalid/recovery=candidate' \
  -o jsonpath='{.items[0].status.podIP}')"
kubectl patch -n "$namespace" service/cairn --type=merge \
  -p '{"spec":{"selector":{"cairn.example.invalid/recovery":"candidate"}}}'
test "$(kubectl get -n "$namespace" endpoints/cairn \
  -o jsonpath='{.subsets[0].addresses[0].ip}')" = "$candidate_ip"
```

Retain the original StatefulSet, ConfigMap and PVC at zero replicas until the
operator accepts the replacement. Do not delete or rewrite them during
cutover. On OpenShift, also prove restricted SCC, storage, network-policy and
Route behaviour; the vanilla-Kubernetes evidence does not establish those
properties.

### Docker Compose mechanics

Use the command shape in the canonical
[Compose restore procedure](../../deploy/compose/README.md#backup-and-restore),
but create a fresh candidate project so the original project's volumes remain
an unambiguous rollback point. Restore into its fresh data volume, rebuild its
fresh derived index when enabled, then start and validate it. Do not use the
same-project volume-removal variant when the original is the rollback
candidate. Publication remains on the original until the replacement checks
pass.

## Failure and rollback

Before the restore lease is acquired, a refusal leaves the empty target
untouched. After the lease is acquired, failures may leave staged or installed
files for diagnosis. When error JSON says
`recovery: delete_data_directory_and_retry`, delete only the identified
replacement volume, recreate it empty, and repeat from the sink bundle. Never
clean or overwrite the original volume.

If replacement validation fails before or after cutover, the quiesced original
cannot receive traffic. Stop the candidate first, restart the original and its
original index, and verify them through a direct pre-traffic endpoint:

```sh
kubectl scale -n "$namespace" statefulset/cairn-candidate --replicas=0
kubectl wait -n "$namespace" --for=delete pod/cairn-candidate-0 --timeout=120s
kubectl scale -n "$namespace" statefulset/falkordb-candidate --replicas=0  # retrieval only
kubectl scale -n "$namespace" statefulset/falkordb --replicas=1  # retrieval only
kubectl rollout status -n "$namespace" statefulset/falkordb --timeout=420s  # retrieval only
kubectl scale -n "$namespace" statefulset/cairn --replicas=1
kubectl rollout status -n "$namespace" statefulset/cairn --timeout=420s
kubectl port-forward -n "$namespace" pod/cairn-0 18081:8000
```

Against `http://127.0.0.1:18081`, require readiness, the expected instance
identity, and authenticated scoped REST and MCP reads. Only after those checks
pass, remove the recovery selector so the stable Service selects the verified
original again:

```sh
original_ip="$(kubectl get -n "$namespace" pod/cairn-0 \
  -o jsonpath='{.status.podIP}')"
kubectl patch -n "$namespace" service/cairn --type=merge \
  -p '{"spec":{"selector":{"cairn.example.invalid/recovery":null}}}'
test "$(kubectl get -n "$namespace" endpoints/cairn \
  -o jsonpath='{.subsets[0].addresses[0].ip}')" = "$original_ip"
```

Traffic returns only after that selector change. Preserve the stopped failed
candidate, its fresh volumes and command output until the incident owner
decides whether they are needed for diagnosis.

Do not run an older binary against a newer catalogue. Cairn v0.1 does not
support downgrade, partial target versions or skipped migrations. A rollback
is restoration of a known bundle or return to the retained original, not an
in-place binary downgrade.

## PostgreSQL backup and restore

With a `store:` block (see [Cairn on PostgreSQL](postgres-store.md)),
`backup` and `restore` use PostgreSQL's own tools and a different bundle.
Nothing in the SQLite sections above applies to them, except that both are
local commands with no REST or MCP route.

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

### In the Docker Compose deployment

The commands run in a one-off Cairn container, as UID 65532, with the
project's `compose.yaml` and `compose.postgres.yaml`. That container's root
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
  container and by nobody else on the host;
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
2. the configuration, read next to decide between SQLite and PostgreSQL: a
   refusal carries the configuration's own code, with `field` or `variable`
   where it has one, for example
   `{"code": "store_value_invalid", "field": "store.user", "status": "error"}`;
3. the options of that backend: with `store:` set, a missing
   `--backup-password-file` or `--owner-password-file`, and without
   `store:`, any of the three PostgreSQL options, is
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
configured `instance_id` is not the database's (`instance_mismatch`) or if
the database's definition or migration history is not the one this release
ships (`catalogue_definition_mismatch`, `catalogue_history_mismatch`), so
take backups with the release that serves the database.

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
SHA-256. The archive holds every table definition of both schemas and the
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
- the Cairn configuration and credentials. Keep them with the bundle as you
  would for SQLite.

Copy the whole directory to the backup sink, as for SQLite.

### Never restore a bundle from an unknown source

`pg_restore` runs the archive's SQL as `cairn_owner` in the target
database. Restore checks the manifest, the archive's digest and its table
of contents, but it cannot prove that an archive's SQL is harmless. Give
`--attest-trusted-source` only for a bundle that came from this instance's
own backups and stayed in your custody throughout. Without the flag,
restore refuses with `provenance_unattested` after the identity check and
before it reads anything but the manifest.

### The target: a dedicated empty database

Restore loads only into a database that holds no Cairn schema, never into
the database that is serving. It checks only that the `cairn` and
`cairn_index` schemas are absent, not that the database holds nothing else,
so create a new database for every restore and use it for nothing else.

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
history, identity and empty local tables, applies the grants, verifies
custody as `cairn_app` (every Attic payload's digest and length included,
and the audit heads against the manifest), and then writes the activation
receipt. Restore itself makes no embedding call. Until the receipt is
written, an otherwise sound target is refused at start: `serve` prints
`{"code": "data_unavailable", "detail": "store_not_activated", "status": "error"}`
and `verify` prints
`{"code": "catalogue_unavailable", "detail": "store_not_activated", "status": "error"}`;
an earlier start-up check that fails is reported first.

On success it prints one JSON line on standard output:

```json
{"bundle": "/var/backups/cairn/cairn-backup-<instance_id>-<UTC-timestamp>", "instance_id": "<instance_id>", "operation": "restore", "pending_projection": 3, "run_id": "<run_id>", "status": "ok", "store": "postgres"}
```

`run_id` is the activation receipt's. `pending_projection` is the number of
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
`detail` for `postgres_version_unsupported` (the versions found) and for an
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
| `activation_failed`, `audit_boundary_mismatch`, `catalogue_definition_mismatch`, `catalogue_history_mismatch`, `catalogue_identity_mismatch`, `catalogue_not_migrated`, `post_load_failed`, `store_default_privileges`, `store_durability_invalid`, `store_not_activated`, `store_public_create`, `store_role_defaults`, `target_in_use`, `verification_failed`, `verification_superseded` | 4 | `restore_target_dirty` |
| `post_load_outcome_unknown` | 3 | `restore_target_dirty` |
| `activation_receipt_conflict` | 4 | `preserve_target` |
| `restore_report_failed` | 3 | `preserve_target` |
| `catalogue_in_use`, `client_encoding_not_utf8`, `instance_mismatch`, `packaged_migrations_invalid`, `server_encoding_not_utf8`, `store_environment_override`, `store_extension_invalid`, `store_role_invalid`, `store_role_mismatch`, `store_value_invalid`, `target_not_empty`, `target_privileges_invalid` | 4 | `owner_check_required` |
| `data_unavailable`, `load_outcome_unknown`, `activation_outcome_unknown` | 3 | `owner_check_required` |
| `restore_interrupted`, `internal_error` | 3 | `owner_check_required`, or `fix_and_retry` when the interrupt or failure came before restore started |

`target_not_empty` usually means the configuration names a database that
already holds a Cairn catalogue. Restore never loads into such a database:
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
serving at once, presenting one identity twice. As for SQLite (I-41), stop
the original serving instance before Cairn starts on the restored database,
and keep it stopped. A backup taken while serving does not hold the writes
made after its snapshot, so for a planned move stop the original first and
then take the backup that you restore.

Keep the original database, untouched, until the replacement has passed
`cairn verify`, started, and served authenticated scoped reads; it is the
rollback point. To roll back, stop Cairn on the restored database, then
start the original again.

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
