"""Operational CLI commands for explicit checkpointer setup and initial admin seeding."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from knowledge_manager.config import load_settings
from knowledge_manager.infrastructure.checkpointer import CheckpointerManager
from knowledge_manager.infrastructure.db import create_db_engine, create_session_factory, session_scope


def setup_checkpointer() -> int:
    """Explicitly initialize the isolated langgraph schema and PostgresSaver tables."""
    settings = load_settings()
    url = settings.env.langgraph_database_url or settings.env.database_url
    manager = CheckpointerManager(url)
    try:
        manager.setup()
    finally:
        manager.close()
    print("Initialized langgraph checkpointer schema successfully.")
    return 0


def seed_admin_user(username: str, password: str, department_name: str = "总部") -> int:
    """Create the initial system administrator account if it does not exist."""
    from knowledge_manager.iam.service import bootstrap_admin_user

    settings = load_settings()
    engine = create_db_engine(settings.env.database_url)
    factory = create_session_factory(engine)
    try:
        with session_scope(factory) as session:
            result = bootstrap_admin_user(
                session,
                settings=settings,
                username=username,
                password=password,
                department_name=department_name,
            )
    finally:
        engine.dispose()
    print(f"Seeded admin user '{username}' (created={result['created']}).")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="knowledge-manager", description="Operational CLI tools")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup-checkpointer", help="Initialize langgraph checkpointer schema")
    seed = sub.add_parser("seed-admin", help="Seed initial system_admin user")
    seed.add_argument("--username", required=True, help="Admin username")
    seed.add_argument("--password", required=True, help="Admin password")
    seed.add_argument("--department", default="总部", help="Root department name")
    args = parser.parse_args(argv)
    if args.command == "setup-checkpointer":
        return setup_checkpointer()
    if args.command == "seed-admin":
        return seed_admin_user(args.username, args.password, args.department)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
