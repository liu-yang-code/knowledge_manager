"""Single-owner keyset cursor pagination utilities bound to query filter hashes."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Generic, TypeVar
from uuid import UUID

from knowledge_manager.errors import BusinessValidationError

T = TypeVar("T")
_MAX_CURSOR_LENGTH = 1024


@dataclass(frozen=True, slots=True)
class CursorPayload:
    sort_values: tuple[str, ...]
    filter_hash: str


@dataclass(frozen=True, slots=True)
class PageResult(Generic[T]):
    items: list[T]
    next_cursor: str | None


def _normalize_filter_value(value: object) -> object:
    if isinstance(value, (datetime,)):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _normalize_filter_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_normalize_filter_value(v) for v in value]
        if isinstance(value, (set, frozenset)):
            return sorted(items, key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True))
        return items
    return value


def _serialize_sort_value(value: datetime | UUID | str | int) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return str(value)


def compute_filter_hash(filters: Mapping[str, Any]) -> str:
    """Compute a stable 16-hex-char SHA-256 digest of normalized query filters."""
    normalized = _normalize_filter_value(filters)
    canonical = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def encode_cursor(
    sort_values: Sequence[datetime | UUID | str | int],
    filter_hash: str,
) -> str:
    """Encode keyset sort values and filter hash as unpadded base64url JSON."""
    if not sort_values:
        raise BusinessValidationError("Cursor sort_values cannot be empty")
    payload = {
        "s": [_serialize_sort_value(val) for val in sort_values],
        "f": filter_hash,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    if len(encoded) > _MAX_CURSOR_LENGTH:
        raise BusinessValidationError("Encoded cursor exceeds maximum length")
    return encoded


def decode_cursor(
    cursor: str,
    expected_filter_hash: str,
    expected_arity: int,
) -> tuple[str, ...]:
    """Decode and validate cursor structure, arity, and filter_hash match."""
    if not cursor or len(cursor) > _MAX_CURSOR_LENGTH:
        raise BusinessValidationError("Invalid cursor")
    try:
        padding = "=" * (-len(cursor) % 4)
        decoded = base64.urlsafe_b64decode((cursor + padding).encode("ascii"))
        payload = json.loads(decoded.decode("utf-8"))
    except Exception as exc:
        raise BusinessValidationError("Invalid cursor") from exc

    if not isinstance(payload, dict):
        raise BusinessValidationError("Invalid cursor")
    sort_values = payload.get("s")
    filter_hash = payload.get("f")
    if (
        not isinstance(sort_values, list)
        or len(sort_values) != expected_arity
        or not all(isinstance(v, str) for v in sort_values)
        or not isinstance(filter_hash, str)
    ):
        raise BusinessValidationError("Invalid cursor")
    if filter_hash != expected_filter_hash:
        raise BusinessValidationError("Cursor does not match current filter parameters")
    return tuple(sort_values)


def slice_page_rows(
    rows: Sequence[T],
    limit: int,
    key_fn: Callable[[T], Sequence[datetime | UUID | str | int]],
    filter_hash: str,
) -> PageResult[T]:
    """Trim limit+1 rows to limit and attach next_cursor when another page exists."""
    has_more = len(rows) > limit
    page_items = list(rows[:limit])
    next_cursor: str | None = None
    if has_more and page_items:
        next_cursor = encode_cursor(key_fn(page_items[-1]), filter_hash)
    return PageResult(items=page_items, next_cursor=next_cursor)
