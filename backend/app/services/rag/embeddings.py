from __future__ import annotations

import asyncio
import hashlib
import math
import re
from collections.abc import Sequence
from functools import lru_cache
from typing import Literal, Protocol

from app.core.config import settings
from app.services.rag.errors import (
    EmbeddingConfigurationError,
    EmbeddingProviderError,
)

EmbeddingTask = Literal["document", "query"]

_TOKEN_PATTERN = re.compile(r"[a-z0-9]+")


class EmbeddingProvider(Protocol):
    model_name: str
    dimensions: int

    async def embed(
        self,
        texts: Sequence[str],
        *,
        task: EmbeddingTask,
    ) -> list[list[float]]: ...


class DeterministicEmbeddingProvider:
    """Fast, dependency-free provider for unit and integration tests."""

    def __init__(
        self,
        *,
        dimensions: int,
        model_name: str = "fake-deterministic-embedding",
    ) -> None:
        self.dimensions = dimensions
        self.model_name = model_name

    async def embed(
        self,
        texts: Sequence[str],
        *,
        task: EmbeddingTask,
    ) -> list[list[float]]:
        del task
        return [self._embed_one(text) for text in texts]

    def _embed_one(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        tokens = _TOKEN_PATTERN.findall(text.lower())
        if not tokens:
            tokens = [text]
        for token in tokens:
            digest = hashlib.blake2b(
                token.encode("utf-8"),
                digest_size=8,
            ).digest()
            index = int.from_bytes(digest, "big") % self.dimensions
            sign = 1.0 if digest[0] % 2 == 0 else -1.0
            vector[index] += sign
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0:
            vector[0] = 1.0
            return vector
        return [value / norm for value in vector]


class GoogleEmbeddingProvider:
    """Gemini embeddings with explicit output dimensionality."""

    def __init__(
        self,
        *,
        api_key: str | None,
        model_name: str,
        dimensions: int,
        timeout_seconds: float,
    ) -> None:
        if not api_key:
            raise EmbeddingConfigurationError(
                "GOOGLE_API_KEY is required for Google embeddings."
            )
        from google import genai
        from google.genai import types

        self.model_name = model_name
        self.dimensions = dimensions
        self._types = types
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=max(1, int(timeout_seconds * 1000))
            ),
        )

    async def embed(
        self,
        texts: Sequence[str],
        *,
        task: EmbeddingTask,
    ) -> list[list[float]]:
        task_type = (
            "RETRIEVAL_DOCUMENT" if task == "document" else "RETRIEVAL_QUERY"
        )
        response = await self._client.aio.models.embed_content(
            model=self.model_name,
            contents=list(texts),
            config=self._types.EmbedContentConfig(
                task_type=task_type,
                output_dimensionality=self.dimensions,
            ),
        )
        return [
            list(embedding.values or [])
            for embedding in (response.embeddings or [])
        ]


class EmbeddingService:
    """Batching, retries, timeouts, and dimension validation around a provider."""

    def __init__(
        self,
        provider: EmbeddingProvider,
        *,
        batch_size: int,
        timeout_seconds: float,
        max_retries: int,
    ) -> None:
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_retries < 0:
            raise ValueError("max_retries must not be negative")
        self.provider = provider
        self.batch_size = batch_size
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries

    @property
    def model_name(self) -> str:
        return self.provider.model_name

    @property
    def dimensions(self) -> int:
        return self.provider.dimensions

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._embed(texts, task="document")

    async def embed_query(self, text: str) -> list[float]:
        vectors = await self._embed([text], task="query")
        return vectors[0]

    async def _embed(
        self,
        texts: Sequence[str],
        *,
        task: EmbeddingTask,
    ) -> list[list[float]]:
        if any(not text.strip() for text in texts):
            raise ValueError("Embedding input must not be blank")

        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = list(texts[start : start + self.batch_size])
            vectors.extend(await self._embed_batch(batch, task=task))
        return vectors

    async def _embed_batch(
        self,
        batch: list[str],
        *,
        task: EmbeddingTask,
    ) -> list[list[float]]:
        last_error: BaseException | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await asyncio.wait_for(
                    self.provider.embed(batch, task=task),
                    timeout=self.timeout_seconds,
                )
                return self._validate_response(response, expected=len(batch))
            except EmbeddingConfigurationError:
                raise
            except TimeoutError as exc:
                last_error = exc
            except Exception as exc:  # noqa: BLE001 - normalized for retry safety
                last_error = exc

            if attempt < self.max_retries:
                await asyncio.sleep(0.25 * (2**attempt))

        raise EmbeddingProviderError(
            "Embedding provider failed after retries."
        ) from last_error

    def _validate_response(
        self,
        response: list[list[float]],
        *,
        expected: int,
    ) -> list[list[float]]:
        if len(response) != expected:
            raise EmbeddingProviderError(
                "Embedding provider returned an unexpected number of vectors."
            )
        validated: list[list[float]] = []
        for vector in response:
            if len(vector) != self.dimensions:
                raise EmbeddingConfigurationError(
                    "Embedding dimensions do not match the configured index."
                )
            converted = [float(value) for value in vector]
            if not converted or not all(
                math.isfinite(value) for value in converted
            ):
                raise EmbeddingProviderError(
                    "Embedding provider returned invalid vector values."
                )
            validated.append(converted)
        return validated


def build_embedding_provider() -> EmbeddingProvider:
    if settings.embedding_provider == "fake":
        return DeterministicEmbeddingProvider(
            dimensions=settings.embedding_dimensions,
            model_name=settings.embedding_model,
        )
    return GoogleEmbeddingProvider(
        api_key=settings.google_api_key,
        model_name=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        timeout_seconds=settings.embedding_timeout_seconds,
    )


@lru_cache(maxsize=1)
def get_embedding_service() -> EmbeddingService:
    return EmbeddingService(
        build_embedding_provider(),
        batch_size=settings.embedding_batch_size,
        timeout_seconds=settings.embedding_timeout_seconds,
        max_retries=settings.embedding_max_retries,
    )


__all__ = [
    "DeterministicEmbeddingProvider",
    "EmbeddingProvider",
    "EmbeddingService",
    "EmbeddingTask",
    "GoogleEmbeddingProvider",
    "build_embedding_provider",
    "get_embedding_service",
]
