# Quickstart

The fastest way to see Cairn working is the guided installer. It installs one
**Attic only** Cairn as a Docker Compose project on numeric loopback, proves an
authenticated identity, an exact Attic write/read round-trip and retention
across a restart, and leaves it running. Nothing listens beyond `127.0.0.1`,
and no model provider is called. When you have seen enough, `blitz` removes
it.

For semantic search, follow
[Set up your own Compose deployment](operations/compose-deployment.md) instead.
For the full installer reference, see [guided installation](operations/guided-installation.md).
The installer runs on Linux only; macOS is not supported.

## Prerequisites

- Linux `x86_64`, with the checkout on a native Linux filesystem (not `/mnt/c`),
  run as an ordinary non-root user.
- A [trusted checkout](install.md#obtain-a-trusted-checkout) of this
  repository, with access to its locked Python package indexes and the image
  registries.
- `python3` 3.12–3.14 to launch the installer.
- Docker Engine 25.0 or newer and Compose 2.20.2 or newer, with trusted access
  to the Docker daemon. The PostgreSQL store, the only one, needs rootful
  Docker without user-namespace remapping.
- An unused loopback port; the default is 8000.

The installer checks prerequisites before preparing the runtime. It may retain
private installer state and a transcript when a check fails.

## Install

From the root of the checkout, choosing a free port:

```sh
./cairn-install --non-interactive --name trial --port 8000
```

Running `./cairn-install` without arguments asks the same questions
interactively: an installation name and a port. The name must be lowercase and
unique within the selected installer state directory.

## Expected result

The installer prints its configuration, then a heading and result for each
stage: preflight, prepare, store, bootstrap, start, verify and restart. It ends
with a summary whose paths are absolute:

```text
Installation complete
  Status: verified
  Endpoint: http://127.0.0.1:8000
  State: /home/USER/.local/state/cairn-install/trial/state.json
  Credential: /home/USER/.local/state/cairn-install/trial/instance/credentials/admin.token
Transcript: /home/USER/.local/state/cairn-install/trial/commands.log
```

`Status: verified` means the authenticated identity, the exact Attic bytes and
restart retention all passed. Cairn keeps running on the endpoint; continue
with the [client guide](clients.md) using the credential file it named. The
credential file is owner-only. Never paste it into a chat, an issue or a
terminal transcript.

Anything else is a failure. Read the reported problem, fix it, and run
`./cairn-install resume --name trial`; the transcript path printed on failure
holds the redacted command log.

## Manage the instance

```sh
./cairn-install ls                      # recorded installations, no live probe
./cairn-install status --name trial     # configuration, then recorded state JSON
./cairn-install resume --name trial     # continue after a fix or interruption
./cairn-install rollback --name trial   # stop owned resources, keep all data
./cairn-install blitz --name trial      # delete everything owned by "trial"
```

`rollback` preserves: it stops only what the installer owns and keeps
catalogue data, credentials and evidence, so a later `resume` restores the
same instance. `blitz` destroys: it permanently removes every file, container
and volume owned by that name, asks you to type the name to confirm, and cannot
be undone. If deletion is interrupted, run `blitz` again to finish it. Both are explained in
[guided installation](operations/guided-installation.md#preserving-rollback).

## MCP endpoint

The installed instance keeps serving after verification. To connect an MCP
client, follow the [client guide](clients.md#mcp-clients). The installer has set
`mcp.instructions_realm: "local"` in Cairn's configuration, so an agent that
connects to the memory endpoint is told which realm to use. An installation made
before v3.5.0 lacks it: see
[Tell agents which realm to use](operations/guided-installation.md#tell-agents-which-realm-to-use).
