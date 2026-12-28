"""LLM-assisted entity/relation triple extractor gated by outbound_graph_extract_enabled."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field

from knowledge_manager.config import RuntimeConfig
from knowledge_manager.infrastructure.llm import ChatModelFactory, ModelSpec

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ChunkInput:
    chunk_id: UUID
    document_id: UUID
    generation: int
    content: str


@dataclass(frozen=True, slots=True)
class ExtractedTriple:
    subject: str
    subject_type: str
    predicate: str
    object: str
    object_type: str
    chunk_id: UUID
    document_id: UUID
    generation: int
    excerpt: str
    extraction_version: str
    confidence: float | None = None


class _TripleDTO(BaseModel):
    model_config = ConfigDict(extra="ignore")
    subject: str = Field(..., min_length=1, max_length=128)
    subject_type: str = Field(default="concept", max_length=64)
    predicate: str = Field(..., min_length=1, max_length=128)
    object: str = Field(..., min_length=1, max_length=128)
    object_type: str = Field(default="concept", max_length=64)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class _TripleBatchDTO(BaseModel):
    model_config = ConfigDict(extra="ignore")
    triples: list[_TripleDTO] = Field(default_factory=list)


def _strip_code_fence(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            return "\n".join(lines[1:-1]).strip()
    return text


def extract_triples_from_chunks(
    llm_factory: ChatModelFactory | None,
    settings: RuntimeConfig,
    model_spec: ModelSpec | None,
    chunks: Sequence[ChunkInput],
    *,
    extraction_version: str = "v1",
) -> list[ExtractedTriple]:
    """Extract structured triples when outbound graph extraction is enabled."""
    if not settings.outbound_graph_extract_enabled:
        return []
    if llm_factory is None or model_spec is None or not chunks:
        return []

    try:
        chat_model = llm_factory.load_chat_model(
            model_spec,
            temperature=0.0,
            streaming=False,
            purpose="graph_extract",
            request_timeout_seconds=60.0,
        )
    except Exception as exc:
        logger.warning(
            "Graph extraction skipped: model unavailable",
            extra={"extra_data": {"error_type": type(exc).__name__}},
        )
        return []

    dedup: dict[tuple[str, str, str, UUID, str], ExtractedTriple] = {}
    for chunk in chunks:
        if not chunk.content.strip():
            continue
        messages = [
            SystemMessage(
                content=(
                    "You extract factual entity-relation triples from Chinese or English text. "
                    "Return strict JSON matching {\"triples\":[{\"subject\":\"...\",\"subject_type\":\"...\",\"predicate\":\"...\",\"object\":\"...\",\"object_type\":\"...\",\"confidence\":0.9}]}."
                )
            ),
            HumanMessage(content=chunk.content[:3000]),
        ]
        try:
            response = chat_model.invoke(messages)
            raw_text = response.content if isinstance(response.content, str) else str(response.content)
            parsed = _TripleBatchDTO.model_validate(json.loads(_strip_code_fence(raw_text)))
        except Exception as exc:
            logger.warning(
                "Graph triple extraction failed for chunk",
                extra={"extra_data": {"chunk_id": str(chunk.chunk_id), "error_type": type(exc).__name__}},
            )
            continue

        for item in parsed.triples:
            subj = item.subject.strip()
            pred = item.predicate.strip()
            obj = item.object.strip()
            if not subj or not pred or not obj:
                continue
            key = (subj.lower(), pred.lower(), obj.lower(), chunk.chunk_id, extraction_version)
            if key not in dedup:
                dedup[key] = ExtractedTriple(
                    subject=subj,
                    subject_type=(item.subject_type or "concept").strip()[:64],
                    predicate=pred,
                    object=obj,
                    object_type=(item.object_type or "concept").strip()[:64],
                    chunk_id=chunk.chunk_id,
                    document_id=chunk.document_id,
                    generation=chunk.generation,
                    excerpt=chunk.content[:240],
                    extraction_version=extraction_version,
                    confidence=item.confidence,
                )
    return list(dedup.values())
