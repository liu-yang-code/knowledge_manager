"""Neo4j 5.x Bolt driver wrapper executing parameterized Cypher without business ACL logic."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from neo4j import GraphDatabase

logger = logging.getLogger(__name__)


class Neo4jClient:
    """Thin wrapper around the official Neo4j 5.x Bolt driver."""

    def __init__(
        self,
        uri: str,
        username: str,
        password: str,
        *,
        max_connection_pool_size: int = 16,
        connection_timeout: float = 5.0,
    ) -> None:
        self._driver = GraphDatabase.driver(
            uri,
            auth=(username, password),
            max_connection_pool_size=max_connection_pool_size,
            connection_timeout=connection_timeout,
        )

    def verify_connectivity(self) -> bool:
        try:
            self._driver.verify_connectivity()
            return True
        except Exception as exc:
            logger.warning("Neo4j connectivity check failed", extra={"extra_data": {"error_type": type(exc).__name__}})
            return False

    def execute_read(self, cypher: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        def _work(tx: Any) -> list[dict[str, Any]]:
            result = tx.run(cypher, dict(params))
            return [dict(record) for record in result]

        with self._driver.session() as session:
            return session.execute_read(_work)

    def execute_write(self, cypher: str, params: Mapping[str, Any]) -> dict[str, Any]:
        def _work(tx: Any) -> dict[str, Any]:
            result = tx.run(cypher, dict(params))
            summary = result.consume()
            counters = summary.counters
            return {
                "nodes_created": counters.nodes_created,
                "nodes_deleted": counters.nodes_deleted,
                "relationships_created": counters.relationships_created,
                "relationships_deleted": counters.relationships_deleted,
                "properties_set": counters.properties_set,
            }

        with self._driver.session() as session:
            return session.execute_write(_work)

    def ensure_constraints(self) -> None:
        statements = (
            "CREATE CONSTRAINT entity_key_unique IF NOT EXISTS FOR (e:Entity) REQUIRE e.entity_key IS UNIQUE",
            "CREATE CONSTRAINT evidence_key_unique IF NOT EXISTS FOR (v:Evidence) REQUIRE v.evidence_key IS UNIQUE",
        )
        with self._driver.session() as session:
            for stmt in statements:
                session.run(stmt).consume()

    def close(self) -> None:
        try:
            self._driver.close()
        except Exception:
            pass
