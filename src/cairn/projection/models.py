"""The provider models Cairn's projection pins, in one place.

Graphiti and the default PostgreSQL route keep their pinned embedding
model and width. A configured PostgreSQL route has its own recipe and
requires a rebuild when the embedding space changes. Graphiti's LLM roles retain
the split measured on a fixed evaluation corpus.

Retirement dates are tracked in ``docs/operations/pinned-models.md``; update
that table with any change here.
"""

import hashlib
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from cairn.runtime.config import CairnConfig

# Graphiti's medium role: extraction, and combined edge-dedup calls.
LLM_MEDIUM_MODEL = "gpt-6-luna"

# Graphiti's small role. The reranker inherits it but is never called: no Cairn
# path selects a cross-encoder config (_SEARCH_CONFIG reranks by RRF), and
# gpt-5.6-luna rejects OpenAIRerankerClient's request shape.
LLM_SMALL_MODEL = "gpt-5.6-luna"

# Reasoning effort. Every call runs with reasoning off except the combined
# edge-dedup call, which judges up to ten unrelated items in one answer: with
# reasoning off it retired unrelated facts and missed real contradictions, the
# more of those the more items shared the call (I-102).
LLM_REASONING = "none"
LLM_COMBINED_EDGE_REASONING = "low"

EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIMENSION = 1024
EMBEDDING_ENDPOINT = "https://api.openai.com/v1"
DEFAULT_RETRIEVE_SIMILARITY_FLOOR = 0.60

# The embedding space a stored PostgreSQL vector belongs to (design note 2,
# decision 9). These legacy strings and the resulting row hashes are pinned
# for the fixed provider recipes. Bump the space when a fixed recipe changes.
EMBEDDING_SPACE = "cairn.embedding-space/openai/text-embedding-3-small/1024/v1"
TEST_EMBEDDING_SPACE = "cairn.embedding-space/test/v1"


@dataclass(frozen=True, slots=True)
class EmbeddingRecipe:
    route: Literal["openai", "test", "compatible"]
    endpoint: str | None = field(repr=False)
    model: str = field(repr=False)
    model_revision: str = field(repr=False)
    response_model: str | None = field(repr=False)
    native_dimension: int
    dimension: int
    dimension_mode: Literal["exact", "leading"]
    query_prefix: str = field(repr=False)
    document_prefix: str = field(repr=False)
    max_input_bytes: int
    retrieve_similarity_floor: float = DEFAULT_RETRIEVE_SIMILARITY_FLOOR
    canonical_json: str = field(init=False, repr=False)
    sha256: str = field(init=False)
    space_sha256: str = field(init=False)

    def __post_init__(self) -> None:
        # The retrieve floor changes membership, never the vectors or hashes.
        provider = {
            "route": self.route,
            "endpoint": self.endpoint,
            "model": self.model,
            "model_revision": self.model_revision,
            "response_model": self.response_model,
            "native_dimension": self.native_dimension,
            "dimension": self.dimension,
            "dimension_mode": self.dimension_mode,
            "query_prefix": self.query_prefix,
            "document_prefix": self.document_prefix,
            "max_input_bytes": self.max_input_bytes,
            "conversion": "leading-or-exact;l2;float32/v1",
        }
        # Splitting and pooling affect the index representation independently.
        canonical_space = _canonical_json(
            {"version": "cairn.embedding-provider-recipe/v1", **provider}
        )
        canonical_recipe = _canonical_json(
            {
                "version": "cairn.embedding-recipe/v1",
                **provider,
                "split": "utf8-scalar-greedy/v1;clause-units/v5;query-lf-to-space/v1",
                "pooling": "utf8-byte-weighted-l2/v1",
            }
        )
        object.__setattr__(self, "canonical_json", canonical_recipe)
        object.__setattr__(
            self, "sha256", hashlib.sha256(canonical_recipe.encode()).hexdigest()
        )
        object.__setattr__(
            self, "space_sha256", hashlib.sha256(canonical_space.encode()).hexdigest()
        )

    @property
    def space(self) -> str:
        if self.route == "test":
            return TEST_EMBEDDING_SPACE
        if self.route == "openai":
            return EMBEDDING_SPACE
        return f"cairn.embedding-space/compatible/{self.space_sha256}/v1"


def _canonical_json(value: dict[str, object]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def resolve_embedding_recipe(config: "CairnConfig") -> EmbeddingRecipe:
    semantic = config.semantic
    if config.mode == "test" or semantic is None or semantic.base_url is None:
        deterministic = config.mode == "test"
        return EmbeddingRecipe(
            route="test" if deterministic else "openai",
            endpoint=None if deterministic else f"{EMBEDDING_ENDPOINT}/embeddings",
            model=EMBEDDING_MODEL,
            model_revision="v1",
            response_model=None if deterministic else EMBEDDING_MODEL,
            native_dimension=EMBEDDING_DIMENSION if deterministic else 1536,
            dimension=EMBEDDING_DIMENSION,
            dimension_mode="exact" if deterministic else "leading",
            query_prefix="",
            document_prefix="",
            max_input_bytes=2048,
        )
    assert semantic.model is not None and semantic.model_revision is not None
    assert semantic.native_dimension is not None and semantic.dimension is not None
    assert semantic.retrieve_similarity_floor is not None
    return EmbeddingRecipe(
        route="compatible",
        endpoint=f"{semantic.base_url}/embeddings",
        model=semantic.model,
        model_revision=semantic.model_revision,
        response_model=(
            semantic.response_model
            if "response_model" in semantic.model_fields_set
            else semantic.model
        ),
        native_dimension=semantic.native_dimension,
        dimension=semantic.dimension,
        dimension_mode=semantic.dimension_mode,
        query_prefix=semantic.query_prefix,
        document_prefix=semantic.document_prefix,
        max_input_bytes=semantic.max_input_bytes,
        retrieve_similarity_floor=semantic.retrieve_similarity_floor,
    )
