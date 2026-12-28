"""DashScope TextReRank client with strict candidate limit and timeout handling."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import httpx

from knowledge_manager.errors import UpstreamRerankError


@dataclass(frozen=True, slots=True)
class RerankCandidateInput:
    candidate_id: str
    text: str


@dataclass(frozen=True, slots=True)
class RerankScoredItem:
    candidate_id: str
    score: float
    rank: int


class RerankClient:
    """Posts directly to the full RERANK_BASE_URL endpoint without appending paths."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        *,
        default_timeout_seconds: float = 30.0,
        max_candidates: int = 60,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._base_url = base_url
        self._api_key = api_key
        self._model = model
        self._default_timeout = default_timeout_seconds
        self._max_candidates = max_candidates
        self._client = http_client or httpx.Client(timeout=default_timeout_seconds)
        self._owns_client = http_client is None

    def rerank(
        self,
        query: str,
        candidates: Sequence[RerankCandidateInput],
        *,
        top_n: int = 10,
        timeout_seconds: float | None = None,
    ) -> list[RerankScoredItem]:
        if not candidates:
            return []
        if not self._api_key:
            raise UpstreamRerankError("Rerank API key is not configured")
        limited = list(candidates[: self._max_candidates])
        timeout = timeout_seconds if timeout_seconds is not None else self._default_timeout
        payload = {
            "model": self._model,
            "input": {
                "query": query,
                "documents": [item.text for item in limited],
            },
            "parameters": {
                "top_n": min(top_n, len(limited)),
                "return_documents": False,
            },
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            response = self._client.post(self._base_url, json=payload, headers=headers, timeout=timeout)
            response.raise_for_status()
            body = response.json()
        except Exception as exc:
            raise UpstreamRerankError(f"Rerank request failed: {type(exc).__name__}") from exc

        results = body.get("output", {}).get("results")
        if not isinstance(results, list):
            raise UpstreamRerankError("Rerank response missing output.results")
        scored: list[RerankScoredItem] = []
        for rank_idx, entry in enumerate(results, start=1):
            idx = entry.get("index")
            score = entry.get("relevance_score")
            if not isinstance(idx, int) or idx < 0 or idx >= len(limited) or score is None:
                continue
            scored.append(
                RerankScoredItem(
                    candidate_id=limited[idx].candidate_id,
                    score=float(score),
                    rank=rank_idx,
                )
            )
        scored.sort(key=lambda item: item.score, reverse=True)
        return [
            RerankScoredItem(candidate_id=item.candidate_id, score=item.score, rank=i)
            for i, item in enumerate(scored, start=1)
        ]

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
