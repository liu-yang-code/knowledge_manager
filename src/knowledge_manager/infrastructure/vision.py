"""Aliyun Bailian OCR and VL client guarded by outbound policy switches."""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from typing import Literal

import httpx

from knowledge_manager.config import RuntimeConfig
from knowledge_manager.errors import BusinessValidationError, ErrorCode, UpstreamModelError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class VisionExtractionResult:
    ocr_text: str
    visual_description: str
    provider: str
    model: str
    usage_tokens: tuple[int | None, int | None]


class VisionClient:
    """Wraps DashScope OCR and VL endpoints with outbound policy enforcement."""

    def __init__(
        self,
        settings: RuntimeConfig,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._settings = settings
        self._client = http_client or httpx.Client(timeout=float(settings.upload.ocr_request_timeout_seconds))
        self._owns_client = http_client is None

    def assert_outbound_allowed(
        self,
        *,
        purpose: Literal["ingest_ocr", "ingest_vl", "chat_image"],
    ) -> None:
        if purpose == "ingest_ocr" and not self._settings.outbound_ocr_enabled:
            raise BusinessValidationError(
                "Outbound OCR is disabled by policy",
                code=ErrorCode.OUTBOUND_POLICY_BLOCKED,
            )
        if purpose == "ingest_vl" and not self._settings.outbound_vl_enabled:
            raise BusinessValidationError(
                "Outbound VL is disabled by policy",
                code=ErrorCode.OUTBOUND_POLICY_BLOCKED,
            )
        if purpose == "chat_image" and not (
            self._settings.outbound_ocr_enabled or self._settings.outbound_vl_enabled
        ):
            raise BusinessValidationError(
                "Outbound vision processing is disabled by policy",
                code=ErrorCode.OUTBOUND_POLICY_BLOCKED,
            )

    def _encode_data_url(self, image_bytes: bytes, content_type: str) -> str:
        encoded = base64.b64encode(image_bytes).decode("ascii")
        return f"data:{content_type};base64,{encoded}"

    def _call_chat_vision(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        image_bytes: bytes,
        content_type: str,
        prompt: str,
        purpose: str,
        timeout_seconds: float | None,
    ) -> tuple[str, tuple[int | None, int | None]]:
        if not api_key:
            raise BusinessValidationError(
                f"API key not configured for vision model {model}",
                code=ErrorCode.MODEL_CAPABILITY_UNAVAILABLE,
            )
        endpoint = base_url.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint = f"{endpoint}/chat/completions"
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": self._encode_data_url(image_bytes, content_type)}},
                    ],
                }
            ],
        }
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        timeout = timeout_seconds if timeout_seconds is not None else float(self._settings.upload.ocr_request_timeout_seconds)
        try:
            response = self._client.post(endpoint, json=payload, headers=headers, timeout=timeout)
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPError as exc:
            logger.warning(
                "Vision call failed",
                extra={"extra_data": {"purpose": purpose, "model": model, "bytes": len(image_bytes), "error_type": type(exc).__name__}},
            )
            raise UpstreamModelError(f"Vision model call failed: {type(exc).__name__}") from exc

        choices = body.get("choices") or []
        text_content = ""
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message") or {}
            content = message.get("content", "")
            if isinstance(content, str):
                text_content = content.strip()
        usage = body.get("usage") or {}
        in_tok = usage.get("prompt_tokens")
        out_tok = usage.get("completion_tokens")
        logger.info(
            "Vision call succeeded",
            extra={"extra_data": {"purpose": purpose, "model": model, "bytes": len(image_bytes)}},
        )
        return text_content, (
            int(in_tok) if in_tok is not None else None,
            int(out_tok) if out_tok is not None else None,
        )

    def extract_ocr_text(
        self,
        image_bytes: bytes,
        content_type: str,
        *,
        purpose: Literal["ingest_ocr", "chat_image"],
        timeout_seconds: float | None = None,
    ) -> tuple[str, tuple[int | None, int | None]]:
        self.assert_outbound_allowed(purpose=purpose)
        return self._call_chat_vision(
            base_url=self._settings.env.ocr_api_base_url,
            api_key=self._settings.env.ocr_api_key.get_secret_value(),
            model=self._settings.upload.ocr.model or "qwen3.5-ocr",
            image_bytes=image_bytes,
            content_type=content_type,
            prompt="Extract all legible text verbatim from this image. Preserve structure and numbers.",
            purpose=purpose,
            timeout_seconds=timeout_seconds,
        )

    def describe_image(
        self,
        image_bytes: bytes,
        content_type: str,
        *,
        purpose: Literal["ingest_vl", "chat_image"],
        timeout_seconds: float | None = None,
    ) -> tuple[str, tuple[int | None, int | None]]:
        self.assert_outbound_allowed(purpose=purpose)
        return self._call_chat_vision(
            base_url=self._settings.env.vl_api_base_url,
            api_key=self._settings.env.vl_api_key.get_secret_value(),
            model=self._settings.upload.vl.model or "qwen3-vl-plus",
            image_bytes=image_bytes,
            content_type=content_type,
            prompt="Provide a concise, factual visual description of diagrams, tables, charts, or UI shown in this image.",
            purpose=purpose,
            timeout_seconds=timeout_seconds,
        )

    def analyze_image(
        self,
        image_bytes: bytes,
        content_type: str,
        *,
        purpose_prefix: Literal["ingest", "chat_image"],
        timeout_seconds: float | None = None,
    ) -> VisionExtractionResult:
        ocr_purpose: Literal["ingest_ocr", "chat_image"] = "ingest_ocr" if purpose_prefix == "ingest" else "chat_image"
        vl_purpose: Literal["ingest_vl", "chat_image"] = "ingest_vl" if purpose_prefix == "ingest" else "chat_image"
        ocr_text, (ocr_in, ocr_out) = self.extract_ocr_text(
            image_bytes, content_type, purpose=ocr_purpose, timeout_seconds=timeout_seconds
        )
        vl_text, (vl_in, vl_out) = self.describe_image(
            image_bytes, content_type, purpose=vl_purpose, timeout_seconds=timeout_seconds
        )
        in_sum = (ocr_in or 0) + (vl_in or 0) if (ocr_in is not None or vl_in is not None) else None
        out_sum = (ocr_out or 0) + (vl_out or 0) if (ocr_out is not None or vl_out is not None) else None
        return VisionExtractionResult(
            ocr_text=ocr_text,
            visual_description=vl_text,
            provider=self._settings.upload.vl.primary or "aliyun_bailian_qwen_vl",
            model=f"{self._settings.upload.ocr.model}+{self._settings.upload.vl.model}",
            usage_tokens=(in_sum, out_sum),
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
