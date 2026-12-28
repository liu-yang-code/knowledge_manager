"""Shared text normalization, hashing, token estimation, and safe truncation utilities."""

from __future__ import annotations

import hashlib
import re
import unicodedata

_WHITESPACE_RE = re.compile(r"\s+")
_TRAILING_PUNCT_RE = re.compile(r"[?？!！。.]+$")


def normalize_question_text(text: str) -> str:
    """Normalize a question for exact FAQ lookup, gap clustering, and analytics grouping."""
    normalized = unicodedata.normalize("NFKC", text)
    normalized = _WHITESPACE_RE.sub(" ", normalized).strip().lower()
    normalized = _TRAILING_PUNCT_RE.sub("", normalized).strip()
    return normalized


def sha256_text(text: str) -> str:
    """Return lowercase SHA-256 hex digest of UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    """Return lowercase SHA-256 hex digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def estimate_tokens(text: str) -> int:
    """Lightweight token estimator (~1.5 tokens/CJK char, ~0.25 tokens/ASCII char)."""
    if not text:
        return 0
    cjk_count = 0
    other_count = 0
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef":
            cjk_count += 1
        else:
            other_count += 1
    return max(1, int(cjk_count * 1.5 + other_count * 0.25 + 0.9999))


def truncate_to_chars(
    text: str,
    max_chars: int,
    *,
    suffix: str = "\n...[已截断]",
) -> str:
    """Truncate text safely to at most max_chars characters including suffix."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if len(suffix) >= max_chars:
        return suffix[:max_chars]
    return text[: max_chars - len(suffix)] + suffix
