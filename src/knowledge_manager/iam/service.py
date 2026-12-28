"""IAM business use cases: authentication, RBAC CRUD, and document ACL management."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from knowledge_manager.config import RuntimeConfig
from knowledge_manager.errors import (
    AuthenticationError,
    BusinessValidationError,
    ConflictError,
    ErrorCode,
    PermissionDeniedError,
    ResourceNotFoundError,
    RevisionMismatchError,
)
from knowledge_manager.iam import repository as repo
from knowledge_manager.iam.acl import Principal, resolve_ancestor_department_ids
from knowledge_manager.iam.models import Department, DocumentAclVersion, DocumentPermission, Role, User
from knowledge_manager.iam.security import (
    decode_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    issue_access_token,
    normalize_username,
    validate_password_policy,
    verify_password,
)
from knowledge_manager.pagination import PageResult, compute_filter_hash, decode_cursor, slice_page_rows


@dataclass(frozen=True, slots=True)
class LoginResult:
    access_token: str
    expires_in: int
    refresh_token: str
    refresh_expires_at: datetime
    principal: Principal


@dataclass(frozen=True, slots=True)
class DocumentAclSnapshot:
    document_id: UUID
    version: int
    global_access: bool
    department_ids: list[UUID]
    role_ids: list[UUID]
    user_ids: list[UUID]


def _build_principal(session: Session, user: User, *, session_id: UUID | None = None) -> Principal:
    roles = repo.get_user_roles(session, user.id)
    role_ids = tuple(role.id for role in roles)
    role_names = tuple(role.name for role in roles)
    perms_map = repo.get_roles_permissions_map(session, role_ids)
    perm_keys = frozenset(pk for pks in perms_map.values() for pk in pks)
    ancestors = resolve_ancestor_department_ids(session, user.department_id)
    return Principal(
        user_id=user.id,
        username=user.username,
        display_name=user.display_name,
        department_id=user.department_id,
        ancestor_department_ids=ancestors,
        role_ids=role_ids,
        role_names=role_names,
        permission_keys=perm_keys,
        session_id=session_id,
    )


def check_permission(principal: Principal, permission_key: str) -> bool:
    """Return True if principal holds the requested function permission key."""
    return permission_key in principal.permission_keys


def require_permission(principal: Principal, permission_key: str) -> Principal:
    """Raise PermissionDeniedError if principal lacks permission_key."""
    if not check_permission(principal, permission_key):
        raise PermissionDeniedError(f"Missing required permission: {permission_key}")
    return principal


def login(
    session: Session,
    *,
    settings: RuntimeConfig,
    username: str,
    password: str,
    now: datetime | None = None,
) -> LoginResult:
    current = now or datetime.now(UTC)
    norm_username = normalize_username(username)
    user = repo.get_user_by_username(session, norm_username)
    if user is None or not user.enabled or not verify_password(user.password_hash, password):
        raise AuthenticationError("Invalid username or password", code=ErrorCode.TOKEN_INVALID)

    raw_refresh, refresh_hash = generate_refresh_token()
    refresh_expires_at = current + timedelta(seconds=settings.auth.refresh_token_ttl_seconds)
    auth_session = repo.create_auth_session(
        session,
        user_id=user.id,
        refresh_token_hash=refresh_hash,
        expires_at=refresh_expires_at,
        now=current,
    )
    access_token = issue_access_token(
        user.id,
        auth_session.id,
        secret=settings.env.jwt_secret.get_secret_value(),
        ttl_seconds=settings.auth.access_token_ttl_seconds,
        now=current,
    )
    principal = _build_principal(session, user, session_id=auth_session.id)
    return LoginResult(
        access_token=access_token,
        expires_in=settings.auth.access_token_ttl_seconds,
        refresh_token=raw_refresh,
        refresh_expires_at=refresh_expires_at,
        principal=principal,
    )


def refresh_session(
    session: Session,
    *,
    settings: RuntimeConfig,
    raw_refresh_token: str,
    now: datetime | None = None,
) -> LoginResult:
    if not raw_refresh_token:
        raise AuthenticationError("Refresh token missing", code=ErrorCode.AUTH_REQUIRED)
    current = now or datetime.now(UTC)
    token_hash = hash_refresh_token(raw_refresh_token)
    existing = repo.get_auth_session_by_refresh_hash(session, token_hash, for_update=True)
    if existing is None or existing.revoked_at is not None:
        raise AuthenticationError("Refresh session is invalid or revoked", code=ErrorCode.TOKEN_INVALID)
    if repo.ensure_utc(existing.expires_at) <= current:
        existing.revoked_at = current
        session.flush()
        raise AuthenticationError("Refresh session has expired", code=ErrorCode.TOKEN_INVALID)

    user = repo.get_user_by_id(session, existing.user_id)
    if user is None or not user.enabled:
        existing.revoked_at = current
        session.flush()
        raise AuthenticationError("User account is disabled", code=ErrorCode.TOKEN_INVALID)

    if settings.auth.rotate_refresh_token:
        raw_new_refresh, new_hash = generate_refresh_token()
        new_expires = current + timedelta(seconds=settings.auth.refresh_token_ttl_seconds)
        new_session = repo.create_auth_session(
            session,
            user_id=user.id,
            refresh_token_hash=new_hash,
            expires_at=new_expires,
            now=current,
        )
        existing.revoked_at = current
        existing.replaced_by_session_id = new_session.id
        existing.last_used_at = current
        session.flush()
        target_session_id = new_session.id
        final_refresh = raw_new_refresh
        final_expires = new_expires
    else:
        existing.last_used_at = current
        session.flush()
        target_session_id = existing.id
        final_refresh = raw_refresh_token
        final_expires = repo.ensure_utc(existing.expires_at)

    access_token = issue_access_token(
        user.id,
        target_session_id,
        secret=settings.env.jwt_secret.get_secret_value(),
        ttl_seconds=settings.auth.access_token_ttl_seconds,
        now=current,
    )
    principal = _build_principal(session, user, session_id=target_session_id)
    return LoginResult(
        access_token=access_token,
        expires_in=settings.auth.access_token_ttl_seconds,
        refresh_token=final_refresh,
        refresh_expires_at=final_expires,
        principal=principal,
    )


def logout(
    session: Session,
    *,
    raw_refresh_token: str | None = None,
    principal: Principal | None = None,
    now: datetime | None = None,
) -> None:
    current = now or datetime.now(UTC)
    if raw_refresh_token:
        existing = repo.get_auth_session_by_refresh_hash(session, hash_refresh_token(raw_refresh_token))
        if existing is not None and existing.revoked_at is None:
            existing.revoked_at = current
    if principal is not None and principal.session_id is not None:
        auth_session = repo.get_auth_session_by_id(session, principal.session_id)
        if auth_session is not None and auth_session.revoked_at is None:
            auth_session.revoked_at = current
    session.flush()


def authenticate_request(
    session: Session,
    *,
    settings: RuntimeConfig,
    access_token: str,
    now: datetime | None = None,
) -> Principal:
    current = now or datetime.now(UTC)
    claims = decode_access_token(access_token, secret=settings.env.jwt_secret.get_secret_value())
    auth_session = repo.get_auth_session_by_id(session, claims.session_id)
    if (
        auth_session is None
        or auth_session.user_id != claims.user_id
        or auth_session.revoked_at is not None
        or repo.ensure_utc(auth_session.expires_at) <= current
    ):
        raise AuthenticationError("Session revoked or expired", code=ErrorCode.TOKEN_INVALID)
    user = repo.get_user_by_id(session, claims.user_id)
    if user is None or not user.enabled:
        raise AuthenticationError("User account is disabled", code=ErrorCode.TOKEN_INVALID)
    return _build_principal(session, user, session_id=auth_session.id)


def load_execution_principal(session: Session, user_id: UUID) -> Principal:
    user = repo.get_user_by_id(session, user_id)
    if user is None or not user.enabled:
        raise PermissionDeniedError("Execution user account does not exist or is disabled")
    return _build_principal(session, user, session_id=None)


def _parse_created_id_cursor(cursor: str | None, filter_hash: str) -> tuple[datetime | None, UUID | None]:
    if not cursor:
        return None, None
    ts_raw, id_raw = decode_cursor(cursor, filter_hash, 2)
    try:
        return datetime.fromisoformat(ts_raw), UUID(id_raw)
    except ValueError as exc:
        raise BusinessValidationError("Invalid cursor values") from exc


def _serialize_department(dept: Department) -> dict[str, Any]:
    return {
        "id": dept.id,
        "name": dept.name,
        "parent_id": dept.parent_id,
        "version": dept.version,
        "created_at": repo.ensure_utc(dept.created_at),
        "updated_at": repo.ensure_utc(dept.updated_at),
    }


def list_departments(session: Session, *, cursor: str | None = None, limit: int = 20) -> PageResult[dict[str, Any]]:
    fhash = compute_filter_hash({"resource": "departments"})
    c_ts, c_id = _parse_created_id_cursor(cursor, fhash)
    rows = repo.list_departments_rows(session, cursor_created_at=c_ts, cursor_id=c_id, limit=limit)
    page = slice_page_rows(rows, limit, lambda d: (d.created_at, d.id), fhash)
    return PageResult(items=[_serialize_department(d) for d in page.items], next_cursor=page.next_cursor)


def create_department(
    session: Session,
    *,
    name: str,
    parent_id: UUID | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    if parent_id is not None and repo.get_department_by_id(session, parent_id) is None:
        raise ResourceNotFoundError("Parent department not found")
    dept = Department(id=uuid4(), name=name.strip(), parent_id=parent_id, version=1, created_at=current, updated_at=current, deleted_at=None)
    session.add(dept)
    session.flush()
    return _serialize_department(dept)


def get_department(session: Session, department_id: UUID) -> dict[str, Any]:
    dept = repo.get_department_by_id(session, department_id)
    if dept is None:
        raise ResourceNotFoundError("Department not found")
    return _serialize_department(dept)


def update_department(
    session: Session,
    *,
    department_id: UUID,
    expected_version: int,
    name: str | None = None,
    parent_id: UUID | None = None,
    update_parent: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    dept = repo.get_department_by_id(session, department_id)
    if dept is None:
        raise ResourceNotFoundError("Department not found")
    if dept.version != expected_version:
        raise RevisionMismatchError("Department version mismatch")
    if update_parent:
        if parent_id is not None and repo.get_department_by_id(session, parent_id) is None:
            raise ResourceNotFoundError("Parent department not found")
        repo.assert_no_department_cycle(session, department_id=department_id, new_parent_id=parent_id)
        dept.parent_id = parent_id
    if name is not None:
        dept.name = name.strip()
    dept.version += 1
    dept.updated_at = now or datetime.now(UTC)
    session.flush()
    return _serialize_department(dept)


def delete_department(
    session: Session,
    *,
    department_id: UUID,
    expected_version: int,
    now: datetime | None = None,
) -> None:
    dept = repo.get_department_by_id(session, department_id)
    if dept is None:
        raise ResourceNotFoundError("Department not found")
    if dept.version != expected_version:
        raise RevisionMismatchError("Department version mismatch")
    if repo.count_department_children(session, department_id) > 0:
        raise ConflictError("Department still has child departments", code=ErrorCode.RESOURCE_IN_USE)
    if repo.count_department_users(session, department_id) > 0:
        raise ConflictError("Department still has assigned users", code=ErrorCode.RESOURCE_IN_USE)
    dept.deleted_at = now or datetime.now(UTC)
    dept.version += 1
    dept.updated_at = dept.deleted_at
    session.flush()


def _serialize_role(role: Role, permission_keys: list[str]) -> dict[str, Any]:
    return {
        "id": role.id,
        "name": role.name,
        "description": role.description,
        "permission_keys": permission_keys,
        "version": role.version,
        "created_at": repo.ensure_utc(role.created_at),
        "updated_at": repo.ensure_utc(role.updated_at),
    }


def _validate_permission_keys(session: Session, permission_keys: Sequence[str]) -> list[str]:
    unique_keys = list(dict.fromkeys(permission_keys))
    if not unique_keys:
        return []
    found = repo.get_existing_permission_keys(session, unique_keys)
    missing = sorted(set(unique_keys) - found)
    if missing:
        raise BusinessValidationError(f"Unknown permission keys: {missing}")
    return unique_keys


def list_roles(session: Session, *, cursor: str | None = None, limit: int = 20) -> PageResult[dict[str, Any]]:
    fhash = compute_filter_hash({"resource": "roles"})
    c_ts, c_id = _parse_created_id_cursor(cursor, fhash)
    rows = repo.list_roles_rows(session, cursor_created_at=c_ts, cursor_id=c_id, limit=limit)
    page = slice_page_rows(rows, limit, lambda r: (r.created_at, r.id), fhash)
    perms_map = repo.get_roles_permissions_map(session, [r.id for r in page.items])
    return PageResult(items=[_serialize_role(r, perms_map.get(r.id, [])) for r in page.items], next_cursor=page.next_cursor)


def create_role(
    session: Session,
    *,
    name: str,
    description: str = "",
    permission_keys: Sequence[str] = (),
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    if repo.get_role_by_name(session, name.strip()) is not None:
        raise ConflictError("Role name already exists", code=ErrorCode.RESOURCE_IN_USE)
    validated_keys = _validate_permission_keys(session, permission_keys)
    role = Role(id=uuid4(), name=name.strip(), description=description, is_system=False, version=1, created_at=current, updated_at=current)
    session.add(role)
    session.flush()
    repo.replace_role_permissions(session, role.id, validated_keys, current)
    return _serialize_role(role, validated_keys)


def get_role(session: Session, role_id: UUID) -> dict[str, Any]:
    role = repo.get_role_by_id(session, role_id)
    if role is None:
        raise ResourceNotFoundError("Role not found")
    return _serialize_role(role, repo.get_role_permission_keys(session, role.id))


def update_role(
    session: Session,
    *,
    role_id: UUID,
    expected_version: int,
    name: str | None = None,
    description: str | None = None,
    permission_keys: Sequence[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    role = repo.get_role_by_id(session, role_id)
    if role is None:
        raise ResourceNotFoundError("Role not found")
    if role.version != expected_version:
        raise RevisionMismatchError("Role version mismatch")
    current = now or datetime.now(UTC)
    if name is not None:
        clean_name = name.strip()
        existing = repo.get_role_by_name(session, clean_name)
        if existing is not None and existing.id != role.id:
            raise ConflictError("Role name already exists", code=ErrorCode.RESOURCE_IN_USE)
        role.name = clean_name
    if description is not None:
        role.description = description
    if permission_keys is not None:
        validated = _validate_permission_keys(session, permission_keys)
        repo.replace_role_permissions(session, role.id, validated, current)
    role.version += 1
    role.updated_at = current
    session.flush()
    return _serialize_role(role, repo.get_role_permission_keys(session, role.id))


def delete_role(session: Session, *, role_id: UUID, expected_version: int) -> None:
    role = repo.get_role_by_id(session, role_id)
    if role is None:
        raise ResourceNotFoundError("Role not found")
    if role.version != expected_version:
        raise RevisionMismatchError("Role version mismatch")
    if repo.count_role_users(session, role_id) > 0:
        raise ConflictError("Role is still assigned to active users", code=ErrorCode.RESOURCE_IN_USE)
    session.delete(role)
    session.flush()


def list_function_permissions(session: Session, *, cursor: str | None = None, limit: int = 20) -> PageResult[dict[str, Any]]:
    fhash = compute_filter_hash({"resource": "permissions"})
    cursor_key = decode_cursor(cursor, fhash, 1)[0] if cursor else None
    rows = repo.list_permissions_rows(session, cursor_key=cursor_key, limit=limit)
    page = slice_page_rows(rows, limit, lambda p: (p.key,), fhash)
    return PageResult(items=[{"key": p.key, "name": p.name, "description": p.description} for p in page.items], next_cursor=page.next_cursor)


def _serialize_user(user: User, role_ids: list[UUID]) -> dict[str, Any]:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "department_id": user.department_id,
        "role_ids": role_ids,
        "enabled": user.enabled,
        "version": user.version,
        "created_at": repo.ensure_utc(user.created_at),
        "updated_at": repo.ensure_utc(user.updated_at),
    }


def _validate_role_ids_exist(session: Session, role_ids: Sequence[UUID]) -> list[UUID]:
    unique_ids = list(dict.fromkeys(role_ids))
    if not unique_ids:
        return []
    found = set(session.execute(select(Role.id).where(Role.id.in_(unique_ids))).scalars().all())
    missing = set(unique_ids) - found
    if missing:
        raise BusinessValidationError(f"Unknown role_ids: {[str(x) for x in missing]}")
    return unique_ids


def list_users(session: Session, *, cursor: str | None = None, limit: int = 20) -> PageResult[dict[str, Any]]:
    fhash = compute_filter_hash({"resource": "users"})
    c_ts, c_id = _parse_created_id_cursor(cursor, fhash)
    rows = repo.list_users_rows(session, cursor_created_at=c_ts, cursor_id=c_id, limit=limit)
    page = slice_page_rows(rows, limit, lambda u: (u.created_at, u.id), fhash)
    roles_map = repo.get_users_role_ids_map(session, [u.id for u in page.items])
    return PageResult(items=[_serialize_user(u, roles_map.get(u.id, [])) for u in page.items], next_cursor=page.next_cursor)


def create_user(
    session: Session,
    *,
    settings: RuntimeConfig,
    username: str,
    password: str,
    display_name: str,
    department_id: UUID,
    role_ids: Sequence[UUID],
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    norm_username = normalize_username(username)
    validate_password_policy(password, settings.auth.password)
    if repo.get_user_by_username(session, norm_username) is not None:
        raise ConflictError("Username already exists", code=ErrorCode.RESOURCE_IN_USE)
    if repo.get_department_by_id(session, department_id) is None:
        raise ResourceNotFoundError("Department not found")
    valid_role_ids = _validate_role_ids_exist(session, role_ids)
    user = User(
        id=uuid4(),
        username=norm_username,
        password_hash=hash_password(password),
        display_name=display_name.strip(),
        department_id=department_id,
        enabled=True,
        version=1,
        created_at=current,
        updated_at=current,
        deleted_at=None,
    )
    session.add(user)
    session.flush()
    repo.replace_user_roles(session, user.id, valid_role_ids, current)
    return _serialize_user(user, valid_role_ids)


def get_user(session: Session, user_id: UUID) -> dict[str, Any]:
    user = repo.get_user_by_id(session, user_id)
    if user is None:
        raise ResourceNotFoundError("User not found")
    roles = repo.get_user_roles(session, user.id)
    return _serialize_user(user, [r.id for r in roles])


def update_user(
    session: Session,
    *,
    user_id: UUID,
    expected_version: int,
    display_name: str | None = None,
    department_id: UUID | None = None,
    role_ids: Sequence[UUID] | None = None,
    enabled: bool | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    user = repo.get_user_by_id(session, user_id)
    if user is None:
        raise ResourceNotFoundError("User not found")
    if user.version != expected_version:
        raise RevisionMismatchError("User version mismatch")
    current = now or datetime.now(UTC)
    if display_name is not None:
        user.display_name = display_name.strip()
    if department_id is not None:
        if repo.get_department_by_id(session, department_id) is None:
            raise ResourceNotFoundError("Department not found")
        user.department_id = department_id
    if role_ids is not None:
        valid_role_ids = _validate_role_ids_exist(session, role_ids)
        repo.replace_user_roles(session, user.id, valid_role_ids, current)
    if enabled is not None:
        was_enabled = user.enabled
        user.enabled = enabled
        if was_enabled and not enabled:
            repo.revoke_all_user_sessions(session, user.id, current)
    user.version += 1
    user.updated_at = current
    session.flush()
    roles = repo.get_user_roles(session, user.id)
    return _serialize_user(user, [r.id for r in roles])


def delete_user(session: Session, *, user_id: UUID, expected_version: int, now: datetime | None = None) -> None:
    user = repo.get_user_by_id(session, user_id)
    if user is None:
        raise ResourceNotFoundError("User not found")
    if user.version != expected_version:
        raise RevisionMismatchError("User version mismatch")
    current = now or datetime.now(UTC)
    user.enabled = False
    user.deleted_at = current
    user.version += 1
    user.updated_at = current
    repo.revoke_all_user_sessions(session, user.id, current)
    session.flush()


def reset_user_password(
    session: Session,
    *,
    settings: RuntimeConfig,
    user_id: UUID,
    expected_version: int,
    new_password: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    user = repo.get_user_by_id(session, user_id)
    if user is None:
        raise ResourceNotFoundError("User not found")
    if user.version != expected_version:
        raise RevisionMismatchError("User version mismatch")
    validate_password_policy(new_password, settings.auth.password)
    current = now or datetime.now(UTC)
    user.password_hash = hash_password(new_password)
    user.version += 1
    user.updated_at = current
    repo.revoke_all_user_sessions(session, user.id, current)
    session.flush()
    roles = repo.get_user_roles(session, user.id)
    return _serialize_user(user, [r.id for r in roles])


def bootstrap_admin_user(
    session: Session,
    *,
    settings: RuntimeConfig,
    username: str,
    password: str,
    department_name: str = "总部",
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(UTC)
    norm_username = normalize_username(username)
    existing = repo.get_user_by_username(session, norm_username)
    if existing is not None:
        return {"created": False, "user_id": str(existing.id)}
    dept = session.execute(select(Department).where(Department.name == department_name, Department.deleted_at.is_(None))).scalar_one_or_none()
    if dept is None:
        dept = Department(id=uuid4(), name=department_name, parent_id=None, version=1, created_at=current, updated_at=current, deleted_at=None)
        session.add(dept)
        session.flush()
    admin_role = repo.get_role_by_name(session, "system_admin")
    if admin_role is None:
        raise BusinessValidationError("Role 'system_admin' missing; run Alembic migrations first")
    created = create_user(session, settings=settings, username=norm_username, password=password, display_name="System Administrator", department_id=dept.id, role_ids=[admin_role.id], now=current)
    return {"created": True, "user_id": str(created["id"])}


def get_document_acl(session: Session, document_id: UUID) -> DocumentAclSnapshot:
    ver_row = repo.get_document_acl_version(session, document_id)
    rows = repo.get_document_permission_rows(session, document_id)
    global_access = any(r.scope_type == "global" for r in rows)
    dept_ids = sorted({r.department_id for r in rows if r.scope_type == "department" and r.department_id is not None})
    role_ids = sorted({r.role_id for r in rows if r.scope_type == "role" and r.role_id is not None})
    user_ids = sorted({r.user_id for r in rows if r.scope_type == "user" and r.user_id is not None})
    return DocumentAclSnapshot(document_id=document_id, version=ver_row.version if ver_row is not None else 1, global_access=global_access, department_ids=dept_ids, role_ids=role_ids, user_ids=user_ids)


def replace_document_acl(
    session: Session,
    *,
    document_id: UUID,
    expected_version: int,
    global_access: bool,
    department_ids: Sequence[UUID],
    role_ids: Sequence[UUID],
    user_ids: Sequence[UUID],
    actor_id: UUID,
    now: datetime | None = None,
) -> DocumentAclSnapshot:
    current = now or datetime.now(UTC)
    unique_depts = list(dict.fromkeys(department_ids))
    unique_roles = list(dict.fromkeys(role_ids))
    unique_users = list(dict.fromkeys(user_ids))
    if unique_depts:
        found = set(session.execute(select(Department.id).where(Department.id.in_(unique_depts), Department.deleted_at.is_(None))).scalars().all())
        if found != set(unique_depts):
            raise BusinessValidationError("One or more department_ids do not exist")
    if unique_roles:
        found = set(session.execute(select(Role.id).where(Role.id.in_(unique_roles))).scalars().all())
        if found != set(unique_roles):
            raise BusinessValidationError("One or more role_ids do not exist")
    if unique_users:
        found = set(session.execute(select(User.id).where(User.id.in_(unique_users), User.deleted_at.is_(None))).scalars().all())
        if found != set(unique_users):
            raise BusinessValidationError("One or more user_ids do not exist")
    ver_row = repo.get_document_acl_version(session, document_id)
    if ver_row is None:
        if expected_version != 1:
            raise RevisionMismatchError("Document ACL version mismatch")
        ver_row = DocumentAclVersion(document_id=document_id, version=2, updated_at=current, updated_by=actor_id)
        session.add(ver_row)
    else:
        if ver_row.version != expected_version:
            raise RevisionMismatchError("Document ACL version mismatch")
        ver_row.version += 1
        ver_row.updated_at = current
        ver_row.updated_by = actor_id
    repo.replace_document_acl_rows(session, document_id=document_id, global_access=global_access, department_ids=unique_depts, role_ids=unique_roles, user_ids=unique_users, actor_id=actor_id, now=current)
    return DocumentAclSnapshot(document_id=document_id, version=ver_row.version, global_access=global_access, department_ids=unique_depts, role_ids=unique_roles, user_ids=unique_users)


def delete_document_acl_rows(session: Session, document_id: UUID) -> None:
    session.execute(delete(DocumentPermission).where(DocumentPermission.document_id == document_id))
    session.execute(delete(DocumentAclVersion).where(DocumentAclVersion.document_id == document_id))
    session.flush()
