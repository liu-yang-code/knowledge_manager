"""FastAPI application factory, lifecycle container, and middleware registration."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from knowledge_manager.config import RuntimeConfig, load_settings
from knowledge_manager.infrastructure.checkpointer import CheckpointerManager
from knowledge_manager.infrastructure.db import create_db_engine, create_session_factory
from knowledge_manager.infrastructure.embedding import EmbeddingClient
from knowledge_manager.infrastructure.llm import ChatModelFactory
from knowledge_manager.infrastructure.neo4j import Neo4jClient
from knowledge_manager.infrastructure.redis import RedisClient
from knowledge_manager.infrastructure.rerank import RerankClient
from knowledge_manager.infrastructure.storage import LocalFileStorage
from knowledge_manager.infrastructure.vision import VisionClient
from knowledge_manager.logging_utils import bind_log_context, configure_logging


@dataclass
class AppContainer:
    """Shared runtime resource container for both FastAPI and Celery workers."""

    settings: RuntimeConfig
    engine: Engine
    session_factory: sessionmaker[Session]
    redis: RedisClient
    neo4j: Neo4jClient
    storage: LocalFileStorage
    embedding: EmbeddingClient
    llm_factory: ChatModelFactory
    rerank: RerankClient
    vision: VisionClient
    checkpointer_manager: CheckpointerManager


def build_container(settings: RuntimeConfig) -> AppContainer:
    """Construct all infrastructure adapters from a validated RuntimeConfig."""
    engine = create_db_engine(settings.env.database_url)
    session_factory = create_session_factory(engine)
    redis_client = RedisClient(settings.env.redis_url)
    neo4j_client = Neo4jClient(
        settings.env.neo4j_uri,
        settings.env.neo4j_username,
        settings.env.neo4j_password.get_secret_value(),
    )
    storage = LocalFileStorage(settings.env.file_storage_root)
    embedding = EmbeddingClient(
        settings.embedding.service_url,
        model_version=settings.embedding.model,
        expected_dim=settings.embedding.dimensions,
        timeout_seconds=settings.embedding.request_timeout_seconds,
        max_batch_size=settings.embedding.batch_size,
    )
    llm_factory = ChatModelFactory(settings)
    rerank = RerankClient(
        settings.env.rerank_base_url,
        settings.env.rerank_api_key.get_secret_value(),
        settings.retrieval.rerank.model or "qwen3.7-text-rerank",
        default_timeout_seconds=float(settings.retrieval.rerank_timeout_seconds),
        max_candidates=settings.retrieval.rerank_max_candidates,
    )
    vision = VisionClient(settings)
    checkpointer_url = settings.env.langgraph_database_url or settings.env.database_url
    checkpointer_manager = CheckpointerManager(checkpointer_url)
    return AppContainer(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        redis=redis_client,
        neo4j=neo4j_client,
        storage=storage,
        embedding=embedding,
        llm_factory=llm_factory,
        rerank=rerank,
        vision=vision,
        checkpointer_manager=checkpointer_manager,
    )


def close_container(container: AppContainer) -> None:
    """Release all container resources cleanly in reverse dependency order."""
    for closer in (
        container.checkpointer_manager.close,
        container.vision.close,
        container.rerank.close,
        container.embedding.close,
        container.neo4j.close,
        container.redis.close,
        container.engine.dispose,
    ):
        try:
            closer()
        except Exception:
            pass


def register_request_id_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def _request_id_middleware(request: Request, call_next: Any) -> Response:
        request_id = request.headers.get("X-Request-ID") or str(uuid4())
        request.state.request_id = request_id
        with bind_log_context(request_id=request_id):
            response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response


def register_cors_middleware(app: FastAPI, settings: RuntimeConfig) -> None:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.auth.allowed_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


def create_app(
    settings: RuntimeConfig | None = None,
    *,
    container: AppContainer | None = None,
) -> FastAPI:
    """Build and configure the FastAPI application instance."""
    resolved_settings = settings or (container.settings if container is not None else load_settings())
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if container is not None:
            app.state.container = container
            yield
        else:
            runtime_container = build_container(resolved_settings)
            app.state.container = runtime_container
            try:
                yield
            finally:
                close_container(runtime_container)

    app = FastAPI(
        title="Knowledge Manager V1",
        version=resolved_settings.app.version,
        lifespan=lifespan,
    )
    if container is not None:
        app.state.container = container

    register_request_id_middleware(app)
    register_cors_middleware(app, resolved_settings)

    from knowledge_manager.api import build_api_router
    from knowledge_manager.api.error_handlers import register_exception_handlers

    register_exception_handlers(app)
    app.include_router(build_api_router())
    return app
