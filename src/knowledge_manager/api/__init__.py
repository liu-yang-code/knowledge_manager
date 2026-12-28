"""Top-level FastAPI API router aggregating all v1 endpoints and health probes."""

from __future__ import annotations

from fastapi import APIRouter

from knowledge_manager.api.routers import (
    agent,
    analytics,
    auth,
    automation,
    chat,
    faq,
    gaps,
    graph,
    health,
    ingest,
    knowledge,
    organization,
    retrieval,
    settings,
)


def build_api_router() -> APIRouter:
    """Assemble all domain routers preserving static-before-parameterized route precedence."""
    root = APIRouter()
    root.include_router(health.router)
    root.include_router(auth.router)
    root.include_router(organization.router)
    root.include_router(ingest.router)
    root.include_router(knowledge.router)
    root.include_router(retrieval.router)
    root.include_router(graph.router)
    root.include_router(chat.router)
    root.include_router(faq.router)
    root.include_router(gaps.router)
    root.include_router(analytics.router)
    root.include_router(settings.router)
    root.include_router(agent.router)
    root.include_router(automation.router)
    return root


__all__ = ["build_api_router"]
