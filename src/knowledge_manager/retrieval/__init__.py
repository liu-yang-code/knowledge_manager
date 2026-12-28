"""Public API for the hybrid retrieval and rerank domain."""

from knowledge_manager.retrieval.fusion import FusedCandidate, RankedEvidence, fuse_rrf_and_graph, rerank_or_fallback
from knowledge_manager.retrieval.service import (
    EvidenceItem,
    EvidenceRetrieverProtocol,
    ParadeDbHybridRetriever,
    RetrievalOutput,
    delete_chunk_embedding,
    delete_generation_index,
    search_evidence,
    stage_generation_index,
    upsert_chunk_embedding,
)

__all__ = [
    "EvidenceItem",
    "EvidenceRetrieverProtocol",
    "FusedCandidate",
    "ParadeDbHybridRetriever",
    "RankedEvidence",
    "RetrievalOutput",
    "delete_chunk_embedding",
    "delete_generation_index",
    "fuse_rrf_and_graph",
    "rerank_or_fallback",
    "search_evidence",
    "stage_generation_index",
    "upsert_chunk_embedding",
]
