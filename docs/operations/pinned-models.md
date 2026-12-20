# Pinned provider models

The provider model Cairn's projection uses by default is a constant in
`src/cairn/projection/models.py`. It is not operator configuration: the
embedding model is part of the stored vector identity.

| Role | Constant | Model | Shutdown | Replacement | Checked |
|---|---|---|---|---|---|
| Fact and unit embeddings (the default PostgreSQL route) | `EMBEDDING_MODEL` | `text-embedding-3-small` | none announced | none | 21 Nov 2026 |

The default PostgreSQL route asks the provider for `EMBEDDING_MODEL` and keeps
the leading `EMBEDDING_DIMENSION` (1024) of its 1536 dimensions; its vectors
belong to `EMBEDDING_SPACE`. A route configured under `semantic:` with a
`base_url` names its own model, revision and dimensions instead, and is not
pinned here ([Cairn on PostgreSQL](postgres-store.md)). See
[semantic-fact-search.md](semantic-fact-search.md).

Source: the [OpenAI deprecations page](https://developers.openai.com/api/docs/deprecations).
"None announced" means the model is absent from that page. It is not a
guarantee: OpenAI gives at least six months' notice for generally available
models. The API also reports `shutdown_date` per model on
`GET /v1/models/<model>`; it returned none on 21 November 2026.

## Changing a model

1. Edit the constant and the table above in the same change.
2. Changing the model or dimension changes the embedding space and needs a
   re-embedding: bump `EMBEDDING_SPACE`, and a start then requires
   `rebuild-index`. Do not treat it as a swap.

## History

- Cairn v3.0.0 removes Graphiti, and with it the pinned LLM roles
  `LLM_MEDIUM_MODEL` (`gpt-6-luna`), `LLM_SMALL_MODEL` (`gpt-5.6-luna`) and
  their reasoning settings.
- 21 Nov 2026: `gpt-5.4-nano` (shutdown 1 April 2027, announced 1 Oct 2026)
  replaced by `gpt-6-luna` in v0.11.6.
- 10 Oct 2026: `gpt-4.1-nano` (shutdown 23 Oct 2026) replaced by `gpt-5.6-luna`.
