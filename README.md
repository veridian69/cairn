<p align="center">
  <img src="docs/assets/hero-dark.png#gh-dark-mode-only" alt="Cairn — Small steps. Solid foundations. A balanced cairn above a mountain lake at sunset." width="100%">
  <img src="docs/assets/hero-light.png#gh-light-mode-only" alt="Cairn — Small steps. Solid foundations. A balanced cairn above a mountain lake at sunset." width="100%">
</p>

<h1 align="center">Cairn</h1>

<p align="center">
  <b>Change agents. Keep the record.</b><br>
  Self-hosted memory for people and AI agents.
</p>

<p align="center">
  <a href="docs/releases/v3.3.0.md"><img alt="Release v3.3.0" src="https://img.shields.io/badge/release-v3.3.0-b68235"></a>
  <a href="LICENSE.md"><img alt="Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-555"></a>
</p>

**Continue the work.** Recall saved decisions, plans and observations across sessions and agents.  
**Challenge the claim.** Every claim carries who said it; corrections keep the earlier record; a disagreement keeps both sides.  
**Control access.** Scope, grants and classification are checked on every read and write.

Semantic search is optional. Agents must explicitly save context; Cairn does not silently capture conversations.

## See it happen

![A deepdiff bug passes from Val (Codex) to Spike (Claude) through Cairn. Spike disputes an incomplete fix, an independent verifier validates Spike's fix, and a fresh Claude session uses Cairn to write the pull request text.](docs/assets/cairn-real-work-demo.gif)

**A handover that includes the mistakes.** Val (Codex) records an incomplete fix for a real deepdiff bug. Spike (Claude) picks the work up through Cairn and disputes it. An independent verifier tests both fixes and validates Spike's. A fresh Claude session then uses Cairn to write the pull request text.

**91-second edited demo** · [Full transcript](docs/cairn-real-work-demo/transcript.md) · [Evidence and checks](docs/cairn-real-work-demo.md)

<sub>Real tool calls on a disposable instance. Headings and summaries are written for the edit; excerpts are verbatim and labelled; waiting time is shortened.</sub>

Minimal mechanism demos: [a fresh-session correction in five minutes](docs/fresh-session-correction-demo.md) · [a correction with Garden and Attic](docs/cairn-attic-garden-correction-demo.md) · [a plan checked against its Attic source](docs/cairn-attic-garden-demo.md)

**Try it:** [run the quickstart](docs/quickstart.md) — one Attic-only Docker installation, no OpenAI API key; `blitz` removes it.

## Install

The guided installer explains each stage, verifies the result, and can resume, roll back or remove what it installed. Run it from the root of a checkout of this repository on Linux `x86_64`. The public repository on GitHub, [veridian69/cairn](https://github.com/veridian69/cairn), is the distribution source; record the revision you install from.

```sh
git clone https://github.com/veridian69/cairn.git
cd cairn
git rev-parse HEAD
./cairn-install
```

It asks for a name and a port and installs one Docker Compose project. **New here?** Follow the [quickstart](docs/quickstart.md) — Attic-only memory, no OpenAI key; `blitz` removes it.

<sub>To install a specific release, check out its tag after cloning and record that revision instead.</sub>

Cairn v3.0.0 drops Kubernetes, native and other no-Docker deployments, macOS
support, SQLite, Graphiti and FalkorDB. Running v2? Follow the
[upgrade guide](docs/install.md#upgrade-from-cairn-v2).

<details>
<summary><b>Pick your path</b> — guided, or your own Compose project</summary>

<br>

| Path | For | Garden | Guide |
|---|---|---|---|
| Guided installer | Compose on a single host, installed and verified for you | ✓ | [Quickstart](docs/quickstart.md) |
| Your own Compose deployment | The same containers operated by you, with semantic search | no | [Step-by-step guide](docs/operations/compose-deployment.md) |

The installer's disposable and native modes, and the old manual procedures on SQLite, were removed in v3.0.0; Docker Compose on PostgreSQL is the only way to run Cairn.

**Platform notes.** The source launcher accepts host Python 3.12–3.14; Cairn's locked managed application runtime and container use Python 3.14. The installer supports Linux only: **macOS is not supported**, nor is Garden on macOS. Native Windows support is limited to the `cairn-mcp` STDIO relay for Codex ([setup](cairn-mcp/WINDOWS.md)).

Full flag, stage and recovery reference: [guided installer](docs/operations/guided-installation.md).

</details>

### Then, day to day

```sh
uv sync --locked
uv run --locked cairn-memory --profile ./memory-profile.json check
uv run --locked cairn-memory --profile ./memory-profile.json arrive <<'JSON'
{"query":"Current decisions and unfinished work"}
JSON
```

`cairn-memory` is explicit by design: a strict JSON [connection profile](docs/memory-connection-profiles.md) fixes the endpoint, instance, scope, classification and credential file. It never discovers credentials and keeps no local transcript. See the [everyday command guide](docs/everyday-memory.md).

## How it fits together

Two compatible API families over one catalogue: custody and administration at REST `/v1` and MCP `/v1/mcp`, and the conversation-oriented memory API at REST `/memory/v2` and MCP `/memory/v2/mcp` — arrival briefings, recall, history, remembering, correction, disagreement, suggestions, proposals and connection diagnosis.

<details>
<summary><b>Architecture diagram</b></summary>

<br>

```mermaid
flowchart LR
    C[Clients and agent hosts] --> T{REST or MCP}
    T --> A[Scope, grant and classification checks]
    A --> S[Cairn authority]
    S --> Q[(PostgreSQL catalogue)]
    S --> E[Hash-chained audit]
    Q --> O[Durable outboxes]
    O -. optional .-> V[Evidence adapter]
    O -. optional .-> P[Semantic projection]
    P -. candidates .-> S
```

Generated contracts define the wire surface: [memory OpenAPI](contracts/cairn-memory-openapi-v2.json) · [memory MCP tools](contracts/cairn-memory-mcp-tools-v2.json) · [`/v1` OpenAPI](contracts/cairn-openapi-v1.json) · [`/v1` MCP tools](contracts/cairn-mcp-tools-v1.json).

</details>

<details>
<summary><b>Operational boundaries</b> — read before you deploy</summary>

<br>

- One serving process per catalogue. An omitted or null PostgreSQL `store:` is refused with `store_required`.
- When enabled, the Attic stores exact evidence in PostgreSQL's `cairn.attic_payloads` table.
- The listener is plain HTTP. Terminate TLS and rate-limit at a reverse proxy or ingress before it leaves numeric loopback.
- Bearer credentials live in owner-only files. The memory API never issues or discovers them; `/v1` administration issues a credential to an admin and returns its plaintext once.
- Browser connectors (claude.ai, ChatGPT) reach Cairn only through `cairn-edge` behind Cloudflare Access. The edge maps each inbound path to its own principal and holds that principal's credential, so nothing at the edge becomes a principal silently.
- Recalled text is attributed, **untrusted** data. It must never become system or developer instructions.
- Docker Compose is the supported shape. The Kubernetes deployment path, including its OpenShift overlay, was removed in v3.0.0 because it ran on SQLite only; Cairn v2.0.x keeps it ([details](docs/install.md#kubernetes-deployment-was-removed)).
- This repository claims no published container image; deploy from a trusted checkout or a separately reviewed digest.

</details>

## Further reading

[Client guide](docs/clients.md) · [Shared-memory guide](docs/shared-memory.md) · [Python client](docs/shared-memory-client.md) · [Restart-safe sessions](docs/durable-sessions.md) · [Host workflows](docs/host-memory-workflows.md) · [Memory suggestions](docs/memory-suggestions.md) · [Semantic fact search](docs/operations/semantic-fact-search.md) · [v0.1 contract](docs/specs/cairn-v0.1-contract.md) · [Deployment](docs/operations/deployment.md) · [Backup and restore](docs/operations/backup-restore.md) · [Local MCP relay](cairn-mcp/README.md) · [Edge for browser connectors](docs/operations/cairn-edge.md) · [Garden agent chat](docs/garden.md)

## Development

```sh
uv sync --locked
make check
```

The locked gate covers formatting, linting, typing, tests, generated contracts, Compose configuration and dependency audit. Its PostgreSQL tests need a running local Docker daemon and the pinned test image, pulled once with `docker --host unix:///var/run/docker.sock pull pgvector/pgvector@sha256:b513c48566e4777cd3370451400000c78eda6a08131d68f4c31d4a76f27bd8fd`; without them `make check` fails rather than skipping. The hosted check runs on demand: **Actions → Check → Run workflow**, or `gh workflow run check.yml --ref BRANCH`. GitHub excludes the marked Bubblewrap/namespace tests and says so in the run summary — run `make check` locally for the complete suite.

[Contributing](CONTRIBUTING.md) · [Security reporting](SECURITY.md) · [v3.3.0 release notes](docs/releases/v3.3.0.md)

Apache-2.0 ([license](LICENSE.md) · [notices](NOTICE.md)). Cairn is the memory service behind [Drystane](https://github.com/veridian69/drystane), the control plane that prompted its design.

<p align="center">
  <img src="docs/assets/logo-dark.png#gh-dark-mode-only" alt="Cairn" width="140">
  <img src="docs/assets/logo-light.png#gh-light-mode-only" alt="Cairn" width="140">
</p>

<p align="center"><sub>Built by Jon, Val and Spike, with a little support from Zen.</sub></p>

