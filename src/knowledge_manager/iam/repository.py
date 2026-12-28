"""SQLAlchemy repository for IAM tables."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from knowledge_manager.errors import BusinessValidationError
from knowledge_manager.iam.models import (
    AuthSession,
    Department,
    DocumentAclVersion,
    DocumentPermission,
    Permission,
    Role,
    RolePermission,
    User,
    UserRole,
)


def list_departments_rows(
    session: Session,
    *,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[Department]:
    stmt = select(Department).where(Department.deleted_at.is_(None))
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                Department.created_at > cursor_created_at,
                (Department.created_at == cursor_created_at) & (Department.id > cursor_id),
            )
        )
    stmt = stmt.order_by(Department.created_at.asc(), Department.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_department_by_id(session: Session, department_id: UUID) -> Department | None:
    return session.execute(
        select(Department).where(Department.id == department_id, Department.deleted_at.is_(None))
    ).scalar_one_or_none()


def assert_no_department_cycle(
    session: Session,
    *,
    department_id: UUID,
    new_parent_id: UUID | None,
) -> None:
    if new_parent_id is None:
        return
    if new_parent_id == department_id:
        raise BusinessValidationError("Department cannot be its own parent")
    visited: set[UUID] = {department_id}
    current: UUID | None = new_parent_id
    depth = 0
    while current is not None and depth < 64:
        if current in visited:
            raise BusinessValidationError("Department parent assignment would create a cycle")
        visited.add(current)
        parent = session.execute(
            select(Department.parent_id).where(Department.id == current, Department.deleted_at.is_(None))
        ).scalar_one_or_none()
        current = parent
        depth += 1


def count_department_children(session: Session, department_id: UUID) -> int:
    return int(
        session.execute(
            select(func.count()).select_from(Department).where(
                Department.parent_id == department_id,
                Department.deleted_at.is_(None),
            )
        ).scalar_one()
    )


def count_department_users(session: Session, department_id: UUID) -> int:
    return int(
        session.execute(
            select(func.count()).select_from(User).where(
                User.department_id == department_id,
                User.deleted_at.is_(None),
            )
        ).scalar_one()
    )


def list_roles_rows(
    session: Session,
    *,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[Role]:
    stmt = select(Role)
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                Role.created_at > cursor_created_at,
                (Role.created_at == cursor_created_at) & (Role.id > cursor_id),
            )
        )
    stmt = stmt.order_by(Role.created_at.asc(), Role.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_role_by_id(session: Session, role_id: UUID) -> Role | None:
    return session.get(Role, role_id)


def get_role_by_name(session: Session, name: str) -> Role | None:
    return session.execute(select(Role).where(Role.name == name)).scalar_one_or_none()


def get_role_permission_keys(session: Session, role_id: UUID) -> list[str]:
    rows = session.execute(
        select(RolePermission.permission_key)
        .where(RolePermission.role_id == role_id)
        .order_by(RolePermission.permission_key.asc())
    ).scalars().all()
    return list(rows)


def get_roles_permissions_map(session: Session, role_ids: Sequence[UUID]) -> dict[UUID, list[str]]:
    if not role_ids:
        return {}
    rows = session.execute(
        select(RolePermission.role_id, RolePermission.permission_key)
        .where(RolePermission.role_id.in_(list(role_ids)))
        .order_by(RolePermission.permission_key.asc())
    ).all()
    mapping: dict[UUID, list[str]] = {rid: [] for rid in role_ids}
    for rid, pkey in rows:
        mapping.setdefault(rid, []).append(pkey)
    return mapping


def replace_role_permissions(
    session: Session,
    role_id: UUID,
    permission_keys: Sequence[str],
    now: datetime,
) -> None:
    session.execute(delete(RolePermission).where(RolePermission.role_id == role_id))
    for pkey in dict.fromkeys(permission_keys):
        session.add(RolePermission(role_id=role_id, permission_key=pkey, created_at=now))
    session.flush()


def count_role_users(session: Session, role_id: UUID) -> int:
    return int(
        session.execute(
            select(func.count())
            .select_from(UserRole)
            .join(User, User.id == UserRole.user_id)
            .where(UserRole.role_id == role_id, User.deleted_at.is_(None))
        ).scalar_one()
    )


def list_permissions_rows(
    session: Session,
    *,
    cursor_key: str | None,
    limit: int,
) -> list[Permission]:
    stmt = select(Permission)
    if cursor_key is not None:
        stmt = stmt.where(Permission.key > cursor_key)
    stmt = stmt.order_by(Permission.key.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_existing_permission_keys(session: Session, keys: Sequence[str]) -> set[str]:
    if not keys:
        return set()
    rows = session.execute(
        select(Permission.key).where(Permission.key.in_(list(keys)))
    ).scalars().all()
    return set(rows)


def list_users_rows(
    session: Session,
    *,
    cursor_created_at: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> list[User]:
    stmt = select(User).where(User.deleted_at.is_(None))
    if cursor_created_at is not None and cursor_id is not None:
        stmt = stmt.where(
            or_(
                User.created_at > cursor_created_at,
                (User.created_at == cursor_created_at) & (User.id > cursor_id),
            )
        )
    stmt = stmt.order_by(User.created_at.asc(), User.id.asc()).limit(limit + 1)
    return list(session.execute(stmt).scalars().all())


def get_user_by_id(session: Session, user_id: UUID) -> User | None:
    return session.execute(
        select(User).where(User.id == user_id, User.deleted_at.is_(None))
    ).scalar_one_or_none()


def get_user_by_username(session: Session, username: str) -> User | None:
    return session.execute(
        select(User).where(User.username == username, User.deleted_at.is_(None))
    ).scalar_one_or_none()


def get_user_roles(session: Session, user_id: UUID) -> list[Role]:
    return list(
        session.execute(
            select(Role)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user_id)
            .order_by(Role.name.asc())
        ).scalars().all()
    )


def get_users_role_ids_map(session: Session, user_ids: Sequence[UUID]) -> dict[UUID, list[UUID]]:
    if not user_ids:
        return {}
    rows = session.execute(
        select(UserRole.user_id, UserRole.role_id)
        .where(UserRole.user_id.in_(list(user_ids)))
        .order_by(UserRole.role_id.asc())
    ).all()
    mapping: dict[UUID, list[UUID]] = {uid: [] for uid in user_ids}
    for uid, rid in rows:
        mapping.setdefault(uid, []).append(rid)
    return mapping


def replace_user_roles(
    session: Session,
    user_id: UUID,
    role_ids: Sequence[UUID],
    now: datetime,
) -> None:
    session.execute(delete(UserRole).where(UserRole.user_id == user_id))
    for rid in dict.fromkeys(role_ids):
        session.add(UserRole(user_id=user_id, role_id=rid, created_at=now))
    session.flush()


def revoke_all_user_sessions(session: Session, user_id: UUID, now: datetime) -> int:
    result = session.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    return int(result.rowcount or 0)


def create_auth_session(
    session: Session,
    *,
    user_id: UUID,
    refresh_token_hash: str,
    expires_at: datetime,
    now: datetime,
) -> AuthSession:
    row = AuthSession(
        id=uuid4(),
        user_id=user_id,
        refresh_token_hash=refresh_token_hash,
        expires_at=expires_at,
        revoked_at=None,
        replaced_by_session_id=None,
        created_at=now,
        last_used_at=now,
    )
    session.add(row)
    session.flush()
    return row


def get_auth_session_by_id(session: Session, session_id: UUID) -> AuthSession | None:
    return session.get(AuthSession, session_id)


def get_auth_session_by_refresh_hash(
    session: Session,
    refresh_token_hash: str,
    *,
    for_update: bool = False,
) -> AuthSession | None:
    stmt = select(AuthSession).where(AuthSession.refresh_token_hash == refresh_token_hash)
    if for_update:
        stmt = stmt.with_for_update()
    return session.execute(stmt).scalar_one_or_none()


def get_document_acl_version(session: Session, document_id: UUID) -> DocumentAclVersion | None:
    return session.get(DocumentAclVersion, document_id)


def get_document_permission_rows(session: Session, document_id: UUID) -> list[DocumentPermission]:
    return list(
        session.execute(
            select(DocumentPermission).where(DocumentPermission.document_id == document_id)
        ).scalars().all()
    )


def replace_document_acl_rows(
    session: Session,
    *,
    document_id: UUID,
    global_access: bool,
    department_ids: Sequence[UUID],
    role_ids: Sequence[UUID],
    user_ids: Sequence[UUID],
    actor_id: UUID,
    now: datetime,
) -> None:
    session.execute(delete(DocumentPermission).where(DocumentPermission.document_id == document_id))
    if global_access:
        session.add(
            DocumentPermission(
                id=uuid4(),
                document_id=document_id,
                scope_type="global",
                department_id=None,
                role_id=None,
                user_id=None,
                created_at=now,
                created_by=actor_id,
            )
        )
    for did in dict.fromkeys(department_ids):
        session.add(
            DocumentPermission(
                id=uuid4(),
                document_id=document_id,
                scope_type="department",
                department_id=did,
                role_id=None,
                user_id=None,
                created_at=now,
                created_by=actor_id,
            )
        )
    for rid in dict.fromkeys(role_ids):
        session.add(
            DocumentPermission(
                id=uuid4(),
                document_id=document_id,
                scope_type="role",
                department_id=None,
                role_id=rid,
                user_id=None,
                created_at=now,
                created_by=actor_id,
            )
        )
    for uid in dict.fromkeys(user_ids):
        session.add(
            DocumentPermission(
                id=uuid4(),
                document_id=document_id,
                scope_type="user",
                department_id=None,
                role_id=None,
                user_id=uid,
                created_at=now,
                created_by=actor_id,
            )
        )
    session.flush()


def ensure_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
