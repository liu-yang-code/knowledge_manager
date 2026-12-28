"""Document scope resolution and live citation/source authorization re-verification."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from knowledge_manager.iam import Principal, build_document_acl_filter, filter_readable_document_ids
from knowledge_manager.knowledge.models import Document, KnowledgeBase


@dataclass(frozen=True, slots=True)
class DocumentScope:
    """Resolved knowledge base scope for retrieval, chat, FAQ, and graph queries."""

    mode: Literal["all_readable", "selection"]
    knowledge_base_ids: tuple[UUID, ...]
    empty: bool


@dataclass(frozen=True, slots=True)
class CitationCandidate:
    """Citation reference checked against live document status, generation, and ACL."""

    document_id: UUID
    chunk_id: UUID
    generation: int
    excerpt: str
    location: dict[str, Any]
    asset_id: UUID | None = None
    score: float | None = None


def resolve_read_scope(
    session: Session,
    *,
    principal: Principal,
    scope_mode: Literal["all_readable", "selection"],
    selected_kb_ids: Sequence[UUID] = (),
) -> DocumentScope:
    """Resolve requested scope without ever widening an unauthorized selection."""
    if scope_mode == "selection":
        unique_selected = list(dict.fromkeys(selected_kb_ids))
        if not unique_selected:
            return DocumentScope(mode="selection", knowledge_base_ids=(), empty=True)
        stmt = select(KnowledgeBase.id).where(
            KnowledgeBase.id.in_(unique_selected),
            KnowledgeBase.enabled.is_(True),
            KnowledgeBase.deleted_at.is_(None),
            select(Document.id)
            .where(
                Document.knowledge_base_id == KnowledgeBase.id,
                Document.enabled.is_(True),
                Document.active_generation.is_not(None),
                Document.deleted_at.is_(None),
                build_document_acl_filter(Document.id, principal),
            )
            .exists(),
        )
        allowed_ids = tuple(session.execute(stmt).scalars().all())
        return DocumentScope(mode="selection", knowledge_base_ids=allowed_ids, empty=len(allowed_ids) == 0)

    stmt = select(KnowledgeBase.id).where(KnowledgeBase.enabled.is_(True), KnowledgeBase.deleted_at.is_(None))
    all_enabled = tuple(session.execute(stmt).scalars().all())
    return DocumentScope(mode="all_readable", knowledge_base_ids=all_enabled, empty=len(all_enabled) == 0)


def verify_citations_access(
    session: Session,
    *,
    citations: Sequence[CitationCandidate],
    principal: Principal,
) -> tuple[list[CitationCandidate], bool]:
    """Filter citations to only active_generation matches currently readable by principal."""
    if not citations:
        return [], False
    doc_ids = list({c.document_id for c in citations})
    readable_ids = filter_readable_document_ids(session, doc_ids, principal)
    rows = session.execute(
        select(Document.id, Document.active_generation, Document.knowledge_base_id)
        .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
        .where(
            Document.id.in_(doc_ids),
            Document.enabled.is_(True),
            Document.deleted_at.is_(None),
            KnowledgeBase.enabled.is_(True),
            KnowledgeBase.deleted_at.is_(None),
        )
    ).all()
    active_gens = {row[0]: row[1] for row in rows}
    authorized: list[CitationCandidate] = []
    has_restricted = False
    for citation in citations:
        if citation.document_id not in readable_ids:
            has_restricted = True
            continue
        active_gen = active_gens.get(citation.document_id)
        if active_gen is None or active_gen != citation.generation:
            has_restricted = True
            continue
        authorized.append(citation)
    return authorized, has_restricted
