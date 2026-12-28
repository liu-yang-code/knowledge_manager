"""Single-owner four-dimensional document ACL predicate and visibility helpers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Boolean, ColumnElement, DateTime, Integer, Uuid, and_, column, exists, or_, select, table, text
from sqlalchemy.orm import Session

from knowledge_manager.iam.models import Department, DocumentPermission

_DOCUMENTS_TABLE = table(
    "documents",
    column("id", Uuid(as_uuid=True)),
    column("enabled", Boolean),
    column("active_generation", Integer),
    column("deleted_at", DateTime(timezone=True)),
)


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated user context carrying resolved departments, roles, and API permissions."""

    user_id: UUID
    username: str
    display_name: str
    department_id: UUID | None
    ancestor_department_ids: tuple[UUID, ...]
    role_ids: tuple[UUID, ...]
    role_names: tuple[str, ...]
    permission_keys: frozenset[str]
    session_id: UUID | None = None


def resolve_ancestor_department_ids(session: Session, department_id: UUID | None) -> tuple[UUID, ...]:
    """Return the department and all its ancestors (cycle-safe depth <= 64)."""
    if department_id is None:
        return ()

    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        rows = session.execute(
            text(
                "WITH RECURSIVE dept_chain AS ("
                " SELECT id, parent_id, 0 AS depth FROM departments WHERE id = :dept_id AND deleted_at IS NULL"
                " UNION ALL"
                " SELECT d.id, d.parent_id, dc.depth + 1 FROM departments d"
                " INNER JOIN dept_chain dc ON d.id = dc.parent_id"
                " WHERE dc.depth < 64 AND d.deleted_at IS NULL"
                ") SELECT DISTINCT id FROM dept_chain"
            ),
            {"dept_id": department_id},
        ).all()
        return tuple(UUID(str(row[0])) for row in rows)

    visited: set[UUID] = set()
    chain: list[UUID] = []
    current_id: UUID | None = department_id
    depth = 0
    while current_id is not None and current_id not in visited and depth < 64:
        visited.add(current_id)
        dept = session.execute(
            select(Department.id, Department.parent_id).where(
                Department.id == current_id,
                Department.deleted_at.is_(None),
            )
        ).first()
        if dept is None:
            break
        chain.append(dept[0])
        current_id = dept[1]
        depth += 1
    return tuple(chain)


def build_document_acl_filter(doc_id_col: ColumnElement[UUID], principal: Principal) -> ColumnElement[bool]:
    """Build the canonical four-dimensional SQL EXISTS predicate for document readability."""
    branches: list[ColumnElement[bool]] = [
        DocumentPermission.scope_type == "global",
        and_(DocumentPermission.scope_type == "user", DocumentPermission.user_id == principal.user_id),
    ]
    if principal.ancestor_department_ids:
        branches.append(
            and_(
                DocumentPermission.scope_type == "department",
                DocumentPermission.department_id.in_(principal.ancestor_department_ids),
            )
        )
    if principal.role_ids:
        branches.append(
            and_(
                DocumentPermission.scope_type == "role",
                DocumentPermission.role_id.in_(principal.role_ids),
            )
        )
    return exists(select(1).where(DocumentPermission.document_id == doc_id_col, or_(*branches)))


def filter_readable_document_ids(
    session: Session,
    document_ids: Sequence[UUID],
    principal: Principal,
) -> set[UUID]:
    """Batch-verify which document IDs are active, enabled, non-deleted, and ACL-readable."""
    unique_ids = list(dict.fromkeys(document_ids))
    if not unique_ids:
        return set()
    stmt = select(_DOCUMENTS_TABLE.c.id).where(
        _DOCUMENTS_TABLE.c.id.in_(unique_ids),
        _DOCUMENTS_TABLE.c.enabled.is_(True),
        _DOCUMENTS_TABLE.c.active_generation.is_not(None),
        _DOCUMENTS_TABLE.c.deleted_at.is_(None),
        build_document_acl_filter(_DOCUMENTS_TABLE.c.id, principal),
    )
    rows = session.execute(stmt).all()
    return {row[0] if isinstance(row[0], UUID) else UUID(str(row[0])) for row in rows}


def is_document_readable(session: Session, document_id: UUID, principal: Principal) -> bool:
    """Return True iff the single document is active, enabled, non-deleted, and ACL-readable."""
    return document_id in filter_readable_document_ids(session, [document_id], principal)
