"""Redis 7 connection pool wrapper with explicit TTL caching, short locks, and Pub/Sub."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

import redis

logger = logging.getLogger(__name__)

_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""


class RedisClient:
    """Thin Redis adapter ensuring TTL enforcement and graceful cache degradation."""

    def __init__(self, redis_url: str, *, socket_timeout: float = 3.0) -> None:
        self._client = redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_timeout=socket_timeout,
            socket_connect_timeout=socket_timeout,
        )

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception as exc:
            logger.warning("Redis ping failed", extra={"extra_data": {"error_type": type(exc).__name__}})
            return False

    def get_json(self, key: str) -> dict[str, Any] | None:
        try:
            raw = self._client.get(key)
            if raw is None:
                return None
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.warning(
                "Redis get_json degraded",
                extra={"extra_data": {"key": key, "error_type": type(exc).__name__}},
            )
            return None

    def set_json(self, key: str, value: Mapping[str, Any], *, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        try:
            serialized = json.dumps(value, ensure_ascii=False, default=str)
            self._client.set(key, serialized, ex=int(ttl_seconds))
        except Exception as exc:
            logger.warning(
                "Redis set_json degraded",
                extra={"extra_data": {"key": key, "error_type": type(exc).__name__}},
            )

    def delete_keys(self, *keys: str) -> int:
        if not keys:
            return 0
        try:
            return int(self._client.delete(*keys))
        except Exception as exc:
            logger.warning(
                "Redis delete_keys degraded",
                extra={"extra_data": {"error_type": type(exc).__name__}},
            )
            return 0

    def scan_delete(self, prefix: str, *, count: int = 200) -> int:
        deleted = 0
        try:
            cursor = 0
            pattern = f"{prefix}*"
            while True:
                cursor, keys = self._client.scan(cursor=cursor, match=pattern, count=count)
                if keys:
                    deleted += int(self._client.delete(*keys))
                if cursor == 0:
                    break
        except Exception as exc:
            logger.warning(
                "Redis scan_delete degraded",
                extra={"extra_data": {"prefix": prefix, "error_type": type(exc).__name__}},
            )
        return deleted

    def acquire_lock(self, key: str, *, token: str, ttl_seconds: int) -> bool:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        try:
            return bool(self._client.set(key, token, nx=True, ex=int(ttl_seconds)))
        except Exception as exc:
            logger.warning(
                "Redis acquire_lock failed",
                extra={"extra_data": {"key": key, "error_type": type(exc).__name__}},
            )
            return False

    def release_lock(self, key: str, *, token: str) -> bool:
        try:
            return bool(self._client.eval(_RELEASE_LOCK_LUA, 1, key, token))
        except Exception as exc:
            logger.warning(
                "Redis release_lock failed",
                extra={"extra_data": {"key": key, "error_type": type(exc).__name__}},
            )
            return False

    def publish_event(self, channel: str, payload: Mapping[str, Any]) -> None:
        try:
            self._client.publish(channel, json.dumps(payload, ensure_ascii=False, default=str))
        except Exception as exc:
            logger.warning(
                "Redis publish_event degraded",
                extra={"extra_data": {"channel": channel, "error_type": type(exc).__name__}},
            )

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass
