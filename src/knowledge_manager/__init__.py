"""Knowledge Manager V1 backend package entrypoint."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from pydantic import ValidationError

from knowledge_manager.config import load_settings
from knowledge_manager.errors import ConfigurationError

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> int:
    """Run the FastAPI application via Uvicorn using runtime settings."""
    parser = argparse.ArgumentParser(prog="knowledge-manager", description="Knowledge Manager V1 API server")
    parser.add_argument("--host", type=str, default=None, help="Bind host override")
    parser.add_argument("--port", type=int, default=None, help="Bind port override")
    parser.add_argument("--reload", action="store_true", default=False, help="Enable auto-reload")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except (ConfigurationError, ValidationError, ValueError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    import uvicorn

    host = args.host or settings.app_host
    port = args.port or settings.app_port
    uvicorn.run(
        "knowledge_manager.main:create_app",
        factory=True,
        host=host,
        port=port,
        reload=args.reload,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
