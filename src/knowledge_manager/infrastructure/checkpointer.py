"""Official langgraph-checkpoint-postgres wrapper isolated in the langgraph schema."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)
_SCHEMA_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


class CheckpointerManager:
    """Manages PostgresSaver lifecycle, explicit DDL setup, and retention deletion."""

    def __init__(
        self,
        database_url: str,
        *,
        schema_name: str = "langgraph",
        min_size: int = 1,
        max_size: int = 8,
    ) -> None:
        if not _SCHEMA_NAME_RE.match(schema_name):
            raise ValueError(f"Invalid schema name: {schema_name}")
        self._database_url = database_url
        self._schema_name = schema_name
        self._min_size = min_size
        self._max_size = max_size
        self._pool: Any | None = None

    def build_psycopg_conninfo(self, database_url: str | None = None) -> str:
        url = database_url or self._database_url
        if url.startswith("postgresql+psycopg://"):
            return "postgresql://" + url[len("postgresql+psycopg://") :]
        if url.startswith("postgresql+psycopg2://"):
            return "postgresql://" + url[len("postgresql+psycopg2://") :]
        return url

    def _ensure_pool(self) -> Any:
        if self._pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            conninfo = self.build_psycopg_conninfo()
            self._pool = ConnectionPool(
                conninfo=conninfo,
                min_size=self._min_size,
                max_size=self._max_size,
                open=True,
                kwargs={
                    "autocommit": True,
                    "row_factory": dict_row,
                    "options": f"-csearch_path={self._schema_name},public",
                },
            )
        return self._pool

    def setup(self) -> None:
        """Create the isolated schema and execute official PostgresSaver.setup() explicitly."""
        from langgraph.checkpoint.postgres import PostgresSaver

        pool = self._ensure_pool()
        with pool.connection() as conn:
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {self._schema_name}")
            saver = PostgresSaver(conn)
            saver.setup()

    @contextmanager
    def get_saver(self) -> Iterator[Any]:
        """Yield a PostgresSaver bound to the managed connection pool."""
        from langgraph.checkpoint.postgres import PostgresSaver

        pool = self._ensure_pool()
        with pool.connection() as conn:
            yield PostgresSaver(conn)

    def check_ready(self) -> bool:
        try:
            pool = self._ensure_pool()
            with pool.connection() as conn:
                conn.execute(f"SELECT 1 FROM {self._schema_name}.checkpoints LIMIT 1")
            return True
        except Exception as exc:
            logger.warning(
                "Checkpointer readiness check failed",
                extra={"extra_data": {"error_type": type(exc).__name__}},
            )
            return False

    def delete_thread(self, thread_id: str) -> None:
        with self.get_saver() as saver:
            saver.delete_thread(thread_id)

    def close(self) -> None:
        if self._pool is not None:
            try:
                self._pool.close()
            except Exception:
                pass
            self._pool = None
