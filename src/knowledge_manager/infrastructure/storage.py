"""Controlled object storage protocol and local filesystem implementation."""

from __future__ import annotations

import hashlib
import io
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Protocol
from uuid import uuid4

from knowledge_manager.errors import BusinessValidationError, UploadLimitExceededError

_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class StoredObjectMeta:
    storage_key: str
    size_bytes: int
    sha256_digest: str


class ObjectStorageProtocol(Protocol):
    """Swappable file/object storage abstraction for V1 local FS and future S3/MinIO."""

    def put_stream(self, storage_key: str, stream: BinaryIO, *, max_bytes: int) -> StoredObjectMeta: ...

    def put_bytes(self, storage_key: str, data: bytes, *, max_bytes: int) -> StoredObjectMeta: ...

    def open_stream(self, storage_key: str) -> BinaryIO: ...

    def exists(self, storage_key: str) -> bool: ...

    def delete(self, storage_key: str) -> bool: ...


def sanitize_relative_path(raw_path: str) -> str:
    """Validate and normalize a relative path, rejecting traversal, drive letters, and NUL bytes."""
    if not raw_path or _CTRL_RE.search(raw_path):
        raise BusinessValidationError("Invalid relative path")
    candidate = raw_path.replace("\\", "/").strip()
    if candidate.startswith("/") or _DRIVE_RE.match(candidate):
        raise BusinessValidationError("Absolute paths are not allowed")
    posix = PurePosixPath(candidate)
    if posix.is_absolute():
        raise BusinessValidationError("Absolute paths are not allowed")
    parts: list[str] = []
    for part in posix.parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise BusinessValidationError("Path traversal segments are not allowed")
        parts.append(part)
    if not parts:
        raise BusinessValidationError("Relative path cannot be empty")
    return "/".join(parts)


def resolve_safe_path(root: Path, storage_key: str) -> Path:
    """Resolve storage_key strictly inside root, raising BusinessValidationError on escape."""
    safe_key = sanitize_relative_path(storage_key)
    resolved_root = root.resolve()
    target = (resolved_root / safe_key).resolve()
    if not target.is_relative_to(resolved_root):
        raise BusinessValidationError("Resolved storage path escapes storage root")
    return target


class LocalFileStorage:
    """Atomic local filesystem storage with SHA-256 hashing and size limits."""

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root(self) -> Path:
        return self._root

    def put_stream(self, storage_key: str, stream: BinaryIO, *, max_bytes: int) -> StoredObjectMeta:
        target = resolve_safe_path(self._root, storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        hasher = hashlib.sha256()
        total = 0
        try:
            with tmp_path.open("wb") as handle:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise UploadLimitExceededError(f"File exceeds maximum size of {max_bytes} bytes")
                    hasher.update(chunk)
                    handle.write(chunk)
            os.replace(tmp_path, target)
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise
        return StoredObjectMeta(
            storage_key=sanitize_relative_path(storage_key),
            size_bytes=total,
            sha256_digest=hasher.hexdigest(),
        )

    def put_bytes(self, storage_key: str, data: bytes, *, max_bytes: int) -> StoredObjectMeta:
        if len(data) > max_bytes:
            raise UploadLimitExceededError(f"File exceeds maximum size of {max_bytes} bytes")
        return self.put_stream(storage_key, io.BytesIO(data), max_bytes=max_bytes)

    def open_stream(self, storage_key: str) -> BinaryIO:
        target = resolve_safe_path(self._root, storage_key)
        if not target.is_file():
            raise FileNotFoundError(f"Stored object not found: {storage_key}")
        return target.open("rb")

    def exists(self, storage_key: str) -> bool:
        target = resolve_safe_path(self._root, storage_key)
        return target.is_file()

    def delete(self, storage_key: str) -> bool:
        target = resolve_safe_path(self._root, storage_key)
        if not target.exists():
            return False
        target.unlink()
        return True
