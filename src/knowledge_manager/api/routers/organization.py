"""Organization management router: departments, roles, users, and permissions."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from knowledge_manager.analytics import record_operation_audit
from knowledge_manager.api.deps import (
    get_container,
    get_db_session,
    get_request_id,
    require_permission_dep,
)
from knowledge_manager.api.schemas import (
    CreateUserSchema,
    DepartmentInputSchema,
    DepartmentPageSchema,
    DepartmentSchema,
    DepartmentUpdateSchema,
    FunctionPermissionPageSchema,
    FunctionPermissionSchema,
    ManagedUserPageSchema,
    ManagedUserSchema,
    ResetPasswordSchema,
    RoleInputSchema,
    RolePageSchema,
    RoleSchema,
    RoleUpdateSchema,
    UpdateUserSchema,
)
from knowledge_manager.iam import (
    Principal,
    create_department,
    create_role,
    create_user,
    delete_department,
    delete_role,
    delete_user,
    get_department,
    get_role,
    get_user,
    list_departments,
    list_function_permissions,
    list_roles,
    list_users,
    reset_user_password,
    update_department,
    update_role,
    update_user,
)
from knowledge_manager.iam.models import Permission
from knowledge_manager.main import AppContainer
from sqlalchemy import select

router = APIRouter(prefix="/api/v1", tags=["Organization"])

_ORG_MANAGE = require_permission_dep("organization.manage")


def _to_department_schema(item: dict[str, Any]) -> DepartmentSchema:
    return DepartmentSchema(
        id=item["id"],
        name=item["name"],
        parent_id=item["parent_id"],
        version=item["version"],
    )


def _to_role_schema(item: dict[str, Any]) -> RoleSchema:
    role_key = str(item["name"])
    display_name = str(item.get("description") or role_key)[:160] or role_key
    return RoleSchema(
        id=item["id"],
        key=role_key,
        name=display_name,
        permission_keys=list(item["permission_keys"]),
        version=item["version"],
    )


def _to_user_schema(item: dict[str, Any]) -> ManagedUserSchema:
    return ManagedUserSchema(
        id=item["id"],
        username=item["username"],
        display_name=item["display_name"],
        department_id=item["department_id"],
        role_ids=list(item["role_ids"]),
        enabled=bool(item["enabled"]),
        version=item["version"],
    )


@router.get("/departments", operation_id="listDepartments", response_model=DepartmentPageSchema)
def list_departments_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> DepartmentPageSchema:
    page = list_departments(session, cursor=cursor, limit=limit)
    return DepartmentPageSchema(
        items=[_to_department_schema(x) for x in page.items],
        next_cursor=page.next_cursor,
    )


@router.post(
    "/departments",
    operation_id="createDepartment",
    response_model=DepartmentSchema,
    status_code=status.HTTP_201_CREATED,
)
def create_department_endpoint(
    payload: DepartmentInputSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> DepartmentSchema:
    created = create_department(session, name=payload.name, parent_id=payload.parent_id)
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="department.create",
        resource_type="department",
        resource_id=created["id"],
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    return _to_department_schema(created)


@router.get("/departments/{department_id}", operation_id="getDepartment", response_model=DepartmentSchema)
def get_department_endpoint(
    department_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_ORG_MANAGE)],
) -> DepartmentSchema:
    return _to_department_schema(get_department(session, department_id))


@router.patch("/departments/{department_id}", operation_id="updateDepartment", response_model=DepartmentSchema)
def update_department_endpoint(
    department_id: UUID,
    payload: DepartmentUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> DepartmentSchema:
    update_parent = "parent_id" in payload.model_fields_set
    updated = update_department(
        session,
        department_id=department_id,
        expected_version=payload.expected_version,
        name=payload.name,
        parent_id=payload.parent_id,
        update_parent=update_parent,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="department.update",
        resource_type="department",
        resource_id=department_id,
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    return _to_department_schema(updated)


@router.delete("/departments/{department_id}", operation_id="deleteDepartment", status_code=status.HTTP_204_NO_CONTENT)
def delete_department_endpoint(
    department_id: UUID,
    expected_version: Annotated[int, Query(ge=1)],
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> Response:
    delete_department(session, department_id=department_id, expected_version=expected_version)
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="department.delete",
        resource_type="department",
        resource_id=department_id,
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/roles", operation_id="listRoles", response_model=RolePageSchema)
def list_roles_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> RolePageSchema:
    page = list_roles(session, cursor=cursor, limit=limit)
    return RolePageSchema(
        items=[_to_role_schema(x) for x in page.items],
        next_cursor=page.next_cursor,
    )


@router.post("/roles", operation_id="createRole", response_model=RoleSchema, status_code=status.HTTP_201_CREATED)
def create_role_endpoint(
    payload: RoleInputSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> RoleSchema:
    created = create_role(
        session,
        name=payload.key,
        description=payload.name,
        permission_keys=payload.permission_keys,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="role.create",
        resource_type="role",
        resource_id=created["id"],
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    return _to_role_schema(created)


@router.get("/roles/{role_id}", operation_id="getRole", response_model=RoleSchema)
def get_role_endpoint(
    role_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_ORG_MANAGE)],
) -> RoleSchema:
    return _to_role_schema(get_role(session, role_id))


@router.patch("/roles/{role_id}", operation_id="updateRole", response_model=RoleSchema)
def update_role_endpoint(
    role_id: UUID,
    payload: RoleUpdateSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> RoleSchema:
    updated = update_role(
        session,
        role_id=role_id,
        expected_version=payload.expected_version,
        description=payload.name,
        permission_keys=payload.permission_keys,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="role.update",
        resource_type="role",
        resource_id=role_id,
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    return _to_role_schema(updated)


@router.delete("/roles/{role_id}", operation_id="deleteRole", status_code=status.HTTP_204_NO_CONTENT)
def delete_role_endpoint(
    role_id: UUID,
    expected_version: Annotated[int, Query(ge=1)],
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> Response:
    delete_role(session, role_id=role_id, expected_version=expected_version)
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="role.delete",
        resource_type="role",
        resource_id=role_id,
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/users", operation_id="listManagedUsers", response_model=ManagedUserPageSchema)
def list_users_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ManagedUserPageSchema:
    page = list_users(session, cursor=cursor, limit=limit)
    return ManagedUserPageSchema(
        items=[_to_user_schema(x) for x in page.items],
        next_cursor=page.next_cursor,
    )


@router.post("/users", operation_id="createManagedUser", response_model=ManagedUserSchema, status_code=status.HTTP_201_CREATED)
def create_user_endpoint(
    payload: CreateUserSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> ManagedUserSchema:
    created = create_user(
        session,
        settings=container.settings,
        username=payload.username,
        password=payload.password,
        display_name=payload.display_name,
        department_id=payload.department_id,
        role_ids=payload.role_ids,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="user.create",
        resource_type="user",
        resource_id=created["id"],
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    return _to_user_schema(created)


@router.get("/users/{user_id}", operation_id="getManagedUser", response_model=ManagedUserSchema)
def get_user_endpoint(
    user_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_ORG_MANAGE)],
) -> ManagedUserSchema:
    return _to_user_schema(get_user(session, user_id))


@router.patch("/users/{user_id}", operation_id="updateManagedUser", response_model=ManagedUserSchema)
def update_user_endpoint(
    user_id: UUID,
    payload: UpdateUserSchema,
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> ManagedUserSchema:
    updated = update_user(
        session,
        user_id=user_id,
        expected_version=payload.expected_version,
        display_name=payload.display_name,
        department_id=payload.department_id,
        role_ids=payload.role_ids,
        enabled=payload.enabled,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="user.update",
        resource_type="user",
        resource_id=user_id,
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    return _to_user_schema(updated)


@router.delete("/users/{user_id}", operation_id="deleteManagedUser", status_code=status.HTTP_204_NO_CONTENT)
def delete_user_endpoint(
    user_id: UUID,
    expected_version: Annotated[int, Query(ge=1)],
    session: Annotated[Session, Depends(get_db_session)],
    principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> Response:
    delete_user(session, user_id=user_id, expected_version=expected_version)
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="user.delete",
        resource_type="user",
        resource_id=user_id,
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/users/{user_id}/reset-password", operation_id="resetUserPassword", response_model=ManagedUserSchema)
def reset_user_password_endpoint(
    user_id: UUID,
    payload: ResetPasswordSchema,
    session: Annotated[Session, Depends(get_db_session)],
    container: Annotated[AppContainer, Depends(get_container)],
    principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> ManagedUserSchema:
    updated = reset_user_password(
        session,
        settings=container.settings,
        user_id=user_id,
        expected_version=payload.expected_version,
        new_password=payload.password,
    )
    record_operation_audit(
        session,
        actor_id=principal.user_id,
        action="user.reset_password",
        resource_type="user",
        resource_id=user_id,
        outcome="success",
        request_id=request_id,
    )
    session.commit()
    return _to_user_schema(updated)


@router.get("/permissions", operation_id="listFunctionPermissions", response_model=FunctionPermissionPageSchema)
def list_permissions_endpoint(
    session: Annotated[Session, Depends(get_db_session)],
    _principal: Annotated[Principal, Depends(_ORG_MANAGE)],
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> FunctionPermissionPageSchema:
    page = list_function_permissions(session, cursor=cursor, limit=limit)
    keys = [item["key"] for item in page.items]
    kind_map: dict[str, str] = {}
    if keys:
        rows = session.execute(select(Permission.key, Permission.category).where(Permission.key.in_(keys))).all()
        for k, cat in rows:
            kind_map[str(k)] = str(cat) if cat in ("menu", "button", "api") else "api"
    return FunctionPermissionPageSchema(
        items=[
            FunctionPermissionSchema(
                key=item["key"],
                label=item["name"],
                kind=kind_map.get(item["key"], "api"),  # type: ignore[arg-type]
            )
            for item in page.items
        ],
        next_cursor=page.next_cursor,
    )
