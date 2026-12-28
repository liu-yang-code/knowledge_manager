"""Explicit V1 Agent tool registry with risk metadata, truncation, and idempotent write receipts."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, sessionmaker

from knowledge_manager.agent import repository as repo
from knowledge_manager.agent.models import ToolEffect
from knowledge_manager.graph import query_graph_evidence
from knowledge_manager.iam import Principal, is_document_readable
from knowledge_manager.infrastructure.text_norm import sha256_text, truncate_to_chars
from knowledge_manager.knowledge import DocumentScope, get_document_meta, list_chunks_by_generation
from knowledge_manager.retrieval import search_evidence


@dataclass(frozen=True, slots=True)
class ToolRiskMetadata:
    name: str
    risk: Literal["read", "write", "destructive"]
    requires_approval: bool
    description: str


class _SearchKnowledgeArgs(BaseModel):
    query: str = Field(min_length=1, max_length=2000)


class _ReadDocumentArgs(BaseModel):
    document_id: str = Field(min_length=1, max_length=64)
    offset: int = Field(default=0, ge=0)


class _SearchGraphArgs(BaseModel):
    query: str = Field(min_length=1, max_length=2000)


class _TestWriteArgs(BaseModel):
    action_note: str = Field(min_length=1, max_length=1000)
    target: str = Field(min_length=1, max_length=200)


def compute_tool_call_key(tool_name: str, args: Mapping[str, Any], call_id: str | None = None) -> str:
    """Build a deterministic idempotency key for an approval or write-effect record."""
    canonical = json.dumps(dict(args), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    raw = f"{tool_name}:{call_id or ''}:{canonical}"
    return sha256_text(raw)[:48]


class ToolRegistry:
    """Registry of the 4 explicit V1 Agent tools bound to live ACL and DB sessions."""

    def __init__(self) -> None:
        self._meta: dict[str, ToolRiskMetadata] = {
            "search_knowledge": ToolRiskMetadata(
                name="search_knowledge",
                risk="read",
                requires_approval=False,
                description="Search authorized knowledge base chunks using hybrid retrieval.",
            ),
            "read_document": ToolRiskMetadata(
                name="read_document",
                risk="read",
                requires_approval=False,
                description="Read active generation text chunks of an authorized document.",
            ),
            "search_graph": ToolRiskMetadata(
                name="search_graph",
                risk="read",
                requires_approval=False,
                description="Search authorized knowledge graph evidence triples.",
            ),
            "test_write": ToolRiskMetadata(
                name="test_write",
                risk="write",
                requires_approval=True,
                description="Perform a guarded write action note with approval and idempotent receipt.",
            ),
        }
        self._args_models: dict[str, type[BaseModel]] = {
            "search_knowledge": _SearchKnowledgeArgs,
            "read_document": _ReadDocumentArgs,
            "search_graph": _SearchGraphArgs,
            "test_write": _TestWriteArgs,
        }

    def get_metadata(self, tool_name: str) -> ToolRiskMetadata | None:
        return self._meta.get(tool_name)

    def list_metadata(self) -> list[ToolRiskMetadata]:
        return list(self._meta.values())

    def validate_args(self, tool_name: str, raw_args: Mapping[str, Any]) -> dict[str, Any]:
        model = self._args_models.get(tool_name)
        if model is None:
            raise ValueError(f"Unknown tool: {tool_name}")
        validated = model.model_validate(dict(raw_args))
        return validated.model_dump()

    def build_langchain_tools(self) -> list[StructuredTool]:
        """Build schema-only StructuredTool objects for chat model tool binding."""

        def _noop(**_kwargs: Any) -> str:
            return ""

        return [
            StructuredTool.from_function(
                func=_noop,
                name=name,
                description=meta.description,
                args_schema=self._args_models[name],
            )
            for name, meta in self._meta.items()
        ]

    def execute(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        *,
        session_factory: sessionmaker[Session],
        container: Any,
        principal: Principal,
        scope: DocumentScope,
        run_id: UUID,
        tool_call_key: str,
        max_chars: int = 24000,
    ) -> tuple[str, bool]:
        """Execute a validated tool call and return (truncated_output, needs_reconciliation)."""
        meta = self.get_metadata(tool_name)
        if meta is None:
            return truncate_to_chars(f"Error: unknown tool '{tool_name}'", max_chars), False

        if tool_name == "search_knowledge":
            with session_factory() as session:
                out = search_evidence(
                    session,
                    container.settings,
                    container.embedding,
                    container.rerank,
                    container.neo4j,
                    principal=principal,
                    query=str(args["query"]),
                    scope_mode=scope.mode,
                    selected_kb_ids=scope.knowledge_base_ids,
                    top_k=5,
                )
            lines = [
                f"[{idx}] {item.title} (doc={item.document_id}, gen={item.generation}): {item.excerpt}"
                for idx, item in enumerate(out.items, start=1)
            ]
            body = "\n".join(lines) if lines else "No authorized matching evidence found."
            if out.has_restricted:
                body += "\n[Notice: some matching sources are restricted and omitted.]"
            return truncate_to_chars(body, max_chars), False

        if tool_name == "read_document":
            try:
                doc_id = UUID(str(args["document_id"]))
            except ValueError:
                return truncate_to_chars("Error: invalid document_id UUID", max_chars), False
            offset = int(args.get("offset", 0))
            with session_factory() as session:
                if not is_document_readable(session, doc_id, principal):
                    return truncate_to_chars("Error: document not found or access denied", max_chars), False
                doc = get_document_meta(session, doc_id)
                if doc is None or doc.active_generation is None:
                    return truncate_to_chars("Error: document has no active generation", max_chars), False
                if scope.mode == "selection" and doc.knowledge_base_id not in scope.knowledge_base_ids:
                    return truncate_to_chars("Error: document is outside selected scope", max_chars), False
                chunks = list_chunks_by_generation(session, doc_id, doc.active_generation)
                joined = "\n".join(ch.content for ch in chunks)
                if offset >= len(joined):
                    return truncate_to_chars("", max_chars), False
                return truncate_to_chars(joined[offset : offset + max_chars], max_chars), False

        if tool_name == "search_graph":
            with session_factory() as session:
                triples, has_restricted = query_graph_evidence(
                    session,
                    container.neo4j,
                    principal=principal,
                    scope=scope,
                    query=str(args["query"]),
                    limit=10,
                )
            lines = [
                f"{t.subject} -{t.predicate}-> {t.object} (doc={t.source_document_id}, gen={t.source_generation})"
                for t in triples
            ]
            body = "\n".join(lines) if lines else "No authorized graph evidence found."
            if has_restricted:
                body += "\n[Notice: some graph sources are restricted and omitted.]"
            return truncate_to_chars(body, max_chars), False

        if tool_name == "test_write":
            now = datetime.now(UTC)
            with session_factory() as session:
                existing = repo.get_tool_effect(session, agent_run_id=run_id, tool_call_key=tool_call_key)
                if existing is not None:
                    return (
                        truncate_to_chars(
                            json.dumps(existing.result_json, ensure_ascii=False),
                            max_chars,
                        ),
                        existing.effect_status == "reconcile",
                    )
                result_payload = {
                    "status": "committed",
                    "target": str(args["target"]),
                    "action_note": str(args["action_note"]),
                    "tool_call_key": tool_call_key,
                    "recorded_at": now.isoformat(),
                }
                effect = ToolEffect(
                    id=uuid4(),
                    agent_run_id=run_id,
                    tool_name=tool_name,
                    tool_call_key=tool_call_key,
                    effect_status="committed",
                    result_json=result_payload,
                    created_at=now,
                )
                session.add(effect)
                session.commit()
            return truncate_to_chars(json.dumps(result_payload, ensure_ascii=False), max_chars), False

        return truncate_to_chars(f"Error: unhandled tool '{tool_name}'", max_chars), False
