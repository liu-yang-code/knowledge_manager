"""Seed V1 RBAC permissions, default roles, app_settings, and model configurations.

Revision ID: 0002_seed_v1_rbac_and_defaults
Revises: 0001_v1_initial_schema
Create Date: 2026-12-28 19:21:00+00:00
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from alembic import op
import sqlalchemy as sa

revision = "0002_seed_v1_rbac_and_defaults"
down_revision = "0001_v1_initial_schema"
branch_labels = None
depends_on = None

# Stable deterministic UUIDs so seed data is idempotent and cross-environment consistent.
SYSTEM_ADMIN_ROLE_ID = UUID("00000000-0000-4000-8000-000000000001")
KNOWLEDGE_ADMIN_ROLE_ID = UUID("00000000-0000-4000-8000-000000000002")
STANDARD_USER_ROLE_ID = UUID("00000000-0000-4000-8000-000000000003")

QWEN_DEFAULT_MODEL_ID = UUID("00000000-0000-4000-8000-000000000101")
DEEPSEEK_DEFAULT_MODEL_ID = UUID("00000000-0000-4000-8000-000000000102")

PERMISSIONS: tuple[tuple[str, str, str, str], ...] = (
    ("organization.manage", "组织与账号管理", "api", "管理部门、角色、用户与权限配置"),
    ("knowledge.read", "知识库检索阅读", "api", "浏览授权知识库、文档、切片与证据检索"),
    ("knowledge.manage", "知识库维护与导入", "api", "维护知识库、分类、文档、切片与批量导入"),
    ("knowledge.permissions.manage", "文档权限授权", "api", "配置文档可见性（全局/部门/角色/用户）"),
    ("chat.use", "智能问答与个人审计", "api", "发起流式问答、图文问答及查看本人问答审计"),
    ("faq.review", "FAQ 候选审核与发布", "api", "触发 FAQ 挖掘、审核发布候选与维护常见问题"),
    ("gaps.manage", "知识缺口运营闭环", "api", "查看知识缺口并创建/更新待补全任务"),
    ("analytics.read", "运营统计看板查看", "menu", "访问问答频次、Token 消耗与延迟分布看板"),
    ("audit.read", "脱敏操作审计查看", "api", "查询管理员视角的脱敏系统操作审计日志"),
    ("settings.manage", "系统阈值与模型配置", "api", "调整运行阈值与大模型配置（不含密钥）"),
    ("agent.run", "Agent 自主任务执行", "api", "提交自主推理与工具调用运行任务"),
    ("agent.approve", "Agent 人工审批决策", "button", "审批或驳回 Agent 待确认敏感操作"),
    ("automation.manage", "自动化定时任务管理", "api", "创建、启停、修改及立即触发自动化任务"),
)

ROLE_DEFS: tuple[tuple[UUID, str, str, bool, tuple[str, ...]], ...] = (
    (
        SYSTEM_ADMIN_ROLE_ID,
        "system_admin",
        "系统管理员",
        True,
        tuple(p[0] for p in PERMISSIONS),
    ),
    (
        KNOWLEDGE_ADMIN_ROLE_ID,
        "knowledge_admin",
        "知识管理员",
        True,
        (
            "knowledge.read",
            "knowledge.manage",
            "knowledge.permissions.manage",
            "chat.use",
            "faq.review",
            "gaps.manage",
            "analytics.read",
            "agent.run",
        ),
    ),
    (
        STANDARD_USER_ROLE_ID,
        "standard_user",
        "普通成员",
        True,
        (
            "knowledge.read",
            "chat.use",
            "agent.run",
        ),
    ),
)


def upgrade() -> None:
    bind = op.get_bind()
    now = datetime.now(UTC)

    perms_table = sa.table(
        "permissions",
        sa.column("key", sa.String(64)),
        sa.column("name", sa.String(128)),
        sa.column("category", sa.String(32)),
        sa.column("description", sa.Text()),
    )
    for key, name, category, desc in PERMISSIONS:
        exists = bind.execute(sa.select(perms_table.c.key).where(perms_table.c.key == key)).first()
        if exists is None:
            bind.execute(
                perms_table.insert().values(
                    key=key,
                    name=name,
                    category=category,
                    description=desc,
                )
            )

    roles_table = sa.table(
        "roles",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("name", sa.String(64)),
        sa.column("description", sa.Text()),
        sa.column("is_system", sa.Boolean()),
        sa.column("version", sa.Integer()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    rp_table = sa.table(
        "role_permissions",
        sa.column("role_id", sa.Uuid(as_uuid=True)),
        sa.column("permission_key", sa.String(64)),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )

    for role_id, role_key, role_desc, is_sys, perm_keys in ROLE_DEFS:
        existing_role = bind.execute(
            sa.select(roles_table.c.id).where(roles_table.c.name == role_key)
        ).first()
        target_role_id = existing_role[0] if existing_role is not None else role_id
        if existing_role is None:
            bind.execute(
                roles_table.insert().values(
                    id=role_id,
                    name=role_key,
                    description=role_desc,
                    is_system=is_sys,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        for pkey in perm_keys:
            rp_exists = bind.execute(
                sa.select(rp_table.c.role_id).where(
                    rp_table.c.role_id == target_role_id,
                    rp_table.c.permission_key == pkey,
                )
            ).first()
            if rp_exists is None:
                bind.execute(
                    rp_table.insert().values(
                        role_id=target_role_id,
                        permission_key=pkey,
                        created_at=now,
                    )
                )

    app_settings_table = sa.table(
        "app_settings",
        sa.column("id", sa.Integer()),
        sa.column("faq_cache_enabled", sa.Boolean()),
        sa.column("faq_window_days", sa.Integer()),
        sa.column("faq_min_frequency", sa.Integer()),
        sa.column("faq_cluster_similarity", sa.Float()),
        sa.column("faq_match_similarity", sa.Float()),
        sa.column("gap_rerank_threshold", sa.Float()),
        sa.column("version", sa.Integer()),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    if bind.execute(sa.select(app_settings_table.c.id).where(app_settings_table.c.id == 1)).first() is None:
        bind.execute(
            app_settings_table.insert().values(
                id=1,
                faq_cache_enabled=True,
                faq_window_days=30,
                faq_min_frequency=5,
                faq_cluster_similarity=0.85,
                faq_match_similarity=0.90,
                gap_rerank_threshold=0.30,
                version=1,
                updated_at=now,
            )
        )

    model_configs_table = sa.table(
        "model_configs",
        sa.column("id", sa.Uuid(as_uuid=True)),
        sa.column("name", sa.String(160)),
        sa.column("provider", sa.String(32)),
        sa.column("model_name", sa.String(160)),
        sa.column("base_url", sa.String(512)),
        sa.column("enabled", sa.Boolean()),
        sa.column("agent_enabled", sa.Boolean()),
        sa.column("is_default", sa.Boolean()),
        sa.column("supports_tools", sa.Boolean()),
        sa.column("supports_streaming", sa.Boolean()),
        sa.column("max_context_tokens", sa.Integer()),
        sa.column("max_output_tokens", sa.Integer()),
        sa.column("version", sa.Integer()),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    if bind.execute(sa.select(model_configs_table.c.id).limit(1)).first() is None:
        bind.execute(
            model_configs_table.insert(),
            [
                {
                    "id": QWEN_DEFAULT_MODEL_ID,
                    "name": "Qwen Plus",
                    "provider": "qwen",
                    "model_name": "qwen-plus",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "enabled": True,
                    "agent_enabled": True,
                    "is_default": True,
                    "supports_tools": True,
                    "supports_streaming": True,
                    "max_context_tokens": 32768,
                    "max_output_tokens": 4096,
                    "version": 1,
                    "updated_at": now,
                },
                {
                    "id": DEEPSEEK_DEFAULT_MODEL_ID,
                    "name": "DeepSeek",
                    "provider": "deepseek",
                    "model_name": "deepseek-v4-pro",
                    "base_url": "https://api.deepseek.com/v1",
                    "enabled": True,
                    "agent_enabled": True,
                    "is_default": False,
                    "supports_tools": True,
                    "supports_streaming": True,
                    "max_context_tokens": 32768,
                    "max_output_tokens": 4096,
                    "version": 1,
                    "updated_at": now,
                },
            ],
        )


def downgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text("DELETE FROM model_configs WHERE id IN (:q, :d)"),
        {"q": str(QWEN_DEFAULT_MODEL_ID), "d": str(DEEPSEEK_DEFAULT_MODEL_ID)},
    )
    bind.execute(sa.text("DELETE FROM app_settings WHERE id = 1"))
    role_ids = (SYSTEM_ADMIN_ROLE_ID, KNOWLEDGE_ADMIN_ROLE_ID, STANDARD_USER_ROLE_ID)
    for rid in role_ids:
        bind.execute(sa.text("DELETE FROM role_permissions WHERE role_id = :rid"), {"rid": str(rid)})
        bind.execute(sa.text("DELETE FROM roles WHERE id = :rid"), {"rid": str(rid)})
    for key, _n, _c, _d in PERMISSIONS:
        bind.execute(sa.text("DELETE FROM permissions WHERE key = :k"), {"k": key})
