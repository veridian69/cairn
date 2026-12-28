# Set up your own Compose deployment

This guide takes a clean Linux machine to a running Cairn that you operate
yourself, with semantic search, a backup and a tested restore. Copy the
commands in order. Every command block is one step: run it, compare the
result, then go on.

Choose the [guided installer](../quickstart.md) instead if you want Cairn
without semantic search and prefer a program that installs, resumes and
removes it for you. An installation made by one route cannot be managed by the
other.

You get two containers, `cairn` and `postgres`, that listen on `127.0.0.1`
only. To reach Cairn from another machine, put a reverse proxy with TLS in
front of it ([Deploying Cairn](deployment.md#docker-compose)).

## What you need

- A Linux `x86_64` machine with 2 CPU cores, 2 GB of free memory and 10 GB of
  free disk space. Use a native Linux file system, under WSL too.
- An ordinary user, not `root`, who may use Docker. That right amounts to root
  on the machine.
- Docker Engine 25.0 or newer with Compose 2.20.2 or newer, not rootless and
  without user-namespace remapping
  ([install Docker](https://docs.docker.com/engine/install/)).
- Docker without SELinux labelling, as Docker's own packages install it: this
  guide does not label its files. SELinux itself may be enforcing. A
  distribution's own Docker package may turn labelling on; step 1 shows it.
- If the machine runs `firewalld`, make sure that containers can reach one
  another ([Docker and firewalld](docker-firewalld.md)).
- Bash, Git, `curl` 7.76 or newer and `jq`. On Ubuntu or Debian:
  `sudo apt-get install --yes git curl jq`; on Fedora:
  `sudo dnf install --assumeyes git curl jq`.
- Internet access to GitHub, Docker Hub, `ghcr.io`, the Debian package servers
  and the Python package index, for step 2 only.
- Two free ports on `127.0.0.1`: 8080 and 55432, or others that you choose.
- For semantic search, an embedding provider: an OpenAI API key, or a server
  with an OpenAI-compatible `/embeddings` endpoint.

## Step 1: Check the machine

```bash
docker version --format 'Engine {{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}'
docker compose version
docker info --format '{{json .SecurityOptions}}'
curl --version | head -n 1
jq --version
```

You should see `linux/amd64`, the versions above or newer, and no
`name=rootless`, `name=userns` or `name=selinux` in the third line. `permission denied` on the
Docker socket means that your user may not use Docker yet: ask the machine's
administrator, then log in again.

## Step 2: Get the release and build the image

Everything goes under `~/cairn`, which only you can open. The first block also
saves a few helper functions in `~/cairn/helpers.sh`, and prints nothing.

```bash
install -d -m 0700 "$HOME/cairn"
cat > "$HOME/cairn/helpers.sh" <<'END_OF_HELPERS'
# Load in every new Bash shell: . ~/cairn/helpers.sh && use_instance NAME
cairn_home="$HOME/cairn"
release=v3.7.0
checkout="$cairn_home/release-$release"

# Choose the instance that the other functions act on. One name is one Compose
# project, one directory, one database.
use_instance() {
  project="$1"
  instance="$cairn_home/$1"
}

cairn_image() { sed -n 's/^CAIRN_IMAGE=//p' "$checkout/deploy/images.lock"; }

# Docker Compose with this instance's files and nothing from your environment.
compose() {
  : "${instance:?first run: use_instance NAME}"
  env -i PATH="$PATH" HOME="$HOME" \
    docker --host unix:///var/run/docker.sock compose \
    --env-file "$checkout/deploy/images.lock" \
    --env-file "$instance/instance.env" -p "$project" \
    -f "$checkout/deploy/compose/compose.yaml" \
    -f "$checkout/deploy/compose/compose.postgres.yaml" "$@"
}

# One Cairn command in a container of its own, as you, with the instance's
# secrets to read and without a Docker log, which could keep a token.
# Extra mounts come first: offline [-v FROM:TO] cairn COMMAND ...
offline() {
  compose -f "$instance/no-logging.yaml" run --rm --no-deps -T \
    --user "$(id -u):$(id -g)" \
    -v "$instance/secrets:/var/run/secrets/cairn-store:ro" "$@" </dev/null
}

# Ask for a provider key without showing it, and store it so that only Cairn's
# own user can read it: save_key FILE-NAME
save_key() {
  local key
  : "${instance:?first run: use_instance NAME}"
  printf 'Paste the key and press Enter; nothing is shown: '
  IFS= read -rs key
  printf '\n'
  [ -n "$key" ] || { echo "Stop: no key was given" >&2; return 1; }
  printf '%s\n' "$key" | docker run --rm -i --network none --log-driver none \
    --user 0:0 --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE \
    --cap-add FOWNER --entrypoint sh \
    --mount "type=bind,source=$instance/credentials,target=/target" \
    "$(cairn_image)" -euc 'umask 077; cat > /target/.new
      chown 65532:0 /target/.new; chmod 0400 /target/.new
      mv -f /target/.new "/target/$1"' sh "$1"
}

# One API request as the administrator: call PATH JSON [CURL-OPTION ...]
call() {
  local path="$1" body="$2" port
  : "${instance:?first run: use_instance NAME}"
  shift 2
  port="$(sed -n 's/^CAIRN_HOST_PORT=//p' "$instance/instance.env")"
  curl --disable --silent --show-error --fail-with-body --noproxy '*' \
    --max-time 60 --header 'Content-Type: application/json' \
    --config <(printf 'header = "Authorization: Bearer %s"\n' \
      "$(cat "$instance/admin.token")") \
    --data "$body" "$@" "http://127.0.0.1:$port$path"
}

# Search the whole realm `local`, and show the facts found: recall 'WORDS'
recall() {
  call /memory/v2/recall "$(jq -n --arg query "$1" \
    '{scope: {realm: "local", segments: []}, query: $query}')" |
    jq '.failure // {found: [.hits[].body], semantic_degraded, policy}'
}
END_OF_HELPERS
. "$HOME/cairn/helpers.sh"
```

Whenever you open a new shell, load that file and choose the instance again:
`. ~/cairn/helpers.sh && use_instance cairn`.

```bash
(umask 022 && git clone --quiet --depth 1 --branch "$release" \
  https://github.com/veridian69/cairn.git "$checkout") &&
  git -C "$checkout" log -1 --format='%H %D'
```

You should see a commit and `tag: v3.7.0`. Cairn publishes no image of its own,
so build it from this release. PostgreSQL's image is published, and its exact
version is fixed in `deploy/images.lock`.

```bash
docker build --pull=false --tag "$(cairn_image)" "$checkout" &&
  docker image inspect --format '{{.RepoTags}}' "$(cairn_image)"
```

You should see the image's name, `[cairn:v3.7.0]`. If the build fails while
fetching packages, run it again; finished parts are kept.

## Step 3: Create the instance

Choose a name and the two ports. The name must be lower case and new on this
machine. Leave the last two lines as they are; only a restore (step 9) sets them
differently.

```bash
use_instance cairn
http_port=8080
database_port=55432
instance_id="$(cat /proc/sys/kernel/random/uuid)"
vector_schema=public
```

In a new shell, repeat that block too. The next one **creates secrets**: four database passwords, and a private
certificate authority with the database's TLS certificate, all in
`~/cairn/cairn/secrets`. Nothing prints them.

```bash
if [ -z "$instance" ] || [ -z "$http_port" ] || [ -z "$database_port" ] ||
  [ -z "$instance_id" ] || [ -z "$vector_schema" ]; then
  echo "Stop: first repeat the block that chooses the name and the ports" >&2
elif [ -e "$instance" ] || docker volume ls --quiet |
  grep -qxE "${project}_(cairn-data|pgdata|store-secrets)" ||
  docker ps --all --quiet --filter "label=com.docker.compose.project=$project" |
  grep -q .; then
  echo "Stop: $project exists already, or its volumes or containers do" >&2
elif [ ! -r "$checkout/deploy/compose/config.example.yaml" ]; then
  echo "Stop: there is no deploy/compose/config.example.yaml in $checkout" >&2
else
  install -d -m 0700 "$instance" "$instance/secrets" "$instance/backups"
  install -d -m 0755 "$instance/credentials"
  { sed "s/REPLACE_WITH_PROVISIONED_INSTANCE_UUID/$instance_id/" \
      "$checkout/deploy/compose/config.example.yaml" &&
      printf 'mcp:\n  instructions_realm: "local"\n'; } > "$instance/config.yaml"
  chmod 0644 "$instance/config.yaml"
  cat > "$instance/instance.env" <<END_OF_ENV
CAIRN_HOST_PORT=$http_port
CAIRN_CONFIG_FILE=$instance/config.yaml
CAIRN_CREDENTIALS_DIR=$instance/credentials
POSTGRES_HOST_PORT=$database_port
POSTGRES_SECRETS_DIR=$instance/secrets
CAIRN_RIG_ID=$instance_id
VECTOR_SCHEMA=$vector_schema
END_OF_ENV
  printf 'services:\n  cairn:\n    logging:\n      driver: none\n' \
    > "$instance/no-logging.yaml"
  docker run --rm --network none --user "$(id -u):$(id -g)" \
    --mount "type=bind,source=$instance/secrets,target=/secrets" \
    "$(cairn_image)" store secrets --dir /secrets
fi
```

You should see one line with `"status": "ok"` and the names of the files.

The configuration sets `mcp.instructions_realm`, so that Cairn tells agents to use
the realm `local`, which step 5 creates. The certificate is valid for 397 days:
[renew it in time](postgres-store.md#the-stores-tls-certificates). The certificate
authority itself is valid for 825 days:
[replace it in time](#replace-the-certificate-authority).

| You see | Do this |
| --- | --- |
| `secrets_directory_mode` | `chmod 0700 "$instance/secrets"`, then run the `docker run` command again |
| `secret_file_mode` | `chmod 0600` on the files in `$instance/secrets`, then the same |
| `Stop: ... exists already` | choose another name; or, if `$instance` exists and holds nothing that you need, [remove it](#remove) and repeat the step. Without that directory they belong to something else on this machine: leave them alone |

## Step 4: Start the database

This gives Cairn the two files that it needs to reach the database, its own
password and the CA certificate, and starts PostgreSQL.

```bash
compose run --rm --no-deps -T store-secret-init </dev/null &&
  compose up -d --wait --wait-timeout 180 postgres
```

You should see `Healthy` for the `postgres` container. If a port is `already
allocated` or `already in use`, choose another one in `$instance/instance.env`
and run the block again.

Now make the empty database, with its three users and the vector extension:

```bash
docker run --rm --network "${project:?first run: use_instance NAME}_default" --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$instance/secrets,target=/secrets" \
  "$(cairn_image)" store bootstrap --dir /secrets --host postgres \
  --database cairn --instance-id "$(sed -n 's/^instance_id: //p' "$instance/config.yaml")" \
  --vector-schema "$(sed -n 's/^VECTOR_SCHEMA=//p' "$instance/instance.env" | grep . || echo public)"
```

You should see `"outcome": "created"`. To restore a backup, go back to
[step 9](#step-9-restore-into-a-new-deployment) now.

## Step 5: Create the catalogue and the first credential

```bash
offline cairn store migrate --config /etc/cairn/config.yaml \
  --owner-password-file /var/run/secrets/cairn-store/cairn_owner
```

You should see `"outcome": "created"`. `credentials_unavailable` means that
`$instance/secrets/cairn_owner` is missing, or that others than you may read it.

The next block **creates your administrator credential**. It is shown to nobody
and stored in `$instance/admin.token`, which only you can read. Keep it: Cairn
cannot show it again.

```bash
if [ -s "$instance/admin.token" ]; then
  echo "Stop: $instance/admin.token exists already" >&2
else
  (umask 077
    { [ -s "$instance/bootstrap.json" ] ||
      offline cairn bootstrap --config /etc/cairn/config.yaml \
        --realm local --label admin > "$instance/bootstrap.json"; } &&
      jq -er .token "$instance/bootstrap.json" > "$instance/admin.token" &&
      rm "$instance/bootstrap.json" && echo "Credential saved")
fi
```

You should see `Credential saved`. If not, look for `$instance/admin.token`
first, then run the block again: it finishes from a result that an interrupted
run left in `$instance/bootstrap.json`. If it answers `realm_exists`, the token
is lost: see
[Recover a lost administrator token](../../deploy/compose/README.md#recover-a-lost-administrator-token).

```bash
compose up -d --wait --wait-timeout 300 && compose ps
```

You should see both containers as `healthy`. If Cairn does not become healthy,
it says why in one JSON line:

```bash
compose logs --no-log-prefix --tail 5 cairn
```

| You see | Do this |
| --- | --- |
| `credentials_unavailable` | a password file is missing or not readable: repeat the first block of step 4 |
| `config_unreadable` | `chmod 0644 "$instance/config.yaml"` |
| anything else | look the code up in [Cairn on PostgreSQL](postgres-store.md#refusals-as-the-operator-sees-them) |

Then run `compose up -d --wait --wait-timeout 300` again.

## Step 6: Remember and recall

```bash
call /memory/v2/remember '{
  "scope": {"realm": "local", "segments": []},
  "classification": "internal",
  "facts": [{"body": "The team ships a new version every Thursday."}]
}' --header "Idempotency-Key: $(cat /proc/sys/kernel/random/uuid)" | jq .
```

You should see `"outcome": "committed"` and a fact ID.

```bash
recall 'new version every Thursday'
```

You should see the sentence under `found`. Now ask for the same thing in other
words:

```bash
recall 'software release day'
```

`found` is empty: without semantic search, Cairn finds a fact only by the words
in it. To connect an agent or another program, give it a credential of its own:
see the [client guide](../clients.md#credentials).

## Step 7: Turn on semantic search

**From here on Cairn sends the text of every fact and every query to the
embedding provider.** With OpenAI this costs money.

Stop Cairn and keep a copy of the configuration without semantic search:

```bash
compose stop cairn &&
  { [ -e "$instance/config-words.yaml" ] ||
    cp -p "$instance/config.yaml" "$instance/config-words.yaml"; }
```

Then follow **one** of the two variants.

### Variant A: a compatible provider

The address must start with `https://` and be reachable from the container
without a proxy; `localhost` there is the container itself. Cairn adds
`/embeddings` to it. Replace the address, the model's name, and both dimensions,
which are the length of the model's vectors. `model_revision` is a label of your
own. Leave the floor as it is. To change any of this later, see
[Change the model](#change-the-model).

```bash
{ sed '/^semantic:$/,/^  enabled: /d' "$instance/config-words.yaml" &&
  cat <<'END_OF_SEMANTIC'
semantic:
  enabled: true
  base_url: https://embeddings.example.org/v1
  model: example-embedding-model
  model_revision: "2026-12"
  native_dimension: 1024
  dimension: 1024
  retrieve_similarity_floor: 0.60
  credential_file: embedding-key
  tls_ca_file: embedding-ca.crt
END_OF_SEMANTIC
} > "${instance:?first run: use_instance NAME}/config.new" &&
  chmod 0644 "$instance/config.new" &&
  mv "$instance/config.new" "$instance/config.yaml"
```

The key must be the provider's own. Cairn refuses the store's password, any
Cairn token and the files the guided installer keeps in the credentials
directory (`admin.token`, `curl.conf`, `bootstrap.json`, `recover.json` and
its numbered retries), under their own names, through a link or as a copy. It
refuses a file with one of these names even when it holds the provider's own
key: rename the file, and change `credential_file` to match. Cairn also refuses
every key while it cannot check one of these secrets, for example because it may
not read a file of such a name in the credentials directory: move that file out
of the directory.

If the provider needs no key, delete the `credential_file` line from
`$instance/config.yaml`. If its certificate comes from a public authority,
delete the `tls_ca_file` line. Otherwise store its CA certificate; replace the
path with yours:

```bash
install -m 0644 /path/to/provider-ca.crt "$instance/credentials/embedding-ca.crt"
```

Store the key, which is a **secret**. Run this line alone, and paste the key
when it asks:

```bash
save_key embedding-key
```

### Variant B: OpenAI

```bash
sed '/^semantic:$/,/^  enabled: /s/^  enabled: false$/  enabled: true/' \
  "$instance/config-words.yaml" > "${instance:?first run: use_instance NAME}/config.new" &&
  chmod 0644 "$instance/config.new" &&
  mv "$instance/config.new" "$instance/config.yaml"
```

Store the key, which is a **secret**. Run this line alone, and paste the key
when it asks:

```bash
save_key openai-api-key
```

### Build the index

Facts that Cairn already holds have no vectors yet. `repair-index` queues them
all, and Cairn sends them to the provider once it runs:

```bash
offline cairn check-config --config /etc/cairn/config.yaml &&
  offline cairn repair-index --config /etc/cairn/config.yaml &&
  compose up -d --wait --wait-timeout 300
```

You should see `"status": "ok"` twice, with the number of facts as `queued`,
and then `Healthy`. Facts that you add later are queued by themselves.

### See that it works

```bash
call /memory/v2/diagnose '{
  "scope": {"realm": "local", "segments": []},
  "classification": "internal", "include_embedding_drift": true
}' | jq .embedding_drift.status
curl --silent --noproxy '*' "http://$(compose port cairn 8000)/metrics" |
  grep '^cairn_outbox_depth'
```

| `status` | Meaning |
| --- | --- |
| `not_held` | semantic search is on, and no change in the provider's vectors is known |
| `no_check` | normal with OpenAI, whose model is not checked |
| `undetermined` | the provider or the database has not answered yet: see the log below |
| `held` | the provider's vectors have changed: [what to do](postgres-store.md#after-a-drift) |

The `projection` line counts the facts that still wait for their vectors.
Repeat the block until it is 0, then ask again in other words:

```bash
recall 'software release day'
```

Now the sentence is under `found`, and `semantic_degraded` is `false`. That is
the proof: the query shares no word with the fact.

If `status` stays `undetermined`, `semantic_degraded` is `true` or the count
does not fall, Cairn still serves by words and keeps the facts queued. Its log
names the cause:

```bash
compose logs --no-log-prefix cairn |
  grep -E 'semantic_index_|projection_|embedding_|credential_' | tail -n 5
```

| You see | Do this |
| --- | --- |
| `embedding_unavailable` | the provider is down, not reachable from the container, or answers with an error, for example because it does not know the model; with OpenAI also when the key is wrong. Cairn goes on by itself once it gets an answer |
| `embedding_key_refused` | the key is missing or wrong, or is another secret of this instance: `save_key` again |
| `embedding_tls_refused` | the CA file is missing, or the provider's certificate does not match it or the host name |
| `embedding_invalid` | the answer names another model, or its vectors do not have the length in `native_dimension` |
| `embedding_space_rebuild_required` | the index was made with another model: [Change the model](#change-the-model) |
| `credential_missing` | there is no OpenAI key, and Cairn does not start: `save_key` again |

After you correct a key or a file, run `compose restart cairn`. After a change
to the provider, the model, its revision or a dimension, follow
[Change the model](#change-the-model) instead.

For a full check, stop Cairn, compare the index with the facts, and start it
again:

```bash
compose stop cairn &&
  offline cairn verify --config /etc/cairn/config.yaml | jq .semantic_index
compose up -d --wait --wait-timeout 300
```

You should see `"outcome": "index_consistent"`, with `missing` and `defective`
both 0. While facts still wait, `missing` counts them.
`embedding_space_rebuild_required` instead means that you must build the index
again, as follows.

### Change the model

Vectors of two models cannot be compared. After a change to `base_url`, `model`,
`model_revision` or a dimension, or from one variant to the other, Cairn
searches by words only until you build the index again. **That sends every fact
to the provider once more.** Change `$instance/config.yaml`, then:

```bash
compose stop cairn &&
  offline cairn rebuild-index --config /etc/cairn/config.yaml &&
  compose up -d --wait --wait-timeout 300
```

You should see every fact counted under `queued`. Then
[see that it works](#see-that-it-works) again.

## Step 8: Back up

Cairn keeps running during a backup.

```bash
offline -v "$instance/backups:/backups" \
  cairn backup --config /etc/cairn/config.yaml --output /backups \
  --backup-password-file /var/run/secrets/cairn-store/cairn_backup \
  > "$instance/last-backup.new" &&
  mv "$instance/last-backup.new" "$instance/last-backup.json" &&
  jq '{status, bundle}' "$instance/last-backup.json"
```

You should see `"status": "ok"`. The bundle is a directory of the same name in
`$instance/backups`. Check it, and then copy it to another machine:

```bash
bundle="$instance/backups/$(basename "$(jq -r .bundle "$instance/last-backup.json")")"
(cd "$bundle" && jq -r '.members[] | "\(.sha256)  \(.name)"' manifest.json |
  sha256sum --check)
```

You should see `catalogue.pgdump: OK`. A bundle holds every fact in plain text:
protect it like the credential. It does not hold `config.yaml`, `admin.token`
or the provider's key, so keep copies of those as well, apart from the bundle.
Keep the [release that made the bundle](backup-restore.md#bundles-from-an-earlier-schema-version)
in mind too.

## Step 9: Restore into a new deployment

Restore into a new instance, never into one that is in use. What was written
after the backup is not in it, so for a planned move run `compose stop cairn`
and then step 8 first.

First name the old instance's credential and its last bundle. On another machine,
do steps 1 and 2 there, copy `admin.token` and the bundle over, and set the two
variables to the copies instead:

```bash
use_instance cairn
old_token="$instance/admin.token"
bundle="$instance/backups/$(basename "$(jq -r .bundle "$instance/last-backup.json")")"
```

Then choose the new instance. Its identifier and the database schema that holds
the vector extension come from the bundle. A value of the wrong form is left
empty, and step 3 then stops:

```bash
use_instance cairn-restored
http_port=8081
database_port=55433
instance_id="$(jq -r '.instance_id | select(test("\\A[0-9a-f-]{36}\\z"))' "$bundle/manifest.json")"
vector_schema="$(jq -r '.pgvector_schema | select(test("\\A[a-z_][a-z0-9_]{0,62}\\z"))' "$bundle/manifest.json")"
```

In a new shell, repeat these two blocks before you go on.

Now do **the second block of step 3 and all of step 4** again, as they stand.
They use the new name. Do not do step 5: the bundle brings the catalogue and its
credentials.

Restore only a bundle that you made yourself and that nobody else could change;
that is what the last option states:

```bash
offline -v "${bundle:?first repeat the two blocks that name it}:/bundle:ro" \
  cairn restore --config /etc/cairn/config.yaml --bundle /bundle \
  --owner-password-file /var/run/secrets/cairn-store/cairn_owner \
  --attest-trusted-source
```

You should see `"status": "ok"`. After a refusal, the word after `recovery`
says what to do: see [When restore refuses](backup-restore.md#when-restore-refuses).

**The old and the new instance must never run at the same time**: they are the
same Cairn. This removes the old instance's containers, keeps its data, and
starts the new one. Replace `cairn` if the old one has another name. If it is on
another machine, run `compose down` there first.

```bash
if [ ! -s "${old_token:?first repeat the two blocks that name it}" ]; then
  echo "Stop: there is no token in $old_token" >&2
else
  (use_instance cairn; if [ -e "$instance" ]; then compose down; fi) &&
    install -m 0600 "$old_token" "$instance/admin.token" &&
    compose up -d --wait --wait-timeout 300 &&
    recall 'new version every Thursday'
fi
```

You should see the sentence from step 6. Credentials that worked when the backup
was made work again, including any that you have revoked since: revoke those
again. The bundle holds no vectors, so do step 7 again for this instance if you
use semantic search. That sends every fact to the provider once more.

## Step 10: Day to day

In a new shell, first load the helpers and choose the instance:

```bash
. "$HOME/cairn/helpers.sh" && use_instance cairn-restored
```

| To | Run |
| --- | --- |
| stop | `compose stop`; the containers return when Docker restarts |
| stop for good, and keep the data | `compose down` |
| start | `compose up -d --wait --wait-timeout 300` |
| see the log | `compose logs --no-log-prefix --tail 50 cairn` |
| have the store looked over every night | see [The nightly dreaming report](dreaming-report.md) |
| have new long facts get statements without stopping Cairn | see [Statements for new facts, written at night](dreaming-statements.md) |
| check the certificate | see [Reading the expiry dates](postgres-store.md#reading-the-expiry-dates) |
| replace an expiring, expired, lost or leaked CA | see [Replace the certificate authority](#replace-the-certificate-authority) |

A stop first finishes the requests and the delivery pass in hand, which
normally takes seconds. A client that never finishes sending its request can
hold it for longer. After 60 seconds, the `stop_grace_period` of the `cairn`
service here and in the guided installer's project, Docker kills the container (exit code 137).
Nothing stored is lost: a fact not yet indexed stays queued and is indexed after
the next start.

### Tell agents which realm to use

An instance made with an earlier version of this guide has no `mcp:` block in its
configuration, so its agents do not know which realm to use. This adds
`mcp.instructions_realm`, also to the copy from which step 7 builds the
configuration, and restarts Cairn. Run it while Cairn is running; otherwise it
stops and changes nothing:

```bash
if [ ! -f "${instance:?first run: use_instance NAME}/config.yaml" ] ||
  [ -z "$(compose ps --status running --quiet cairn)" ]; then
  echo "Stop: Cairn is not running from $instance; nothing was changed" >&2; false
else
  (for file in "$instance/config.yaml" "$instance/config-words.yaml"; do
    [ ! -e "$file" ] || grep -q '^mcp:' "$file" ||
      printf 'mcp:\n  instructions_realm: "local"\n' >> "$file" || exit 1
  done) && compose restart cairn
fi
```

If a file could not be written, Cairn was not restarted: correct the cause and run
the block again. If the restart failed, the setting is already there, but Cairn may
be stopped: correct the cause and run `compose up -d --wait --wait-timeout 300`. Then
reconnect the agents: they read it when they connect.

### Upgrade

Read the new release's notes first. All instances share the helpers' release, so
upgrade all that are in use together. Leave out one that you have restored
elsewhere: it must not start again.

1. For **every** such instance, run `compose stop cairn`, then step 8, and then
   `offline cairn verify --config /etc/cairn/config.yaml`. The new release cannot
   make these backups. Leave Cairn stopped: if you have to go back, whatever is
   written later is lost. If `verify` refuses with `stored_text_unreadable`, a
   stored text is damaged, and the bundle holds the damage too. Repair it now if
   you have its original bytes, and do step 8 again. **Keep the first bundle**: it
   is the way back if the repair goes wrong. If the text cannot be repaired, add
   `--accept-unreadable-texts` to `verify`, and go on with the bundle you have.
   If `verify` refuses with anything else, do not upgrade before that is cleared
   up.
2. In `~/cairn/helpers.sh`, change the line `release=...` to the new release,
   and load the helpers again.
3. Run the last two blocks of step 2, which fetch and build the new release
   beside the old one.
4. For each of them, choose it, run the first block of step 5, and then the
   block below.

The new release checks the store before its first start, and starts only if that
succeeds:

```bash
offline cairn verify --config /etc/cairn/config.yaml &&
  compose up -d --wait --wait-timeout 300
```

You should see `"status": "ok"`, and then `Healthy`. If it refuses with
`stored_text_unreadable`, a stored text is damaged. Repair it now if you have
its original bytes. If the text is of a write that no digest covers yet, the
first start [covers it as it is](postgres-store.md#the-first-start-after-the-upgrade),
damage included, and it can never be repaired afterwards. If it cannot be repaired,
[the option for that](postgres-store.md#refusals-as-the-operator-sees-them)
lets `verify` accept it.

The migration answers `migrated`, or `current` if there was nothing to change.
[Upgrading across a schema version](postgres-store.md#upgrading-across-a-schema-version)
explains every other answer and how to go back to the old release.

### Replace the certificate authority

The private certificate authority (CA) from step 3 cannot be renewed, only
replaced. [Replacing the CA](postgres-store.md#replacing-the-ca) says when to do
it, and what to add if a file was lost or leaked. Cairn and the database stop
for a minute or two. Facts, passwords and credentials stay as they are.

Unless the certificate has already expired, do step 8 first. Use one shell for
all the blocks. Set the old files aside:

```bash
if [ ! -d "${instance:?first run: use_instance NAME}/secrets" ]; then
  echo "Stop: there is no $instance/secrets" >&2; false
elif [ -d "$instance/retired-tls" ]; then
  echo "Stop: $instance/retired-tls exists, so nothing was set aside now:" \
    "finish that replacement first" >&2; false
elif [ "$(docker info --format '{{.ID}}')" != \
  "$(docker --host unix:///var/run/docker.sock info --format '{{.ID}}')" ]; then
  echo "Stop: docker is not on this machine's daemon, which compose uses;" \
    "unset DOCKER_HOST and DOCKER_CONTEXT, or run: docker context use default" >&2; false
else
  compose stop && install -d -m 0700 "$instance/retired-tls.new" &&
    (for name in ca.key ca.crt server.key server.crt \
      .tls-ca.staging .tls-leaf.staging .tls-leaf.reissue; do
      [ ! -e "$instance/secrets/$name" ] ||
        mv "$instance/secrets/$name" "$instance/retired-tls.new/" || exit 1
    done) &&
    mv "$instance/retired-tls.new" "$instance/retired-tls" && echo "Set aside"
fi
```

You should see `Set aside`. `Stop: ... retired-tls exists` has two meanings. If
you were interrupted in this replacement, go on with the next block. If an
earlier replacement was never finished, **nothing has been replaced for this
incident**: finish the earlier one with the two blocks after this one first,
then run this block again. After any other error, correct the cause and run it
again.

The second block makes a new CA and certificate, gives Cairn the new `ca.crt`,
and starts both containers:

```bash
if [ ! -d "${instance:?first run: use_instance NAME}/retired-tls" ]; then
  echo "Stop: first run the block that sets the old files aside" >&2; false
else
  compose stop &&
    docker --host unix:///var/run/docker.sock run --rm --network none --user "$(id -u):$(id -g)" \
      --mount "type=bind,source=$instance/secrets,target=/secrets" \
      "$(cairn_image)" store secrets --dir /secrets &&
    compose run --rm --no-deps -T store-secret-init </dev/null &&
    compose up -d --wait --wait-timeout 300 && echo "Started"
fi
```

You should see `"created"` with exactly `ca.key`, `ca.crt`, `server.key` and
`server.crt`, and at the end `Started`. If the block stops, or you are not sure
that it finished, run it again: `"created"` then lists only what was still
missing. An empty `"created"` at the **first** run means that nothing was
replaced: go back to the first block.

If one of the new files is lost before the old ones are deleted, delete all four
new ones in `$instance/secrets` (never those in `retired-tls`) and run this block again.

Then `recall` something that you know Cairn holds, and do step 8. When both work,
the third block checks the replacement and deletes the old files. Run it the same
day:

```bash
if [ ! -d "${instance:?first run: use_instance NAME}/retired-tls" ]; then
  echo "Stop: there are no old files to delete" >&2; false
elif ! ls "$instance/secrets/ca.key" "$instance/secrets/ca.crt" \
  "$instance/secrets/server.key" "$instance/secrets/server.crt" >/dev/null; then
  echo "Stop: the new files are not complete" >&2; false
elif cmp -s "$instance/retired-tls/ca.crt" "$instance/secrets/ca.crt"; then
  echo "Stop: the CA in use is still the old one" >&2; false
else
  docker --host unix:///var/run/docker.sock run --rm --network none --user "$(id -u):$(id -g)" \
    --mount "type=bind,source=$instance/secrets,target=/secrets" \
    "$(cairn_image)" store secrets --dir /secrets &&
    compose exec -T cairn cat /var/run/secrets/cairn-store/ca.crt </dev/null |
    cmp - "$instance/secrets/ca.crt" &&
    started="$(docker --host unix:///var/run/docker.sock inspect \
      --format '{{.State.StartedAt}}' "$(compose ps --quiet cairn)")" &&
    log="$(compose logs --no-log-prefix --since "$started" cairn)" &&
    grep -F '"runtime_started"' <<<"$log" &&
    rm -r "$instance/retired-tls" &&
    echo "Old files deleted. In use: the CA made on $(date -r "$instance/secrets/ca.crt")"
fi
```

It refuses if the CA did not change, if the new files are incomplete or
invalid, if Cairn's copy of `ca.crt` is another one, or if Cairn has not
started completely; it then deletes nothing. You should see a `runtime_started`
line and then `Old files deleted`, with the time of **this** replacement, not
of an earlier one. If it refuses, correct the cause and run the second block
again.

**The way back** exists only until the old files are deleted, and must not be
used after a leak. This block first checks that the old files are complete and
still valid, and changes nothing if they are not; then go forward instead, with
the second block. If it is interrupted, run **this** block again, not the
second one: the files may be a mixture until it finishes.

```bash
old="${instance:?first run: use_instance NAME}/retired-tls"
if ! ls "$old/ca.key" "$old/ca.crt" "$old/server.key" "$old/server.crt" >/dev/null ||
  ! docker --host unix:///var/run/docker.sock run --rm --network none --user "$(id -u):$(id -g)" \
    --mount "type=bind,source=$old,target=/old,readonly" --entrypoint python \
    "$(cairn_image)" -c 'from pathlib import Path
from cairn.catalogue.pg_secrets import validate_tls
validate_tls(Path("/old"))'; then
  echo "Stop: the old files are not complete and valid; nothing was changed" >&2; false
else
  compose stop && rm -rf "$instance/secrets/".tls-* &&
    cp -p "$old/ca.key" "$old/ca.crt" "$old/server.key" "$old/server.crt" \
      "$instance/secrets/" &&
    compose run --rm --no-deps -T store-secret-init </dev/null &&
    compose up -d --wait --wait-timeout 300 &&
    rm -r "$old" && echo "The old CA is in use again"
fi
```

You should see `The old CA is in use again`. The new files and `retired-tls`
are gone, so a later replacement begins with the first block.

### Remove

This deletes the instance for good, with every fact, credential and backup in
its directory. Copy the bundles that you want to keep first.

```bash
if [ ! -d "${instance:?first run: use_instance NAME}" ]; then
  echo "Stop: there is no $instance; volumes of that name are not from this guide" >&2
else
  if [ -e "$instance/instance.env" ]; then compose down --volumes --remove-orphans; fi &&
    docker volume rm --force "${project}_cairn-data" "${project}_pgdata" \
      "${project}_store-secrets" >/dev/null &&
    rm -rf "$instance" && echo "Removed $project"
fi
```

You should see `Removed` and the name.
