"""Server-Sent Events formatting helper matching contracts/sse.v1.schema.json."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from typing import Any


def format_sse_frame(event_payload: dict[str, Any]) -> str:
    """Format a single SSE frame with matching id/event/data fields."""
    event_name = str(event_payload["event"])
    seq = int(event_payload["seq"])
    encoded = json.dumps(event_payload, ensure_ascii=False, separators=(",", ":"))
    return f"id: {seq}\nevent: {event_name}\ndata: {encoded}\n\n"


def encode_sse_stream(events: Iterable[dict[str, Any]]) -> Iterator[str]:
    """Yield formatted SSE frames for FastAPI StreamingResponse(media_type='text/event-stream')."""
    for payload in events:
        yield format_sse_frame(payload)
