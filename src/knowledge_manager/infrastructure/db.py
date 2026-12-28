"""SQLAlchemy 2.0 declarative base, engine factory, session management, and readiness checks."""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, JSON, MetaData, create_engine, event, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.types import TypeDecorator, UserDefinedType

from knowledge_manager.errors import BusinessValidationError, DependencyNotReadyError

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Single declarative base shared by all domain ORM models."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


JSONDict = JSON().with_variant(JSONB(), "postgresql")


class HalfVecType(UserDefinedType[Any]):
    """PostgreSQL pgvector halfvec(dim) type with safe generic fallback for unit compilation."""

    cache_ok = True

    def __init__(self, dim: int = 1024) -> None:
        self.dim = dim

    def get_col_spec(self, **kw: Any) -> str:
        return f"halfvec({self.dim})"


class PortableHalfVec(TypeDecorator[Any]):
    """Uses halfvec(dim) on PostgreSQL and TEXT on other dialects for unit test compatibility."""

    impl = JSON
    cache_ok = True

    def __init__(self, dim: int = 1024) -> None:
        super().__init__()
        self.dim = dim

    def load_dialect_impl(self, dialect: Any) -> Any:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(HalfVecType(self.dim))
        return dialect.type_descriptor(JSON())

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        if value is None:
            return None
        if dialect.name == "postgresql" and isinstance(value, (list, tuple)):
            return format_halfvec_literal(value, expected_dim=self.dim)
        return value

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        if value is None or isinstance(value, list):
            return value
        if isinstance(value, str):
            stripped = value.strip().strip("[]")
            if not stripped:
                return []
            return [float(x) for x in stripped.split(",")]
        return value


def create_db_engine(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 10,
    pool_timeout: int = 30,
    statement_timeout_ms: int | None = 30000,
) -> Engine:
    """Create a configured SQLAlchemy engine using psycopg 3 for PostgreSQL."""
    if database_url.startswith("sqlite"):
        return create_engine(database_url, future=True)

    engine = create_engine(
        database_url,
        future=True,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
    )

    @event.listens_for(engine, "connect")
    def _set_session_settings(dbapi_conn: Any, _connection_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("SET TIME ZONE 'UTC'")
            if statement_timeout_ms is not None and statement_timeout_ms > 0:
                cursor.execute(f"SET statement_timeout = {int(statement_timeout_ms)}")
        finally:
            cursor.close()

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a non-expiring, non-autoflushing SQLAlchemy session factory."""
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False, future=True)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide a transactional unit-of-work session that commits or rolls back cleanly."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def check_database_ready(engine: Engine) -> dict[str, Any]:
    """Verify database connectivity and presence of vector and pg_search extensions."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            rows = conn.execute(
                text("SELECT extname, extversion FROM pg_extension WHERE extname IN ('vector', 'pg_search')")
            ).all()
            extensions = {str(row[0]): str(row[1]) for row in rows}
    except Exception as exc:
        raise DependencyNotReadyError(f"Database connectivity check failed: {type(exc).__name__}") from exc
    missing = {"vector", "pg_search"} - set(extensions.keys())
    if missing:
        raise DependencyNotReadyError(f"Missing required PostgreSQL extensions: {sorted(missing)}")
    return {"ok": True, "extensions": extensions}


def check_alembic_schema(engine: Engine, expected_revision: str | None = None) -> bool:
    """Check alembic_version table to confirm migrations are applied."""
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).first()
            if row is None:
                return False
            if expected_revision is not None:
                return str(row[0]) == expected_revision
            return True
    except Exception:
        return False


def format_halfvec_literal(vector: Sequence[float], expected_dim: int = 1024) -> str:
    """Validate vector dimensions and finite values, returning pgvector halfvec literal."""
    if len(vector) != expected_dim:
        raise BusinessValidationError(f"Expected vector dimension {expected_dim}, got {len(vector)}")
    parts: list[str] = []
    for val in vector:
        fval = float(val)
        if not math.isfinite(fval):
            raise BusinessValidationError("Vector contains non-finite value (NaN or Inf)")
        parts.append(repr(fval))
    return "[" + ",".join(parts) + "]"
