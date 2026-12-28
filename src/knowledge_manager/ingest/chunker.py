"""Text sliding-window chunker and OCR/VL image enrichment."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from knowledge_manager.errors import BusinessValidationError, ErrorCode
from knowledge_manager.infrastructure.text_norm import estimate_tokens
from knowledge_manager.infrastructure.vision import VisionClient
from knowledge_manager.ingest.parsers import ExtractedImage, ParsedSection


@dataclass(frozen=True, slots=True)
class ChunkDraft:
    content: str
    content_type: str = "text"
    asset_id: UUID | None = None
    page: int | None = None
    section: str | None = None
    start_offset: int | None = None
    end_offset: int | None = None
    token_count: int = 0


def split_text_chunks(
    sections: Sequence[ParsedSection],
    *,
    chunk_size: int = 512,
    overlap: int = 80,
) -> list[ChunkDraft]:
    """Split parsed sections into overlapping chunks with exact character offsets."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    effective_overlap = min(max(overlap, 0), max(chunk_size - 1, 0))
    step = max(chunk_size - effective_overlap, 1)

    drafts: list[ChunkDraft] = []
    for sec in sections:
        text = sec.text.strip()
        if not text:
            continue
        if len(text) <= chunk_size:
            drafts.append(
                ChunkDraft(
                    content=text,
                    content_type="text",
                    page=sec.page,
                    section=sec.section,
                    start_offset=0,
                    end_offset=len(text),
                    token_count=estimate_tokens(text),
                )
            )
            continue

        pos = 0
        total = len(text)
        while pos < total:
            end = min(pos + chunk_size, total)
            if end < total:
                # Prefer breaking at whitespace or Chinese punctuation near the boundary
                window = text[pos:end]
                for sep in ("\n\n", "\n", "。", "！", "？", ". ", " "):
                    cut = window.rfind(sep)
                    if cut > chunk_size // 2:
                        end = pos + cut + len(sep)
                        break
            piece = text[pos:end].strip()
            if piece:
                drafts.append(
                    ChunkDraft(
                        content=piece,
                        content_type="text",
                        page=sec.page,
                        section=sec.section,
                        start_offset=pos,
                        end_offset=end,
                        token_count=estimate_tokens(piece),
                    )
                )
            if end >= total:
                break
            next_pos = max(end - effective_overlap, pos + 1)
            if next_pos <= pos:
                next_pos = pos + step
            pos = next_pos
    return drafts


def enrich_images_with_vision(
    images: Sequence[tuple[ExtractedImage, UUID]],
    vision: VisionClient,
    *,
    timeout_seconds: int = 120,
) -> list[ChunkDraft]:
    """Run OCR and VL description under outbound policy controls and emit image chunks."""
    if not images:
        return []

    drafts: list[ChunkDraft] = []
    for img, asset_id in images:
        parts: list[str] = []
        try:
            vision.assert_outbound_allowed(purpose="ingest_ocr")
            ocr_text, _ = vision.extract_ocr_text(
                img.data,
                img.content_type,
                purpose="ingest_ocr",
                timeout_seconds=float(timeout_seconds),
            )
            if ocr_text.strip():
                parts.append(f"[OCR]\n{ocr_text.strip()}")
        except BusinessValidationError as exc:
            if exc.code != ErrorCode.OUTBOUND_POLICY_BLOCKED:
                raise

        try:
            vision.assert_outbound_allowed(purpose="ingest_vl")
            vl_text, _ = vision.describe_image(
                img.data,
                img.content_type,
                purpose="ingest_vl",
                timeout_seconds=float(timeout_seconds),
            )
            if vl_text.strip():
                parts.append(f"[Visual]\n{vl_text.strip()}")
        except BusinessValidationError as exc:
            if exc.code != ErrorCode.OUTBOUND_POLICY_BLOCKED:
                raise

        combined = "\n\n".join(parts).strip()
        if not combined:
            continue
        drafts.append(
            ChunkDraft(
                content=combined,
                content_type="image_caption",
                asset_id=asset_id,
                page=img.page,
                section=img.section or img.filename,
                start_offset=0,
                end_offset=len(combined),
                token_count=estimate_tokens(combined),
            )
        )
    return drafts
