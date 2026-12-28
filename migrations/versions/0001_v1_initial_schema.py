"""Create V1 initial public schema and PostgreSQL BM25/HNSW vector indexes.

Revision ID: 0001_v1_initial_schema
Revises:
Create Date: 2026-12-28 19:20:00+00:00
"""

from __future__ import annotations

from alembic import op

import knowledge_manager.agent.models  # noqa: F401
import knowledge_manager.analytics.models  # noqa: F401
import knowledge_manager.automation.models  # noqa: F401
import knowledge_manager.chat.models  # noqa: F401
import knowledge_manager.faq.models  # noqa: F401
import knowledge_manager.gaps.models  # noqa: F401
import knowledge_manager.graph.models  # noqa: F401
import knowledge_manager.iam.models  # noqa: F401
import knowledge_manager.idempotency  # noqa: F401
import knowledge_manager.ingest.models  # noqa: F401
import knowledge_manager.knowledge.models  # noqa: F401
import knowledge_manager.outbox  # noqa: F401
import knowledge_manager.retrieval.models  # noqa: F401
from knowledge_manager.infrastructure.db import Base

revision = "0001_v1_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind, checkfirst=True)

    if bind.dialect.name == "postgresql":
        op.execute(
            """
            CREATE INDEX IF NOT EXISTS ix_chunks_content_bm25
            ON chunks USING bm25 (id, content)
            WITH (
                key_field = 'id',
                text_fields = '{"content": {"tokenizer": {"type": "jieba"}}}'
            )
            """
        )
        op.execute(
            """
            CREATE INDEX IF NOT EXISTS ix_embeddings_halfvec_hnsw
            ON embeddings USING hnsw (embedding halfvec_cosine_ops)
            """
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_embeddings_halfvec_hnsw")
        op.execute("DROP INDEX IF EXISTS ix_chunks_content_bm25")
    Base.metadata.drop_all(bind=bind, checkfirst=True)
