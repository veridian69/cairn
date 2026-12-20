"""Private fact-body representation: splitting, embedding and pooling.

Only derived vectors cross this internal seam. Bodies, vectors and provider
errors never appear in its closed failures or metadata.
"""

import hashlib
import json
import math
import struct
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any, Literal

from cairn.projection.embedding import BatchEmbedder, EmbeddingError
from cairn.projection.models import EMBEDDING_MODEL, EmbeddingRecipe

CHUNK_BYTES = 2048
BATCH_BYTES = 16384
BATCH_TEXTS = 32


class FactVectorError(Exception):
    def __init__(self, code: str = "fact_vector_invalid") -> None:
        self.code = code
        super().__init__(code)


class InvalidEmbeddingVector(FactVectorError):
    """An embedding failed result validation."""


def _hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def utf8_chunks(text: str, ceiling: int = CHUNK_BYTES) -> Iterator[str]:
    start, size = 0, 0
    for position, character in enumerate(text):
        try:
            length = len(character.encode("utf-8", "strict"))
        except UnicodeError:
            raise FactVectorError() from None
        if size + length > ceiling:
            yield text[start:position]
            start, size = position, 0
        size += length
    if size:
        yield text[start:]
    else:
        raise FactVectorError()


def _unit(vector: object, dimension: int) -> list[float]:
    if not isinstance(vector, list) or len(vector) != dimension:
        raise InvalidEmbeddingVector()
    if any(
        type(value) not in (int, float) or not math.isfinite(value) for value in vector
    ):
        raise InvalidEmbeddingVector()
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm == 0:
        raise InvalidEmbeddingVector()
    return [value / norm for value in vector]


def quantize_unit(vector: list[float], dimension: int) -> list[float]:
    stored = [
        struct.unpack("!f", struct.pack("!f", value))[0]
        for value in _unit(vector, dimension)
    ]
    _unit(stored, dimension)
    return stored


class FactRepresentation:
    def __init__(
        self,
        embedder: BatchEmbedder,
        *,
        recipe: EmbeddingRecipe | None = None,
        role: Literal["query", "document"] = "document",
        batch_limits: tuple[int, int] = (BATCH_TEXTS, BATCH_BYTES),
    ) -> None:
        self.embedder = embedder
        self.model = str(embedder.config.embedding_model)
        self.dimension = embedder.config.embedding_dim
        self.recipe = recipe
        self.prefix_bytes = 0
        self.chunk_bytes = CHUNK_BYTES
        if type(self.dimension) is not int:
            raise FactVectorError("fact_vector_model_unsupported")
        if recipe is None:
            valid = self.model == EMBEDDING_MODEL and 1 <= self.dimension <= 1536
        else:
            valid = (
                recipe.route == "compatible"
                and self.model == recipe.model
                and self.dimension == recipe.dimension
            )
            prefix = recipe.query_prefix if role == "query" else recipe.document_prefix
            self.prefix_bytes = len(prefix.encode("utf-8"))
            self.chunk_bytes = recipe.max_input_bytes - self.prefix_bytes
        if not valid:
            raise FactVectorError("fact_vector_model_unsupported")
        self.batch_texts, self.batch_bytes = batch_limits

    def metadata(self) -> dict[str, Any]:
        if self.recipe is not None:
            configured = {
                "version": "cairn.fact-vector/v2",
                "embedding_recipe_sha256": self.recipe.sha256,
            }
            return {**configured, "sha256": _hash(configured)}
        recipe = {
            "version": "cairn.fact-vector/v1",
            "model": self.model,
            "dimension": self.dimension,
            "dimension_truncation": "leading dimensions",
            "encoding": "UTF-8 strict; no normalisation",
            "tokenizer": "none; utf8-byte-upper-bound/v1",
            "chunk_bytes": CHUNK_BYTES,
            "batch_bytes": BATCH_BYTES,
            "batch_texts": BATCH_TEXTS,
            "split": "greedy longest Unicode-scalar prefix; no overlap",
            "pool": "L2 each chunk; UTF-8-byte-weighted float64 mean; L2 pooled; float32 quantisation",
        }
        return {**recipe, "sha256": _hash(recipe)}

    def fingerprint(self, body: str) -> str:
        return _hash(
            {
                "representation": self.metadata()["sha256"],
                "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            }
        )

    async def embed_text(
        self, text: str, *, deadline: float | None = None
    ) -> list[float]:
        return [
            vector async for _, vector in self.embed_many([text], deadline=deadline)
        ][0]

    async def embed_many(
        self, texts: Sequence[str], *, deadline: float | None = None
    ) -> AsyncIterator[tuple[int, list[float]]]:
        def entries() -> Iterator[tuple[int, str, bool]]:
            for index, text in enumerate(texts):
                chunks = iter(utf8_chunks(text, self.chunk_bytes))
                current = next(chunks)
                for following in chunks:
                    yield index, current, False
                    current = following
                yield index, current, True

        accumulator = [0.0] * self.dimension
        weight = 0
        async for index, text, final, vector in self._embed_entries(
            entries(), deadline=deadline
        ):
            size = len(text.encode("utf-8"))
            for axis, value in enumerate(vector):
                accumulator[axis] += size * value
            weight += size
            if final:
                yield (
                    index,
                    quantize_unit(
                        [value / weight for value in accumulator], self.dimension
                    ),
                )
                accumulator, weight = [0.0] * self.dimension, 0

    async def embed_chunks(self, texts: Sequence[str]) -> AsyncIterator[list[float]]:
        """Validated units for existing base inputs and private bridge inputs."""
        entries = ((index, text, True) for index, text in enumerate(texts))
        async for _, _, _, vector in self._embed_entries(entries):
            yield vector

    async def _embed_entries(
        self, entries: Iterator[tuple[int, str, bool]], *, deadline: float | None = None
    ) -> AsyncIterator[tuple[int, str, bool, list[float]]]:
        def batches() -> Iterator[list[tuple[int, str, bool]]]:
            batch: list[tuple[int, str, bool]] = []
            size = 0
            for entry in entries:
                length = len(entry[1].encode("utf-8"))
                if not 1 <= length <= self.chunk_bytes:
                    raise FactVectorError()
                prefixed_length = length + self.prefix_bytes
                if batch and (
                    len(batch) == self.batch_texts
                    or size + prefixed_length > self.batch_bytes
                ):
                    yield batch
                    batch, size = [], 0
                batch.append(entry)
                size += prefixed_length
            if batch:
                yield batch

        for batch in batches():
            if deadline is not None and time.monotonic() >= deadline:
                raise EmbeddingError("embedding_unavailable")
            vectors = await self.embedder.create_batch([text for _, text, _ in batch])
            if not isinstance(vectors, list) or len(vectors) != len(batch):
                raise InvalidEmbeddingVector()
            # Validate every result before yielding any completed fact in this batch.
            units = [_unit(vector, self.dimension) for vector in vectors]
            for (index, text, final), vector in zip(batch, units, strict=True):
                yield index, text, final, vector
