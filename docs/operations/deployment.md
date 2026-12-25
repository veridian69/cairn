# Deploying Cairn

**Installing for the first time?** Start with the
[guided installer quick install](../install.md#quick-install-with-the-guided-installer)
for a fresh Attic-only Docker installation, or
[set up your own Compose deployment](compose-deployment.md) for semantic
search. For an existing PostgreSQL
catalogue, see the [upgrade guide](../install.md#upgrade-from-cairn-v2).
The former manual native and Compose installation procedures used SQLite
and were removed in v3.0.0.
Fresh-user beginner acceptance is still pending.

**Kubernetes deployment was removed in v3.0.0.** The Kustomize manifests,
their OpenShift overlay and the manual Kubernetes guides ran on SQLite only,
and v3.0.0 removes SQLite, so v3.0.0 runs on Docker Compose. Cairn v2.0.x
keeps the Kubernetes path.

This guide selects and deploys one Cairn v0.1 instance. Read the
[backup and restore runbook](backup-restore.md) before first production use,
then use the [client guide](../clients.md) to verify the served instance and
configure REST or MCP callers.

## Image and contract boundary

`deploy/images.lock` currently sets `CAIRN_IMAGE=cairn:v3.5.0`. This is a
local build tag, not evidence of a published or registry-verified image. Build
from a trusted checkout or supply an operator-controlled immutable image
reference. Record the image digest with the instance. Do
not claim that a release image exists until one has actually been published.

From the repository root, verify the checked-out contracts before deployment:

```sh
(cd contracts && sha256sum -c cairn-openapi-v1.json.sha256)
(cd contracts && sha256sum -c cairn-mcp-tools-v1.json.sha256)
```

After deployment, compare those values with authenticated
`GET /v1/instance` as described in the
[client guide](../clients.md#check-the-instance). An image reference alone
does not prove which contract an endpoint serves.

## Choose a target

Use Docker Compose for one instance on one trusted host when container
networking is an adequate isolation boundary.

## Docker Compose

The [guided installer](guided-installation.md) renders one Compose project
per instance, a `cairn` service and its `postgres` service, provisions the
database, bootstraps, verifies and leaves the instance running. To run
the reference Compose files yourself, follow
[Set up your own Compose deployment](compose-deployment.md); they are described in
[deploy/compose](../../deploy/compose/README.md). Export backups to storage
outside the Compose project.

Compose publishes only on loopback. External publication requires a
TLS-terminating, rate-limiting reverse proxy. Do not rely on Compose where
tenants need an enforced network-policy boundary.

### Upgrade and rollback

For the v2.0.x PostgreSQL transition, follow the
[v2-to-v3 upgrade guide](../install.md#upgrade-from-cairn-v2).

Three different operations go by these names:

- **Schema migration.** `cairn store migrate` applies it in place while Cairn
  is stopped, after a backup. Follow
  [Upgrading across a schema version](postgres-store.md#upgrading-across-a-schema-version),
  which also covers going back: a migrated catalogue is never downgraded in
  place, so that means restoring the pre-upgrade backup with the old release.
  The only same-volume return is the
  [conditional one from v3 to v2.0.x](../install.md#return-to-v2), on a
  catalogue still at schema version 1.
- **The installer's `rollback`.** It stops Cairn and preserves its data,
  the database included
  ([rollback](guided-installation.md#rollback--stop-cairn-and-preserve-its-data)).
  It neither undoes a schema migration nor restores a backup.
- **Database recovery.** The installer restores a PostgreSQL backup as a
  new installation that takes the bundle's instance ID
  ([restore from a backup](guided-installation.md#restore-from-a-backup)).
  To check a bundle while the original serves, use an
  [empty database on the installation's server](backup-restore.md#in-a-guided-installation).
