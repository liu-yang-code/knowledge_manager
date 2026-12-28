"""Infrastructure adapters and shared low-level utilities."""

from knowledge_manager.infrastructure.checkpointer import CheckpointerManager
from knowledge_manager.infrastructure.db import (
    Base,
    JSONDict,
    PortableHalfVec,
    check_alembic_schema,
    check_database_ready,
    create_db_engine,
    create_session_factory,
    format_halfvec_literal,
    session_scope,
)
from knowledge_manager.infrastructure.embedding import EmbeddingBatchResult, EmbeddingClient
from knowledge_manager.infrastructure.llm import ChatModelFactory, ModelSpec
from knowledge_manager.infrastructure.neo4j import Neo4jClient
from knowledge_manager.infrastructure.redis import RedisClient
from knowledge_manager.infrastructure.rerank import RerankCandidateInput, RerankClient, RerankScoredItem
from knowledge_manager.infrastructure.storage import (
    LocalFileStorage,
    ObjectStorageProtocol,
    StoredObjectMeta,
    resolve_safe_path,
    sanitize_relative_path,
)
from knowledge_manager.infrastructure.text_norm import (
    estimate_tokens,
    normalize_question_text,
    sha256_bytes,
    sha256_text,
    truncate_to_chars,
)
from knowledge_manager.infrastructure.vision import VisionClient, VisionExtractionResult

__all__ = [
    "Base",
    "ChatModelFactory",
    "CheckpointerManager",
    "EmbeddingBatchResult",
    "EmbeddingClient",
    "JSONDict",
    "LocalFileStorage",
    "ModelSpec",
    "Neo4jClient",
    "ObjectStorageProtocol",
    "PortableHalfVec",
    "RedisClient",
    "RerankCandidateInput",
    "RerankClient",
    "RerankScoredItem",
    "StoredObjectMeta",
    "VisionClient",
    "VisionExtractionResult",
    "check_alembic_schema",
    "check_database_ready",
    "create_db_engine",
    "create_session_factory",
    "estimate_tokens",
    "format_halfvec_literal",
    "normalize_question_text",
    "resolve_safe_path",
    "sanitize_relative_path",
    "session_scope",
    "sha256_bytes",
    "sha256_text",
    "truncate_to_chars",
]
