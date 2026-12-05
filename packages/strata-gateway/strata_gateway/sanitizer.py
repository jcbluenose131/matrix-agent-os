"""Strict multimodal image payload sanitizer for strata-gateway.

Blocks Strata's native local-file-path and external-URL image loading (SSRF / LFI vector)
by allowing ONLY inline base64-encoded raster images within strict count and size bounds.
"""
from __future__ import annotations

import base64
import re
from typing import Any

ALLOWED_IMAGE_MIMES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/webp",
        "image/gif",
        "image/bmp",
    }
)

_DATA_URI_RE = re.compile(
    r"^data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$",
    re.DOTALL,
)


class ImageSanitizationError(ValueError):
    """Raised when an incoming API request carries a disallowed or oversized image reference."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _validate_b64_payload(mime: str, b64_str: str, max_image_bytes: int) -> int:
    mime_l = (mime or "").strip().lower()
    if mime_l not in ALLOWED_IMAGE_MIMES:
        raise ImageSanitizationError(
            "disallowed_image_mime",
            f"Unsupported image media type {mime!r}; allowed: {sorted(ALLOWED_IMAGE_MIMES)}",
        )
    compact = re.sub(r"\s+", "", b64_str or "")
    if not compact:
        raise ImageSanitizationError("empty_image_data", "Base64 image payload is empty.")
    # Fast upper-bound byte check before decoding
    est_bytes = (len(compact) * 3) // 4
    if est_bytes > max_image_bytes + 64:
        raise ImageSanitizationError(
            "image_too_large",
            f"Image payload exceeds limit ({est_bytes} > {max_image_bytes} bytes).",
        )
    try:
        decoded = base64.b64decode(compact, validate=True)
    except Exception as exc:
        raise ImageSanitizationError("invalid_base64", f"Malformed base64 image payload: {exc}") from exc
    if len(decoded) > max_image_bytes:
        raise ImageSanitizationError(
            "image_too_large",
            f"Decoded image exceeds limit ({len(decoded)} > {max_image_bytes} bytes).",
        )
    return len(decoded)


def _validate_image_url_string(url_val: Any, max_image_bytes: int) -> int:
    if not isinstance(url_val, str) or not url_val.strip():
        raise ImageSanitizationError("invalid_image_url", "Image URL must be a non-empty base64 data URI.")
    s = url_val.strip()
    m = _DATA_URI_RE.match(s)
    if not m:
        low = s.lower()
        if low.startswith(("http://", "https://")):
            raise ImageSanitizationError(
                "disallowed_image_url_ssrf",
                "Remote/local HTTP(S) image URLs are blocked by strata-gateway security policy; send data:image/...;base64 instead.",
            )
        raise ImageSanitizationError(
            "disallowed_image_source",
            "Local filesystem paths and non-base64 image sources are strictly blocked; send data:image/...;base64 instead.",
        )
    return _validate_b64_payload(m.group(1), m.group(2), max_image_bytes)


def sanitize_request_payload(
    payload: dict[str, Any],
    *,
    max_images: int = 8,
    max_image_bytes: int = 20_971_520,
) -> dict[str, int]:
    """Inspect OpenAI / Anthropic / Responses payloads and reject any non-base64 image sources.

    Returns telemetry dict: {"images_checked": int, "total_image_bytes": int}.
    """
    if not isinstance(payload, dict):
        return {"images_checked": 0, "total_image_bytes": 0}

    checked = 0
    total_bytes = 0

    def _count(nbytes: int) -> None:
        nonlocal checked, total_bytes
        checked += 1
        total_bytes += nbytes
        if checked > max_images:
            raise ImageSanitizationError(
                "too_many_images",
                f"Request contains more than {max_images} images (limit={max_images}).",
            )

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return

        ntype = str(node.get("type") or "").strip().lower()

        # 1. OpenAI Chat Completions: {"type": "image_url", "image_url": {"url": "..."} | "..."}
        if ntype == "image_url" or "image_url" in node:
            img_field = node.get("image_url")
            if isinstance(img_field, dict):
                _count(_validate_image_url_string(img_field.get("url"), max_image_bytes))
            elif img_field is not None:
                _count(_validate_image_url_string(img_field, max_image_bytes))

        # 2. OpenAI Responses API: {"type": "input_image", "image_url": "..."} or file_id
        if ntype == "input_image":
            if "file_id" in node or "file_path" in node:
                raise ImageSanitizationError(
                    "disallowed_image_source",
                    "Local file_id/file_path image inputs are blocked; send data:image/...;base64.",
                )
            if "image_url" not in node:
                raise ImageSanitizationError(
                    "invalid_image_url",
                    "input_image requires a base64 data URI in image_url.",
                )

        # 3. Anthropic Messages API: {"type": "image", "source": {"type": "base64", "media_type": ..., "data": ...}}
        if ntype == "image":
            src = node.get("source")
            if not isinstance(src, dict):
                raise ImageSanitizationError(
                    "disallowed_image_source",
                    "Anthropic image block must include a base64 source object.",
                )
            src_type = str(src.get("type") or "").strip().lower()
            if src_type != "base64":
                raise ImageSanitizationError(
                    "disallowed_image_source",
                    f"Anthropic image source type {src_type!r} is blocked; only 'base64' is permitted.",
                )
            _count(_validate_b64_payload(str(src.get("media_type") or ""), str(src.get("data") or ""), max_image_bytes))

        # 4. Catch stray file/path image aliases
        if ntype in ("image_file", "local_image", "input_file"):
            raise ImageSanitizationError(
                "disallowed_image_source",
                f"Block type {ntype!r} is blocked on external API gateway.",
            )

        for k, v in node.items():
            if k == "image_url":
                continue
            if isinstance(v, (dict, list)):
                _walk(v)

    _walk(payload)
    return {"images_checked": checked, "total_image_bytes": total_bytes}
