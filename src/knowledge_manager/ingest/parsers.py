"""File magic/extension detection and multi-format document parsers."""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from docx import Document as DocxDocument
from pypdf import PdfReader

from knowledge_manager.errors import BusinessValidationError, ErrorCode

SupportedFileType = Literal["txt", "md", "pdf", "docx", "doc", "jpg", "jpeg", "png"]

_ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {"txt", "md", "pdf", "docx", "doc", "jpg", "jpeg", "png"}
)


@dataclass(frozen=True, slots=True)
class ParsedSection:
    text: str
    page: int | None = None
    section: str | None = None


@dataclass(frozen=True, slots=True)
class ExtractedImage:
    filename: str
    content_type: str
    data: bytes
    page: int | None = None
    section: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    file_type: SupportedFileType
    sections: list[ParsedSection] = field(default_factory=list)
    images: list[ExtractedImage] = field(default_factory=list)


def detect_file_type(filename: str, head_bytes: bytes) -> SupportedFileType:
    """Validate file extension and magic header; reject unsupported/mismatched types."""
    ext = Path(filename or "").suffix.lower().lstrip(".")
    if ext not in _ALLOWED_EXTENSIONS:
        raise BusinessValidationError(
            f"Unsupported file extension: .{ext or 'none'}",
            code=ErrorCode.VALIDATION_ERROR,
        )

    if ext == "pdf":
        if not head_bytes.startswith(b"%PDF-"):
            raise BusinessValidationError("Invalid PDF magic bytes", code=ErrorCode.VALIDATION_ERROR)
        return "pdf"

    if ext == "png":
        if not head_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise BusinessValidationError("Invalid PNG magic bytes", code=ErrorCode.VALIDATION_ERROR)
        return "png"

    if ext in {"jpg", "jpeg"}:
        if not head_bytes.startswith(b"\xff\xd8\xff"):
            raise BusinessValidationError("Invalid JPEG magic bytes", code=ErrorCode.VALIDATION_ERROR)
        return ext  # type: ignore[return-value]

    if ext == "docx":
        if not head_bytes.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            raise BusinessValidationError("Invalid DOCX archive signature", code=ErrorCode.VALIDATION_ERROR)
        return "docx"

    if ext == "doc":
        if not head_bytes.startswith((b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"PK\x03\x04", b"{\\rtf")):
            if b"\x00" in head_bytes[:256]:
                raise BusinessValidationError("Invalid DOC header", code=ErrorCode.VALIDATION_ERROR)
        return "doc"

    if b"\x00" in head_bytes[:1024]:
        raise BusinessValidationError("Binary content is not allowed in text/markdown file", code=ErrorCode.VALIDATION_ERROR)
    return ext  # type: ignore[return-value]


def decode_text_bytes(data: bytes) -> str:
    """Decode text bytes trying UTF-8 (with BOM) first and GBK fallback."""
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _extract_docx_images(data: bytes) -> list[ExtractedImage]:
    images: list[ExtractedImage] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for member in sorted(zf.namelist()):
                if not member.startswith("word/media/"):
                    continue
                suffix = Path(member).suffix.lower().lstrip(".")
                if suffix not in {"png", "jpg", "jpeg"}:
                    continue
                raw = zf.read(member)
                ctype = "image/png" if suffix == "png" else "image/jpeg"
                images.append(
                    ExtractedImage(
                        filename=Path(member).name,
                        content_type=ctype,
                        data=raw,
                        page=None,
                        section=None,
                    )
                )
    except zipfile.BadZipFile:
        return []
    return images


def _extract_doc_readable_text(data: bytes) -> str:
    for marker_encoding in ("utf-8", "gb18030", "utf-16le"):
        try:
            decoded = data.decode(marker_encoding, errors="ignore")
            lines = [line.strip() for line in decoded.splitlines() if len(line.strip()) >= 2]
            filtered = [line for line in lines if sum(1 for ch in line if ch.isprintable()) / max(len(line), 1) > 0.8]
            if filtered:
                return "\n".join(filtered)
        except Exception:
            continue
    return ""


