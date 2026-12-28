"""Hybrid retrieval service coordinating embeddings, ParadeDB BM25, ACL probes, RRF, and rerank."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID

from sqlalchemy.orm import Session

from knowledge_manager.config import RuntimeConfig
from knowledge_manager.iam import Principal
from knowledge_manager.infrastructure.embedding import EmbeddingClient
from knowledge_manager.infrastructure.neo4j import Neo4jClient
from knowledge_manager.infrastructure.rerank import RerankClient
from knowledge_manager.knowledge import DocumentScope, resolve_read_scope
from knowledge_manager.knowledge.models import Chunk
from knowledge_manager.retrieval import repository as repo
from knowledge_manager.retrieval.fusion import fuse_rrf_and_graph, rerank_or_fallback


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    chunk_id: UUID
    document_id: UUID
    knowledge_base_id: UUID
    generation: int
    title: str
    content: str
    excerpt: str
    location: dict[str, Any]
    asset_id: UUID | None
    score: float
    rerank_score: float | None
    channels: tuple[str, ...]

    def to_citation_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "chunk_id": self.chunk_id,
            "generation": self.generation,
            "asset_id": self.asset_id,
            "excerpt": self.excerpt,
            "location": dict(self.location),
            "score": self.score,
        }


@dataclass(frozen=True, slots=True)
class RetrievalOutput:
    items: list[EvidenceItem]
    ranking_mode: Literal["rerank", "rrf"]
    max_rerank_score: float | None
    has_restricted: bool


class EvidenceRetrieverProtocol(Protocol):
    """Swappable retriever boundary (V1: ParadeDbHybridRetriever)."""

    def search(
        self,
        session: Session,
        *,
        principal: Principal,
        query: str,
        scope_mode: Literal["all_readable", "selection"],
        selected_kb_ids: Sequence[UUID] = (),
        top_k: int | None = None,
    ) -> RetrievalOutput: ...


def stage_generation_index(
    session: Session,
    embedding_client: EmbeddingClient,
    *,
    document_id: UUID,
    generation: int,
    chunks: Sequence[Chunk],
) -> int:
    """Embed and persist dense vectors for all chunks of a staged document generation."""
    if not chunks:
        return 0
    texts = [ch.content for ch in chunks]
    batch = embedding_client.embed_texts(texts, priority="batch")
    items = [
        (ch.id, document_id, generation, batch.model_version, vec)
        for ch, vec in zip(chunks, batch.vectors)
    ]
    return repo.insert_embeddings(session, items)


def upsert_chunk_embedding(
    session: Session,
    embedding_client: EmbeddingClient,
    *,
    chunk_id: UUID,
    document_id: UUID,
    generation: int,
    content: str,
) -> None:
    """Embed and store a single manually created/updated chunk vector."""
    batch = embedding_client.embed_texts([content], priority="online")
    repo.insert_embeddings(
        session,
        [(chunk_id, document_id, generation, batch.model_version, batch.vectors[0])],
    )


def delete_chunk_embedding(session: Session, chunk_id: UUID) -> int:
    """Remove embedding vector for a deleted chunk."""
    return repo.delete_embedding_by_chunk(session, chunk_id)


def delete_generation_index(session: Session, *, document_id: UUID, generation: int) -> int:
    """Remove embeddings belonging to an obsolete or deleted document generation."""
    return repo.delete_embeddings_by_generation(session, document_id=document_id, generation=generation)


def _collect_graph_chunk_hits(
    session: Session,
    neo4j_client: Neo4jClient | None,
    *,
    principal: Principal,
    scope: DocumentScope,
    query: str,
    limit: int = 10,
) -> list[repo.RawHit]:
    if neo4j_client is None or scope.empty:
        return []
    try:
        from knowledge_manager.graph import query_graph_evidence
        from knowledge_manager.knowledge.models import Document

        triples, _ = query_graph_evidence(
            session,
            neo4j_client,
            principal=principal,
            scope=scope,
            query=query,
            limit=limit,
        )
        chunk_ids = list({t.source_chunk_id for t in triples if t.source_chunk_id is not None})
        if not chunk_ids:
            return []
        from sqlalchemy import select

        rows = session.execute(
            select(
                Chunk.id,
                Chunk.document_id,
                Document.knowledge_base_id,
                Chunk.generation,
                Document.title,
                Chunk.content,
                Chunk.asset_id,
                Chunk.page,
                Chunk.section,
                Chunk.start_offset,
                Chunk.end_offset,
            )
            .join(Document, Document.id == Chunk.document_id)
            .where(Chunk.id.in_(chunk_ids))
        ).all()
        return [
            repo.RawHit(
                chunk_id=row.id,
                document_id=row.document_id,
                knowledge_base_id=row.knowledge_base_id,
                generation=int(row.generation),
                title=row.title,
                content=row.content,
                asset_id=row.asset_id,
                page=row.page,
                section=row.section,
                start_offset=row.start_offset,
                end_offset=row.end_offset,
                score=1.0,
                channel="graph",
            )
            for row in rows
        ]
    except Exception:
        return []


def search_evidence(
    session: Session,
    embedding_client: EmbeddingClient,
    rerank_client: RerankClient | None,
    *,
    settings: RuntimeConfig,
    principal: Principal,
    query: str,
    scope_mode: Literal["all_readable", "selection"] = "all_readable",
    selected_kb_ids: Sequence[UUID] = (),
    top_k: int | None = None,
    neo4j_client: Neo4jClient | None = None,
    enable_graph: bool = True,
) -> RetrievalOutput:
    """Execute ACL-guarded hybrid retrieval with RRF fusion, rerank fallback, and restricted probe."""
    cleaned = query.strip()
    if not cleaned:
        return RetrievalOutput(items=[], ranking_mode="rrf", max_rerank_score=None, has_restricted=False)

    query_vec, model_version = embedding_client.embed_query(cleaned)
    scope = resolve_read_scope(
        session,
        principal=principal,
        scope_mode=scope_mode,
        selected_kb_ids=selected_kb_ids,
    )
    probe_kb_ids = list(dict.fromkeys(selected_kb_ids)) if scope_mode == "selection" else None
    has_restricted = repo.probe_restricted_exists(
        session,
        query_vector=query_vec,
        model_version=model_version,
        query_text=cleaned,
        principal=principal,
        probe_kb_ids=probe_kb_ids,
        vector_threshold=settings.retrieval.vector_threshold,
        keyword_threshold=settings.retrieval.keyword_threshold,
    )
    if scope.empty:
        return RetrievalOutput(
            items=[],
            ranking_mode="rrf",
            max_rerank_score=None,
            has_restricted=has_restricted,
        )

    vec_hits = repo.query_vector_candidates(
        session,
        query_vector=query_vec,
        model_version=model_version,
        principal=principal,
        scope=scope,
        top_k=settings.retrieval.vector_top_k,
        threshold=settings.retrieval.vector_threshold,
    )
    bm25_hits = repo.query_bm25_candidates(
        session,
        query_text=cleaned,
        principal=principal,
        scope=scope,
        top_k=settings.retrieval.keyword_top_k,
        threshold=settings.retrieval.keyword_threshold,
    )
    graph_hits = (
        _collect_graph_chunk_hits(
            session,
            neo4j_client,
            principal=principal,
            scope=scope,
            query=cleaned,
            limit=10,
        )
        if enable_graph
        else []
    )

    fused = fuse_rrf_and_graph(
        vec_hits,
        bm25_hits,
        graph_hits,
        rrf_k=settings.retrieval.rrf_k,
        vector_weight=settings.retrieval.rrf_vector_weight,
        keyword_weight=settings.retrieval.rrf_keyword_weight,
        max_candidates=settings.retrieval.rerank_max_candidates,
    )
    effective_top_k = top_k if top_k is not None else settings.retrieval.rerank_top_k
    ranked, ranking_mode, max_rerank_score = rerank_or_fallback(
        rerank_client,
        query=cleaned,
        candidates=fused,
        top_k=effective_top_k,
        timeout_seconds=float(settings.retrieval.rerank_timeout_seconds),
    )
    items = [
        EvidenceItem(
            chunk_id=ev.candidate.chunk_id,
            document_id=ev.candidate.document_id,
            knowledge_base_id=ev.candidate.knowledge_base_id,
            generation=ev.candidate.generation,
            title=ev.candidate.title,
            content=ev.candidate.content,
            excerpt=ev.candidate.content[:320],
            location={
                "page": ev.candidate.page,
                "section": ev.candidate.section,
                "start_offset": ev.candidate.start_offset,
                "end_offset": ev.candidate.end_offset,
            },
            asset_id=ev.candidate.asset_id,
            score=ev.score,
            rerank_score=ev.rerank_score,
            channels=ev.candidate.channels,
        )
        for ev in ranked
    ]
    return RetrievalOutput(
        items=items,
        ranking_mode=ranking_mode,
        max_rerank_score=max_rerank_score,
        has_restricted=has_restricted,
    )


class ParadeDbHybridRetriever:
    """Default V1 hybrid retriever bound to infrastructure clients."""

    def __init__(
        self,
        embedding_client: EmbeddingClient,
        rerank_client: RerankClient | None,
        settings: RuntimeConfig,
        *,
        neo4j_client: Neo4jClient | None = None,
    ) -> None:
        self._embedding = embedding_client
        self._rerank = rerank_client
        self._settings = settings
        self._neo4j = neo4j_client

    def search(
        self,
        session: Session,
        *,
        principal: Principal,
        query: str,
        scope_mode: Literal["all_readable", "selection"],
        selected_kb_ids: Sequence[UUID] = (),
        top_k: int | None = None,
    ) -> RetrievalOutput:
        return search_evidence(
            session,
            self._embedding,
            self._rerank,
            settings=self._settings,
            principal=principal,
            query=query,
            scope_mode=scope_mode,
            selected_kb_ids=selected_kb_ids,
            top_k=top_k,
            neo4j_client=self._neo4j,
        )
