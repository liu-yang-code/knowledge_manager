"""Redis versioned exact-match cache for published FAQs (`km:faq:*`)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from knowledge_manager.infrastructure.redis import RedisClient
from knowledge_manager.infrastructure.text_norm import sha256_text


@dataclass(frozen=True, slots=True)
class CachedFaqPayload:
    faq_id: UUID
    answer: str
    publish_version: int
    source_document_ids: tuple[UUID, ...]

    def to_json(self) -> dict[str, Any]:
        return {
            "faq_id": str(self.faq_id),
            "answer": self.answer,
            "publish_version": self.publish_version,
            "source_document_ids": [str(doc_id) for doc_id in self.source_document_ids],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> CachedFaqPayload:
        return cls(
            faq_id=UUID(str(data["faq_id"])),
            answer=str(data["answer"]),
            publish_version=int(data["publish_version"]),
            source_document_ids=tuple(UUID(str(x)) for x in (data.get("source_document_ids") or [])),
        )


def build_faq_exact_key(normalized_question: str, publish_version: int | None = None) -> str:
    digest = sha256_text(normalized_question)[:32]
    if publish_version is not None:
        return f"km:faq:exact:{digest}:v{publish_version}"
    return f"km:faq:exact:{digest}"


def get_cached_faq_entry(
    redis: RedisClient,
    *,
    normalized_question: str,
    expected_publish_version: int | None = None,
) -> CachedFaqPayload | None:
    key = build_faq_exact_key(normalized_question, expected_publish_version)
    data = redis.get_json(key)
    if not isinstance(data, dict) or "faq_id" not in data:
        return None
    try:
        parsed = CachedFaqPayload.from_json(data)
    except Exception:
        return None
    if expected_publish_version is not None and parsed.publish_version != expected_publish_version:
        return None
    return parsed


def set_cached_faq_entry(
    redis: RedisClient,
    *,
    normalized_question: str,
    payload: CachedFaqPayload,
    ttl_seconds: int,
) -> None:
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive for FAQ cache entries")
    redis.set_json(
        build_faq_exact_key(normalized_question, None),
        payload.to_json(),
        ttl_seconds=ttl_seconds,
    )
    redis.set_json(
        build_faq_exact_key(normalized_question, payload.publish_version),
        payload.to_json(),
        ttl_seconds=ttl_seconds,
    )


def invalidate_faq_cache(
    redis: RedisClient | None,
    *,
    normalized_question: str | None = None,
) -> int:
    if redis is None:
        return 0
    if normalized_question is not None:
        digest = sha256_text(normalized_question)[:32]
        return redis.scan_delete(f"km:faq:exact:{digest}*")
    return redis.scan_delete("km:faq:*")
