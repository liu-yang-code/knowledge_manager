"""Reciprocal Rank Fusion (RRF) and graceful rerank fallback logic."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from knowledge_manager.errors import UpstreamRerankError
from knowledge_manager.infrastructure.rerank import RerankCandidateInput, RerankClient
from knowledge_manager.retrieval.repository import RawHit

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FusedCandidate:
    chunk_id: UUID
    document_id: UUID
    knowledge_base_id: UUID
    generation: int
    title: str
    content: str
    asset_id: UUID | None
    page: int | None
    section: str | None
    start_offset: int | None
    end_offset: int | None
    rrf_score: float
    channels: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class RankedEvidence:
    candidate: FusedCandidate
    score: float
    rerank_score: float | None
    ranking_mode: Literal["rerank", "rrf"]


def fuse_rrf_and_graph(
    vector_hits: Sequence[RawHit],
    bm25_hits: Sequence[RawHit],
    graph_hits: Sequence[RawHit] = (),
    *,
    rrf_k: int = 60,
    vector_weight: float = 0.7,
    keyword_weight: float = 0.3,
    graph_weight: float = 0.2,
    max_candidates: int = 60,
) -> list[FusedCandidate]:
    """Merge vector, BM25, and optional graph hits with weighted RRF deduplicated by chunk_id."""
    k = max(1, int(rrf_k))
    scores: dict[UUID, float] = {}
    meta: dict[UUID, RawHit] = {}
    channels: dict[UUID, list[str]] = {}

    def _add(hits: Sequence[RawHit], weight: float, label: str) -> None:
        for rank, hit in enumerate(hits, start=1):
            scores[hit.chunk_id] = scores.get(hit.chunk_id, 0.0) + weight * (1.0 / (k + rank))
            if hit.chunk_id not in meta:
                meta[hit.chunk_id] = hit
            ch_list = channels.setdefault(hit.chunk_id, [])
            if label not in ch_list:
                ch_list.append(label)

    _add(vector_hits, vector_weight, "vector")
    _add(bm25_hits, keyword_weight, "bm25")
    if graph_hits:
        _add(graph_hits, graph_weight, "graph")

    ranked_ids = sorted(scores.keys(), key=lambda cid: (-scores[cid], str(cid)))
    result: list[FusedCandidate] = []
    for cid in ranked_ids[: max(1, max_candidates)]:
        hit = meta[cid]
        result.append(
            FusedCandidate(
                chunk_id=hit.chunk_id,
                document_id=hit.document_id,
                knowledge_base_id=hit.knowledge_base_id,
                generation=hit.generation,
                title=hit.title,
                content=hit.content,
                asset_id=hit.asset_id,
                page=hit.page,
                section=hit.section,
                start_offset=hit.start_offset,
                end_offset=hit.end_offset,
                rrf_score=scores[cid],
                channels=tuple(channels[cid]),
            )
        )
    return result


def rerank_or_fallback(
    rerank_client: RerankClient | None,
    *,
    query: str,
    candidates: Sequence[FusedCandidate],
    top_k: int = 10,
    timeout_seconds: float = 30.0,
) -> tuple[list[RankedEvidence], Literal["rerank", "rrf"], float | None]:
    """Rerank fused candidates; on failure/timeout degrade to RRF with max_rerank_score=None."""
    if not candidates:
        return [], "rrf", None

    if rerank_client is None:
        return (
            [
                RankedEvidence(candidate=c, score=c.rrf_score, rerank_score=None, ranking_mode="rrf")
                for c in candidates[:top_k]
            ],
            "rrf",
            None,
        )

    rerank_inputs = [
        RerankCandidateInput(candidate_id=str(c.chunk_id), text=c.content)
        for c in candidates
    ]
    candidate_map = {str(c.chunk_id): c for c in candidates}
    try:
        scored = rerank_client.rerank(
            query,
            rerank_inputs,
            top_n=top_k,
            timeout_seconds=timeout_seconds,
        )
    except (UpstreamRerankError, Exception) as exc:
        logger.warning(
            "Rerank degraded to RRF order",
            extra={"extra_data": {"error_type": type(exc).__name__, "candidate_count": len(candidates)}},
        )
        return (
            [
                RankedEvidence(candidate=c, score=c.rrf_score, rerank_score=None, ranking_mode="rrf")
                for c in candidates[:top_k]
            ],
            "rrf",
            None,
        )

    if not scored:
        return (
            [
                RankedEvidence(candidate=c, score=c.rrf_score, rerank_score=None, ranking_mode="rrf")
                for c in candidates[:top_k]
            ],
            "rrf",
            None,
        )

    ranked: list[RankedEvidence] = []
    for item in scored[:top_k]:
        cand = candidate_map.get(item.candidate_id)
        if cand is None:
            continue
        ranked.append(
            RankedEvidence(
                candidate=cand,
                score=item.score,
                rerank_score=item.score,
                ranking_mode="rerank",
                )
        )
    if not ranked:
        return (
            [
                RankedEvidence(candidate=c, score=c.rrf_score, rerank_score=None, ranking_mode="rrf")
                for c in candidates[:top_k]
            ],
            "rrf",
            None,
        )
    max_score = max(ev.rerank_score for ev in ranked if ev.rerank_score is not None)
    return ranked, "rerank", max_score
