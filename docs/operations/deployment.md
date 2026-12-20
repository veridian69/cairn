# Deploying Cairn

**Installing for the first time?** Start with the
[guided installer quick install](../install.md#quick-install-with-the-guided-installer)
for a fresh Attic-only Docker installation. For an existing PostgreSQL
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

`deploy/images.lock` currently sets `CAIRN_IMAGE=cairn:v3.0.1`. This is a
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
database, bootstraps, verifies and leaves the instance running. The
reference Compose files are described in
[deploy/compose](../../deploy/compose/README.md). Export backups to storage
outside the Compose project.

Compose publishes only on loopback. External publication requires a
TLS-terminating, rate-limiting reverse proxy. Do not rely on Compose where
tenants need an enforced network-policy boundary.

### Upgrade and rollback

For the v2.0.x PostgreSQL transition, follow the
[v2-to-v3 upgrade guide](../install.md#upgrade-from-cairn-v2).

Three different operations go by these names:

- **Schema migration.** Take and export a
  [PostgreSQL backup](backup-restore.md#postgresql-backup-and-restore)
  first. Schema upgrades are applied in place by `cairn store migrate` while
  Cairn is stopped ([schema versions](postgres-store.md#schema-versions));
  Do not downgrade a catalogue in place. The only exception is the
  [conditional same-volume return from v3.0.0 to v2.0.x](../install.md#return-to-v2)
  on the unchanged PostgreSQL baseline. After a forward schema migration,
  use a compatible backup to return to the previous release.
- **The installer's `rollback`.** It stops Cairn and preserves its data,
  the database included
  ([rollback](guided-installation.md#rollback--stop-cairn-and-preserve-its-data)).
  It neither undoes a schema migration nor restores a backup.
- **Database recovery.** The installer restores a PostgreSQL backup as a
  new installation that takes the bundle's instance ID
  ([restore from a backup](guided-installation.md#restore-from-a-backup)).
  To check a bundle while the original serves, use an
  [empty database on the installation's server](backup-restore.md#in-a-guided-installation).
