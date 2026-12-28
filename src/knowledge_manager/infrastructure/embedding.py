"""Shared local BGE-M3 HTTP embedding client validating 1024-dim finite vectors."""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import httpx

from knowledge_manager.errors import DependencyNotReadyError


@dataclass(frozen=True, slots=True)
class EmbeddingBatchResult:
    vectors: list[list[float]]
    model_version: str
    dimensions: int


class EmbeddingClient:
    """HTTP client targeting the shared local BGE-M3 inference process."""

    def __init__(
        self,
        service_url: str,
        *,
        model_version: str = "BAAI/bge-m3",
        expected_dim: int = 1024,
        timeout_seconds: float = 30.0,
        max_batch_size: int = 32,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._service_url = service_url.rstrip("/")
        self._model_version = model_version
        self._expected_dim = expected_dim
        self._timeout_seconds = timeout_seconds
        self._max_batch_size = max(1, max_batch_size)
        self._client = http_client or httpx.Client(timeout=timeout_seconds)
        self._owns_client = http_client is None

    def embed_texts(
        self,
        texts: Sequence[str],
        *,
        priority: Literal["online", "batch"] = "online",
        deadline: float | None = None,
    ) -> EmbeddingBatchResult:
        if not texts:
            return EmbeddingBatchResult(vectors=[], model_version=self._model_version, dimensions=self._expected_dim)

        all_vectors: list[list[float]] = []
        resolved_model = self._model_version
        for start in range(0, len(texts), self._max_batch_size):
            batch = list(texts[start : start + self._max_batch_size])
            timeout = self._timeout_seconds
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DependencyNotReadyError("Embedding request budget exhausted")
                timeout = min(timeout, remaining)
            try:
                response = self._client.post(
                    f"{self._service_url}/embed",
                    json={"texts": batch, "priority": priority},
                    timeout=timeout,
                )
                response.raise_for_status()
                body = response.json()
            except httpx.HTTPError as exc:
                raise DependencyNotReadyError(f"Embedding service request failed: {type(exc).__name__}") from exc

            vectors = body.get("vectors")
            if not isinstance(vectors, list) or len(vectors) != len(batch):
                raise DependencyNotReadyError("Embedding service returned mismatched vector count")
            resolved_model = str(body.get("model_version") or self._model_version)
            for vec in vectors:
                if not isinstance(vec, list) or len(vec) != self._expected_dim:
                    raise DependencyNotReadyError(f"Embedding dimension mismatch; expected {self._expected_dim}")
                floats = [float(x) for x in vec]
                if not all(math.isfinite(x) for x in floats):
                    raise DependencyNotReadyError("Embedding vector contains NaN or Inf")
                all_vectors.append(floats)

        return EmbeddingBatchResult(
            vectors=all_vectors,
            model_version=resolved_model,
            dimensions=self._expected_dim,
        )

    def embed_query(self, text: str, *, deadline: float | None = None) -> tuple[list[float], str]:
        result = self.embed_texts([text], priority="online", deadline=deadline)
        return result.vectors[0], result.model_version

    def health(self) -> bool:
        try:
            response = self._client.get(f"{self._service_url}/health", timeout=min(self._timeout_seconds, 5.0))
            return response.status_code == 200
        except Exception:
            return False

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
