"""Auth & organization RBAC API Pydantic schemas."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from knowledge_manager.api.schemas.common import StrictSchema


class LoginInputSchema(StrictSchema):
    username: str = Field(min_length=1, max_length=160)
    password: str = Field(min_length=1, max_length=128)


class ActorSchema(StrictSchema):
    id: UUID
    username: str = Field(min_length=1, max_length=160)
    display_name: str = Field(min_length=1, max_length=160)
    department_id: UUID | None
    permission_keys: list[str]


class AccessSessionSchema(StrictSchema):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"
    expires_in: int = Field(ge=1)
    user: ActorSchema


class DepartmentSchema(StrictSchema):
    id: UUID
    name: str = Field(min_length=1, max_length=160)
    parent_id: UUID | None
    version: int = Field(ge=1)


class DepartmentInputSchema(StrictSchema):
    name: str = Field(min_length=1, max_length=160)
    parent_id: UUID | None = None


class DepartmentUpdateSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    parent_id: UUID | None = None


class DepartmentPageSchema(StrictSchema):
    items: list[DepartmentSchema]
    next_cursor: str | None


class RoleSchema(StrictSchema):
    id: UUID
    key: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=160)
    permission_keys: list[str]
    version: int = Field(ge=1)


class RoleInputSchema(StrictSchema):
    key: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=160)
    permission_keys: list[str]

    @model_validator(mode="after")
    def _unique_perms(self) -> RoleInputSchema:
        if len(set(self.permission_keys)) != len(self.permission_keys):
            raise ValueError("permission_keys must be unique")
        return self


class RoleUpdateSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    permission_keys: list[str] | None = None

    @model_validator(mode="after")
    def _unique_perms(self) -> RoleUpdateSchema:
        if self.permission_keys is not None and len(set(self.permission_keys)) != len(self.permission_keys):
            raise ValueError("permission_keys must be unique")
        return self


class RolePageSchema(StrictSchema):
    items: list[RoleSchema]
    next_cursor: str | None


class FunctionPermissionSchema(StrictSchema):
    key: str = Field(min_length=1, max_length=160)
    label: str = Field(min_length=1, max_length=160)
    kind: Literal["menu", "button", "api"]


class FunctionPermissionPageSchema(StrictSchema):
    items: list[FunctionPermissionSchema]
    next_cursor: str | None


class ManagedUserSchema(StrictSchema):
    id: UUID
    username: str = Field(min_length=1, max_length=160)
    display_name: str = Field(min_length=1, max_length=160)
    department_id: UUID | None
    role_ids: list[UUID]
    enabled: bool
    version: int = Field(ge=1)


class CreateUserSchema(StrictSchema):
    username: str = Field(min_length=1, max_length=160)
    display_name: str = Field(min_length=1, max_length=160)
    password: str = Field(min_length=8, max_length=32)
    department_id: UUID
    role_ids: list[UUID]

    @model_validator(mode="after")
    def _unique_roles(self) -> CreateUserSchema:
        if len(set(self.role_ids)) != len(self.role_ids):
            raise ValueError("role_ids must be unique")
        return self


class UpdateUserSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    display_name: str | None = Field(default=None, min_length=1, max_length=160)
    department_id: UUID | None = None
    role_ids: list[UUID] | None = None
    enabled: bool | None = None

    @model_validator(mode="after")
    def _unique_roles(self) -> UpdateUserSchema:
        if self.role_ids is not None and len(set(self.role_ids)) != len(self.role_ids):
            raise ValueError("role_ids must be unique")
        return self


class ResetPasswordSchema(StrictSchema):
    expected_version: int = Field(ge=1)
    password: str = Field(min_length=8, max_length=32)


class ManagedUserPageSchema(StrictSchema):
    items: list[ManagedUserSchema]
    next_cursor: str | None
