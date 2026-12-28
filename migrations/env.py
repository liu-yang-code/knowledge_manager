"""Alembic migration environment importing all public-schema ORM models cleanly."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

# Import all ORM model modules so Base.metadata registers every public table.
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
from knowledge_manager.config import load_settings
from knowledge_manager.infrastructure.db import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _get_url() -> str:
    env_url = os.environ.get("KM_MIGRATION_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if env_url:
        return env_url
    cfg_url = config.get_main_option("sqlalchemy.url")
    if cfg_url:
        return cfg_url
    return load_settings().env.database_url


def _include_object(obj: object, name: str | None, type_: str, reflected: bool, compare_to: object) -> bool:
    schema = getattr(obj, "schema", None)
    if schema == "langgraph":
        return False
    return True


def run_migrations_offline() -> None:
    url = _get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema="public" if url.startswith("postgresql") else None,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _get_url()
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = url
    connectable = config.attributes.get("connection")
    if connectable is None:
        engine = engine_from_config(
            section,
            prefix="sqlalchemy.",
            poolclass=pool.NullPool,
        )
        with engine.connect() as connection:
            _run_with_connection(connection, url)
    else:
        _run_with_connection(connectable, str(connectable.engine.url))


def _run_with_connection(connection: object, url: str) -> None:
    is_pg = str(getattr(getattr(connection, "dialect", None), "name", "")) == "postgresql" or url.startswith("postgresql")
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table_schema="public" if is_pg else None,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