def parse_document_bytes(
    file_type: SupportedFileType,
    data: bytes,
    *,
    filename: str = "document",
    max_pdf_pages: int = 200,
) -> ParsedDocument:
    """Parse raw uploaded document bytes into normalized text sections and extracted images."""
    if file_type in {"txt", "md"}:
        text = decode_text_bytes(data).strip()
        sections = [ParsedSection(text=text, page=None, section=None)] if text else []
        return ParsedDocument(file_type=file_type, sections=sections)

    if file_type in {"jpg", "jpeg", "png"}:
        ctype = "image/png" if file_type == "png" else "image/jpeg"
        return ParsedDocument(
            file_type=file_type,
            sections=[],
            images=[ExtractedImage(filename=Path(filename).name or f"image.{file_type}", content_type=ctype, data=data, page=1)],
        )

    if file_type == "pdf":
        try:
            reader = PdfReader(io.BytesIO(data))
        except Exception as exc:
            raise BusinessValidationError(f"Failed to read PDF: {type(exc).__name__}", code=ErrorCode.VALIDATION_ERROR) from exc
        if len(reader.pages) > max_pdf_pages:
            raise BusinessValidationError(
                f"PDF exceeds maximum allowed {max_pdf_pages} pages",
                code=ErrorCode.UPLOAD_LIMIT_EXCEEDED,
            )
        sections: list[ParsedSection] = []
        images: list[ExtractedImage] = []
        for idx, page_obj in enumerate(reader.pages, start=1):
            text = (page_obj.extract_text() or "").strip()
            if text:
                sections.append(ParsedSection(text=text, page=idx, section=f"Page {idx}"))
            try:
                for img_idx, img in enumerate(getattr(page_obj, "images", ()), start=1):
                    img_data = getattr(img, "data", b"")
                    img_name = getattr(img, "name", f"page_{idx}_img_{img_idx}.png")
                    suffix = Path(img_name).suffix.lower().lstrip(".")
                    if suffix not in {"png", "jpg", "jpeg"} or not img_data:
                        continue
                    ctype = "image/png" if suffix == "png" else "image/jpeg"
                    images.append(
                        ExtractedImage(
                            filename=Path(img_name).name,
                            content_type=ctype,
                            data=img_data,
                            page=idx,
                            section=f"Page {idx}",
                        )
                    )
            except Exception:
                pass
        return ParsedDocument(file_type=file_type, sections=sections, images=images)

    if file_type == "docx":
        try:
            doc = DocxDocument(io.BytesIO(data))
        except Exception as exc:
            raise BusinessValidationError(f"Failed to read DOCX: {type(exc).__name__}", code=ErrorCode.VALIDATION_ERROR) from exc
        sections = []
        current_heading: str | None = None
        buf: list[str] = []
        for para in doc.paragraphs:
            text = para.text.strip()
            if not text:
                continue
            style_name = getattr(getattr(para, "style", None), "name", "") or ""
            if style_name.lower().startswith("heading"):
                if buf:
                    sections.append(ParsedSection(text="\n".join(buf), section=current_heading))
                    buf = []
                current_heading = text[:200]
            buf.append(text)
        for tbl in doc.tables:
            for row in tbl.rows:
                cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                if cells:
                    buf.append(" | ".join(cells))
        if buf:
            sections.append(ParsedSection(text="\n".join(buf), section=current_heading))
        return ParsedDocument(file_type="docx", sections=sections, images=_extract_docx_images(data))

    if file_type == "doc":
        if data.startswith(b"PK\x03\x04"):
            return parse_document_bytes("docx", data, filename=filename, max_pdf_pages=max_pdf_pages)
        text = _extract_doc_readable_text(data)
        if not text:
            raise BusinessValidationError(
                "Legacy binary .doc could not be parsed cleanly; please upload .docx or .pdf",
                code=ErrorCode.VALIDATION_ERROR,
            )
        return ParsedDocument(file_type="doc", sections=[ParsedSection(text=text)])

    raise BusinessValidationError(f"Unsupported file type: {file_type}", code=ErrorCode.VALIDATION_ERROR)
