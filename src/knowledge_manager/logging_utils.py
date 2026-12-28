"""Structured JSON logging, context propagation, and sensitive-field redaction."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
job_id_var: ContextVar[str | None] = ContextVar("job_id", default=None)
run_id_var: ContextVar[str | None] = ContextVar("run_id", default=None)
qa_id_var: ContextVar[str | None] = ContextVar("qa_id", default=None)

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "password",
    "passwd",
    "token",
    "authorization",
    "cookie",
    "api_key",
    "apikey",
    "secret",
    "credential",
    "raw_text",
    "image_bytes",
    "ocr_text",
)

_REDACTED: str = "***REDACTED***"


def redact_sensitive_fields(record_dict: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of record_dict with sensitive keys masked recursively."""
    sanitized: dict[str, Any] = {}
    for key, value in record_dict.items():
        lower_key = str(key).lower()
        if any(tok in lower_key for tok in _SENSITIVE_KEY_TOKENS):
            sanitized[key] = _REDACTED
        elif isinstance(value, Mapping):
            sanitized[key] = redact_sensitive_fields(value)
        elif isinstance(value, list):
            sanitized[key] = [
                redact_sensitive_fields(item) if isinstance(item, Mapping) else item
                for item in value
            ]
        else:
            sanitized[key] = value
    return sanitized


class _JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        ctx_fields = {
            "request_id": request_id_var.get(),
            "job_id": job_id_var.get(),
            "run_id": run_id_var.get(),
            "qa_id": qa_id_var.get(),
        }
        for key, val in ctx_fields.items():
            if val is not None:
                payload[key] = val
        extra_data = getattr(record, "extra_data", None)
        if isinstance(extra_data, Mapping):
            payload.update(redact_sensitive_fields(extra_data))
        if record.exc_info:
            payload["exception_type"] = record.exc_info[0].__name__ if record.exc_info[0] else "Exception"
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO", json_format: bool = True) -> None:
    """Configure root logger with structured JSON output and context redaction."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not root.handlers:
        handler = logging.StreamHandler()
        root.addHandler(handler)
    formatter: logging.Formatter = (
        _JsonLogFormatter()
        if json_format
        else logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    for handler in root.handlers:
        handler.setFormatter(formatter)


@contextmanager
def bind_log_context(
    *,
    request_id: str | None = None,
    job_id: str | None = None,
    run_id: str | None = None,
    qa_id: str | None = None,
) -> Iterator[None]:
    """Temporarily bind correlation identifiers into logging context vars."""
    tokens: list[tuple[ContextVar[str | None], Any]] = []
    if request_id is not None:
        tokens.append((request_id_var, request_id_var.set(request_id)))
    if job_id is not None:
        tokens.append((job_id_var, job_id_var.set(job_id)))
    if run_id is not None:
        tokens.append((run_id_var, run_id_var.set(run_id)))
    if qa_id is not None:
        tokens.append((qa_id_var, qa_id_var.set(qa_id)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
