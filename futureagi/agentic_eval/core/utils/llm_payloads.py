"""
Utilities for building provider-aware LLM message content blocks.

This module provides helper functions to standardize various input types
(images, audio, PDFs, etc.) into the appropriate content block format for
different LLM providers (OpenAI, Vertex AI, Bedrock, etc.).
"""

import base64
import io
import json
import mimetypes
import re
from collections.abc import Sequence
from typing import Any

import structlog
from PIL import Image

from agentic_eval.core.utils.model_config import LiteLlmProvider
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from tfc.utils.ssrf_guard import SsrfBlocked, safe_fetch
from tfc.utils.storage import download_image_from_url

logger = structlog.get_logger(__name__)

_MAX_PDF_DOWNLOAD_BYTES = 50 * 1024 * 1024
_MEDIA_FETCH_TIMEOUT_SECONDS = 30

ContentBlock = dict[str, Any]
Message = dict[str, Any]


def _provider_value(provider: str | LiteLlmProvider) -> str:
    """Extract string value from provider enum or string."""
    return provider.value if isinstance(provider, LiteLlmProvider) else str(provider)


def extract_media_bytes(input_value: Any) -> bytes | None:
    """
    Extract raw bytes from common input formats.

    Handles:
    - Raw bytes or bytearray
    - Dictionaries with 'bytes' or 'file_data' keys

    Returns:
        bytes or None if extraction fails
    """
    if isinstance(input_value, (bytes, bytearray)):
        return bytes(input_value)
    if isinstance(input_value, dict):
        # Check common keys used in the codebase
        for key in ["bytes", "file_data"]:
            if key in input_value and isinstance(input_value[key], (bytes, bytearray)):
                return bytes(input_value[key])
    return None


def normalize_to_bytes(input_value: Any) -> bytes | None:
    """
    Convert in-memory binary media inputs to raw bytes.

    Handles ONLY:
    - Raw bytes or bytearray
    - Dictionaries with 'bytes' or 'file_data' keys

    Local filesystem paths are NEVER opened (CWE-73 / CWE-22).

    Returns:
        bytes or None if extraction fails
    """
    return extract_media_bytes(input_value)


def standardize_to_data_uri(input_value: Any, default_mime: str) -> str:
    """
    Standardize in-memory media inputs into a data URI, leaving URLs and plain
    strings intact without ever touching the local filesystem.

    Handles:
    - Raw bytes/bytearrays → data URI
    - Dicts with bytes → data URI
    - Existing data URIs or URLs → returns as-is
    - Valid raw base64 strings → prefixed as data URI
    - Any local path or other string → returned unchanged (never opened)

    Args:
        input_value: The input to standardize
        default_mime: MIME type to use for data URIs

    Returns:
        A data URI, URL, or unchanged string
    """
    # 1. Direct in-memory bytes/dict extraction only (never reads local files)
    raw_bytes = normalize_to_bytes(input_value)
    if raw_bytes:
        b64 = base64.b64encode(raw_bytes).decode("utf-8")
        return f"data:{default_mime};base64,{b64}"

    if isinstance(input_value, str):
        s = input_value.strip()

        # 2. Return as-is if it's already a URL or encoded data
        s_lower = s.lower()
        if s_lower.startswith(("http://", "https://", "data:", "gs://", "s3://")):
            return s

        # 3. Never coerce filesystem paths into data URIs.
        if s.startswith(("/", "./", "../")) or s_lower.startswith("file:"):
            return s

        # 4. If it's a plain string that is valid base64, add the data URI prefix.
        if len(s) > 100 and "," not in s and not s_lower.startswith("http"):
            try:
                base64.b64decode(s, validate=True)
            except Exception:
                return s
            return f"data:{default_mime};base64,{s}"

        return s

    return str(input_value)


def build_text_content(text: Any) -> ContentBlock:
    return {"type": "text", "text": "" if text is None else str(text)}


def _coerce_image_url(image_input: str | bytes, *, media_type: str) -> str:
    """
    Returns a URL usable in an `image_url` content block.
    Accepts: http(s) URL, data URI, base64 string, or raw bytes.
    """
    if isinstance(image_input, bytes):
        return (
            f"data:{media_type};base64,{base64.b64encode(image_input).decode('utf-8')}"
        )

    s = str(image_input).strip()
    if s.startswith(("http://", "https://", "data:image/")):
        return s

    return f"data:{media_type};base64,{s}"


def build_image_content(
    *,
    provider: str | LiteLlmProvider,
    image_input: str | bytes | dict,
    media_type: str = "image/jpeg",
) -> ContentBlock:
    """
    Provider-aware image payload.
    LiteLLM expects `image_url` blocks and will transform them per-provider.
    """
    p = _provider_value(provider)
    standardized = standardize_to_data_uri(image_input, media_type)

    if p == LiteLlmProvider.AWS_BEDROCK_ANTHROPIC.value and isinstance(
        standardized, str
    ):
        if standardized.startswith(("http://", "https://")):
            img_bytes = download_image_from_url(standardized)
            mime = mimetypes.guess_type(standardized)[0] or media_type
            b64 = base64.b64encode(img_bytes).decode("utf-8")
            return {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
            }

    return {"type": "image_url", "image_url": {"url": standardized}}


def _coerce_audio_base64(audio_input: str | bytes) -> str:
    if isinstance(audio_input, bytes):
        return base64.b64encode(audio_input).decode("utf-8")

    s = str(audio_input).strip()
    if s.startswith("data:audio/") and ";base64," in s:
        return s.split(",", 1)[1]
    return s


def build_audio_content(
    *,
    provider: str | LiteLlmProvider,
    audio_input: str | bytes,
    audio_format: str = "mp3",
) -> ContentBlock:
    """
    Provider-aware audio payload.
    - OpenAI: `input_audio` block (base64 only).
    - Vertex: `image_url` block with a `data:audio/...;base64,...` URL (current repo convention).
    """
    p = _provider_value(provider)
    if p == LiteLlmProvider.OPENAI.value:
        return {
            "type": "input_audio",
            "input_audio": {
                "data": _coerce_audio_base64(audio_input),
                "format": audio_format,
            },
        }

    if p == LiteLlmProvider.VERTEX_AI.value:
        s = (
            audio_input.decode("utf-8")
            if isinstance(audio_input, bytes)
            else str(audio_input).strip()
        )
        if not s.startswith("data:audio/"):
            s = f"data:audio/{audio_format};base64,{_coerce_audio_base64(s)}"
        return {"type": "image_url", "image_url": {"url": s}}

    raise NotImplementedError(f"Audio payload not supported for provider={p}")


def _coerce_pdf_bytes(pdf_input: str | bytes | bytearray) -> bytes:
    """Coerce in-memory PDF bytes, a base64 data URI, or raw base64 to bytes.

    Local filesystem paths are strictly rejected (CWE-73 / CWE-22).
    """
    if isinstance(pdf_input, (bytes, bytearray)):
        return bytes(pdf_input)

    s = str(pdf_input).strip()
    s_lower = s.lower()
    if s_lower.startswith("data:") and ";base64," in s_lower:
        try:
            return base64.b64decode(s.split(",", 1)[1], validate=True)
        except Exception as exc:
            raise ValueError("Invalid base64 data URI for PDF input.") from exc
    if s.startswith(("/", "./", "../")) or s_lower.startswith("file:"):
        raise ValueError("Local file paths are not allowed for PDF input.")
    try:
        return base64.b64decode(s, validate=True)
    except Exception as exc:
        raise ValueError(
            "Invalid PDF input: expected raw bytes, a data URI, or valid base64 data."
        ) from exc


def build_pdf_content(
    *,
    provider: str | LiteLlmProvider,
    pdf_input: str | bytes | None = None,
    file_id: str | None = None,
    filename: str = "x.pdf",
    mime_type: str = "application/pdf",
) -> ContentBlock:
    """
    Provider-aware PDF payload.
    LiteLLM expects a `file` block and will transform it per-provider.

    - OpenAI: `file_data` (data URL) is required.
    - Vertex: `file_id` is required (must be a remotely accessible URL).
    - Bedrock Anthropic: prefer `file_data` (data URL). If only `file_id` is provided and it
      is a URL, we download and inline it as `file_data` to avoid Bedrock URL limitations.
    """
    p = _provider_value(provider)
    if p == LiteLlmProvider.OPENAI.value:
        if pdf_input is None:
            raise ValueError("pdf_input is required for OpenAI PDF payloads")
        pdf_bytes = _coerce_pdf_bytes(pdf_input)
        pdf_data_url = (
            f"data:{mime_type};base64,{base64.b64encode(pdf_bytes).decode('utf-8')}"
        )
        return {
            "type": "file",
            "file": {"filename": filename, "file_data": pdf_data_url},
        }

    if p == LiteLlmProvider.VERTEX_AI.value:
        if not file_id:
            raise ValueError("file_id is required for Vertex AI PDF payloads")
        return {"type": "file", "file": {"file_id": file_id, "format": mime_type}}

    if p == LiteLlmProvider.ANTHROPIC.value:
        # Hosted Anthropic supports `file` blocks; LiteLLM will transform this to a `document`.
        if pdf_input is not None:
            pdf_bytes = _coerce_pdf_bytes(pdf_input)
            pdf_data_url = (
                f"data:{mime_type};base64,{base64.b64encode(pdf_bytes).decode('utf-8')}"
            )
            return {
                "type": "file",
                "file": {
                    "filename": filename,
                    "file_data": pdf_data_url,
                    "format": mime_type,
                },
            }

        if not file_id:
            raise ValueError(
                "Either pdf_input or file_id is required for Anthropic PDF payloads"
            )

        # If it's a URL, omit `format` so LiteLLM can infer `document_url` and use `source: {type:url,...}`.
        if str(file_id).startswith(("http://", "https://")):
            return {"type": "file", "file": {"file_id": file_id}}
        return {"type": "file", "file": {"file_id": file_id, "format": mime_type}}

    if p == LiteLlmProvider.AWS_BEDROCK_ANTHROPIC.value:
        if pdf_input is not None:
            pdf_bytes = _coerce_pdf_bytes(pdf_input)
            pdf_data_url = (
                f"data:{mime_type};base64,{base64.b64encode(pdf_bytes).decode('utf-8')}"
            )
            return {
                "type": "file",
                "file": {
                    "filename": filename,
                    "file_data": pdf_data_url,
                    "format": mime_type,
                },
            }

        if file_id and str(file_id).startswith(("http://", "https://")):
            r = safe_fetch(
                str(file_id),
                method="GET",
                timeout=_MEDIA_FETCH_TIMEOUT_SECONDS,
                total_timeout=_MEDIA_FETCH_TIMEOUT_SECONDS,
                max_bytes=_MAX_PDF_DOWNLOAD_BYTES,
            )
            r.raise_for_status()
            pdf_data_url = (
                f"data:{mime_type};base64,{base64.b64encode(r.content).decode('utf-8')}"
            )
            return {
                "type": "file",
                "file": {
                    "filename": filename,
                    "file_data": pdf_data_url,
                    "format": mime_type,
                },
            }

        if file_id:
            # Last resort: let LiteLLM try to route `file_id` (may fail on Bedrock for some URLs).
            return {"type": "file", "file": {"file_id": file_id, "format": mime_type}}

        raise ValueError(
            "Either pdf_input or file_id is required for Bedrock Anthropic PDF payloads"
        )

    raise NotImplementedError(
        f"Direct PDF payload not supported for provider={p}; extract text/OCR and send as text instead."
    )


def build_file_reference_content(
    *,
    provider: str | LiteLlmProvider,
    file_id: str,
    mime_type: str,
) -> ContentBlock:
    """
    Generic reference to a remotely accessible file, for providers that support `file_id` references.
    """
    p = _provider_value(provider)
    if p == LiteLlmProvider.VERTEX_AI.value:
        return {"type": "file", "file": {"file_id": file_id, "format": mime_type}}
    if p == LiteLlmProvider.ANTHROPIC.value:
        # If it's a URL, omit `format` so LiteLLM can infer document_url.
        if str(file_id).startswith(("http://", "https://")):
            return {"type": "file", "file": {"file_id": file_id}}
        return {"type": "file", "file": {"file_id": file_id, "format": mime_type}}
    if p == LiteLlmProvider.AWS_BEDROCK_ANTHROPIC.value:
        # Prefer inlining for Bedrock Claude to avoid URL limitations.
        if str(file_id).startswith(("http://", "https://")):
            r = safe_fetch(
                str(file_id),
                method="GET",
                timeout=_MEDIA_FETCH_TIMEOUT_SECONDS,
                total_timeout=_MEDIA_FETCH_TIMEOUT_SECONDS,
                max_bytes=_MAX_PDF_DOWNLOAD_BYTES,
            )
            r.raise_for_status()
            data_url = (
                f"data:{mime_type};base64,{base64.b64encode(r.content).decode('utf-8')}"
            )
            return {
                "type": "file",
                "file": {"file_data": data_url, "format": mime_type},
            }
        return {"type": "file", "file": {"file_id": file_id, "format": mime_type}}
    raise NotImplementedError(f"File reference payload not supported for provider={p}")


def build_user_message(content: Sequence[ContentBlock]) -> Message:
    return {"role": "user", "content": list(content)}


# ---------------------------------------------------------------------------
# Shared multimodal detection + content block building
# ---------------------------------------------------------------------------

_SUPPORTED_MEDIA = {"image", "images", "audio", "pdf"}

_IMAGE_EXT_PAT = re.compile(
    r"^https?://[^\s?#]+\.(png|jpg|jpeg|gif|webp|svg|bmp|tiff)(\?\S*)?$",
    re.IGNORECASE,
)


def _audio_format_from_mime_or_url(content_type: str, url: str) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("audio/"):
        subtype = ct.split("/", 1)[1].replace("x-", "").replace("mpeg", "mp3").strip()
        if subtype:
            return subtype
    from agentic_eval.core.llm.audio_utils import _get_audio_format_from_url

    return _get_audio_format_from_url(url)


def is_url_like(value: Any) -> bool:
    """Check if value is a remote reference or data URI."""
    if not isinstance(value, str):
        return False
    text = value.strip().lower()
    return (
        text.startswith("http://")
        or text.startswith("https://")
        or text.startswith("s3://")
        or text.startswith("gs://")
        or text.startswith("data:")
    )


def build_media_content_block(
    value: Any,
    media_type: str,
    key: str,
    *,
    prefetched: dict[str, tuple[bytes, str]] | None = None,
) -> list[ContentBlock]:
    """
    Build content blocks for a single input of known modality.

    Wraps media in XML tags (<key>...</key>) for model context.
    Handles: image, images, audio, pdf.

    Args:
        value: The input value (URL, base64, data URI, JSON array, etc.)
        media_type: Detected modality ("image", "images", "audio", "pdf")
        key: Parameter name used for XML tagging
        prefetched: Optional mapping of ``url -> (bytes, content_type)`` already
            fetched during single-response SSRF-checked sniffing so no second
            HTTP request is issued.

    Returns:
        List of content blocks. Empty list if value is empty/None.
    """
    blocks: list[ContentBlock] = []
    prefetched = prefetched or {}

    if media_type in ("image", "images"):
        image_inputs: list[Any]
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                image_inputs = parsed if isinstance(parsed, list) else [value]
            except (json.JSONDecodeError, TypeError):
                image_inputs = [value]
        elif isinstance(value, list):
            image_inputs = value
        else:
            image_inputs = [value]

        for img_num, img in enumerate(image_inputs, start=1):
            img_str = str(img).strip() if img else ""
            img_lower = img_str.lower()
            if img_lower.startswith("data:"):
                url = img_str
            elif img_lower.startswith(("http://", "https://")):
                # Download and base64-encode — S3/private URLs aren't accessible from providers.
                # Uses prefetched single-response bytes when available, else download_image_from_url.
                try:
                    if img_str in prefetched:
                        img_bytes, content_type = prefetched[img_str]
                        with Image.open(io.BytesIO(img_bytes)) as parsed_img:
                            parsed_img.verify()
                        ct = (content_type or "").split(";")[0].strip().lower()
                        mime = (
                            ct
                            if ct.startswith("image/")
                            else (mimetypes.guess_type(img_str)[0] or "image/jpeg")
                        )
                    else:
                        img_bytes = download_image_from_url(img_str)
                        mime = mimetypes.guess_type(img_str)[0] or "image/jpeg"
                except Exception as e:
                    logger.warning(
                        "media_download_failed",
                        key=key,
                        url=img_str[:200],
                        media_type="image",
                        error=str(e),
                    )
                    raise MediaNotAccessibleError(key=key) from e
                url = (
                    f"data:{mime};base64,{base64.b64encode(img_bytes).decode('utf-8')}"
                )
            else:
                url = standardize_to_data_uri(img, "image/jpeg")
            tag = f"{key}_{img_num}" if len(image_inputs) > 1 else key
            blocks.extend(
                [
                    {"type": "text", "text": f"<{tag}>"},
                    {"type": "image_url", "image_url": {"url": url}},
                    {"type": "text", "text": f"</{tag}>"},
                ]
            )

    elif media_type == "audio":
        if not value or (isinstance(value, str) and not value.strip()):
            return blocks
        # Audio must be a data URI — providers reject raw audio URLs.
        # Download and base64-encode if it's a remote URL.
        val_str = str(value).strip()
        val_lower = val_str.lower()
        if val_lower.startswith("data:"):
            data_uri = val_str
        elif val_lower.startswith(("http://", "https://")):
            try:
                if val_str in prefetched:
                    audio_bytes, content_type = prefetched[val_str]
                    b64_data = base64.b64encode(audio_bytes).decode("utf-8")
                    audio_fmt = _audio_format_from_mime_or_url(content_type, val_str)
                else:
                    from agentic_eval.core.llm.audio_utils import (
                        download_audio_url_to_base64,
                    )

                    b64_data, audio_fmt = download_audio_url_to_base64(val_str)
            except Exception as e:
                logger.warning(
                    "media_download_failed",
                    key=key,
                    url=val_str[:200],
                    media_type="audio",
                    error=str(e),
                )
                raise MediaNotAccessibleError(key=key) from e
            data_uri = f"data:audio/{audio_fmt};base64,{b64_data}"
        else:
            data_uri = standardize_to_data_uri(value, "audio/mp3")
        blocks.extend(
            [
                {"type": "text", "text": f"<{key}>"},
                {"type": "image_url", "image_url": {"url": data_uri}},
                {"type": "text", "text": f"</{key}>"},
            ]
        )

    elif media_type == "pdf":
        if not value or (isinstance(value, str) and not value.strip()):
            return blocks
        val_str = str(value).strip() if isinstance(value, str) else ""
        if val_str.lower().startswith(("http://", "https://")):
            try:
                if val_str in prefetched:
                    pdf_bytes, _ = prefetched[val_str]
                else:
                    resp = safe_fetch(
                        val_str,
                        method="GET",
                        timeout=_MEDIA_FETCH_TIMEOUT_SECONDS,
                        total_timeout=_MEDIA_FETCH_TIMEOUT_SECONDS,
                        max_bytes=_MAX_PDF_DOWNLOAD_BYTES,
                    )
                    if not (200 <= resp.status_code < 300):
                        raise ValueError(f"HTTP {resp.status_code}")
                    pdf_bytes = resp.content
            except Exception as e:
                logger.warning(
                    "media_download_failed",
                    key=key,
                    url=val_str[:200],
                    media_type="pdf",
                    error=str(e),
                )
                raise MediaNotAccessibleError(key=key) from e
            data_uri = (
                f"data:application/pdf;base64,{base64.b64encode(pdf_bytes).decode('utf-8')}"
            )
            pdf_block: ContentBlock = {
                "type": "file",
                "file": {"file_data": data_uri, "format": "application/pdf"},
            }
        elif is_url_like(value) and not val_str.startswith("data:"):
            pdf_block = {
                "type": "file",
                "file": {"file_id": value, "format": "application/pdf"},
            }
        else:
            data_uri = standardize_to_data_uri(value, "application/pdf")
            pdf_block = {
                "type": "file",
                "file": {"file_data": data_uri, "format": "application/pdf"},
            }
        blocks.extend(
            [
                {"type": "text", "text": f"<{key}>"},
                pdf_block,
                {"type": "text", "text": f"</{key}>"},
            ]
        )

    return blocks


# Said in an evaluation's result for each input that was a video link: video is
# not an eval modality, so the judge was given the link as text.
VIDEO_LINK_NOT_VIEWED = "the video was passed as a link and not viewed"


def note_video_links(reason: Any, video_links: Sequence[str]) -> Any:
    """Add one line per video-link input to an evaluation's reason."""
    if not video_links:
        return reason
    notes = "\n".join(f"Note ({key}): {VIDEO_LINK_NOT_VIEWED}." for key in video_links)
    return f"{reason}\n\n{notes}" if reason else notes


def detect_and_build_media_blocks(
    inputs: dict[str, Any],
    required_keys: list[str],
    input_data_types: dict[str, str] | None = None,
    image_urls: list[str] | None = None,
    video_links: list[str] | None = None,
) -> tuple:
    """
    Two-stage modality detection + content block building.

    Stage 1: Fast regex for extensioned image URLs (no network call).
    Stage 2: Single-response SSRF-checked fetch+sniff for HTTP(S) URLs (no
             TOCTOU double-fetch), plus batch ``detect_input_type()`` for
             non-URL values.

    Args:
        inputs: Dict of input values keyed by parameter name.
        required_keys: Keys to process from inputs.
        input_data_types: Explicit modality overrides per key (from eval config).
        image_urls: Additional explicit image URLs to include.
        video_links: When given, each key whose value is a video link is
            appended to it. A video link stays text: no block, not in the map.

    Returns:
        (media_blocks, key_to_modality_map)
        - media_blocks: content blocks for all detected media
        - key_to_modality_map: {key: detected_modality} for keys with media
    """
    input_data_types = input_data_types or {}
    key_media_types: dict[str, str] = {}
    remaining_non_urls: dict[str, Any] = {}
    remaining_urls: dict[str, Any] = {}
    prefetched: dict[str, tuple[bytes, str]] = {}

    # Stage 1: fast regex + explicit types
    for key in required_keys:
        val = inputs.get(key, "")
        if not val:
            continue

        # Normalize JSON array strings
        if isinstance(val, str) and val.strip().startswith("["):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, list):
                    val = parsed
            except (json.JSONDecodeError, ValueError):
                pass

        # Check explicit type first
        explicit_type = input_data_types.get(key, "")
        if explicit_type and explicit_type.lower() in _SUPPORTED_MEDIA:
            key_media_types[key] = explicit_type.lower()
            continue

        # Lists go to Stage 2
        if isinstance(val, list):
            if val and all(
                isinstance(item, str)
                and item.strip().lower().startswith(("http://", "https://"))
                for item in val
            ):
                remaining_urls[key] = [item.strip() for item in val]
            else:
                remaining_non_urls[key] = val
            continue

        if not isinstance(val, str) or not val.strip():
            continue

        stripped = val.strip()
        # Fast regex for image URLs
        if _IMAGE_EXT_PAT.match(stripped):
            key_media_types[key] = "image"
            continue

        if stripped.lower().startswith(("http://", "https://")):
            remaining_urls[key] = stripped
        else:
            remaining_non_urls[key] = val

    # Stage 2a: single-response SSRF-guarded fetch+sniff for HTTP(S) URLs
    if remaining_urls:
        from agentic_eval.core.utils.functions import fetch_and_classify_media_url

        for key, val in remaining_urls.items():
            if isinstance(val, list):
                detected_types: list[str | None] = []
                for url in val:
                    try:
                        modality, raw_bytes, content_type = fetch_and_classify_media_url(
                            url, video_type="video"
                        )
                    except (SsrfBlocked, ValueError, TimeoutError) as exc:
                        logger.warning(
                            "media_unreachable_stage2",
                            key=key,
                            url=url[:200],
                            error=str(exc),
                        )
                        raise MediaNotAccessibleError(key=key) from exc
                    detected_types.append(modality)
                    if raw_bytes is not None and modality in _SUPPORTED_MEDIA:
                        prefetched[url] = (raw_bytes, content_type)
                if detected_types and all(t == "image" for t in detected_types):
                    key_media_types[key] = "images"
                elif detected_types and all(t == "video" for t in detected_types):
                    if video_links is not None:
                        video_links.append(key)
                elif any(str(t or "").lower() == "file" for t in detected_types):
                    raise MediaNotAccessibleError(key=key)
                elif len(set(detected_types)) == 1 and detected_types[0] in _SUPPORTED_MEDIA:
                    key_media_types[key] = detected_types[0]
            else:
                try:
                    modality, raw_bytes, content_type = fetch_and_classify_media_url(
                        val, video_type="video"
                    )
                except (SsrfBlocked, ValueError, TimeoutError) as exc:
                    logger.warning(
                        "media_unreachable_stage2",
                        key=key,
                        url=val[:200],
                        error=str(exc),
                    )
                    raise MediaNotAccessibleError(key=key) from exc
                if isinstance(modality, str) and modality in _SUPPORTED_MEDIA:
                    key_media_types[key] = modality
                    if raw_bytes is not None:
                        prefetched[val] = (raw_bytes, content_type)
                elif modality == "video":
                    if video_links is not None:
                        video_links.append(key)
                elif str(modality or "").lower() == "file":
                    logger.warning(
                        "media_unreachable_stage2",
                        key=key,
                        url=val[:200],
                    )
                    raise MediaNotAccessibleError(key=key)

    # Stage 2b: batch detect_input_type for non-URL values
    if remaining_non_urls:
        from agentic_eval.core.utils.functions import detect_input_type

        try:
            detected = detect_input_type(remaining_non_urls, video_type="video") or {}
        except Exception:
            detected = {}

        for key, media_type in detected.items():
            if isinstance(media_type, str) and media_type in _SUPPORTED_MEDIA:
                key_media_types[key] = media_type
            elif media_type == "video":
                # Kept as text in the payload; the caller may say it was not viewed.
                if video_links is not None:
                    video_links.append(key)

    # Build content blocks from detected types
    media_blocks: list[ContentBlock] = []
    for key in required_keys:
        media_type = key_media_types.get(key)
        if not media_type:
            continue
        val = inputs.get(key, "")
        blocks = build_media_content_block(val, media_type, key, prefetched=prefetched)
        media_blocks.extend(blocks)

    # Add explicit image_urls not already covered (pre-download HTTP(S) via SSRF guard)
    if image_urls:
        for url in image_urls:
            if not isinstance(url, str) or not url.strip():
                continue
            stripped = url.strip()
            if stripped.lower().startswith(("http://", "https://")):
                try:
                    img_bytes = download_image_from_url(stripped)
                except Exception as e:
                    logger.warning(
                        "media_download_failed",
                        key="image_urls",
                        url=stripped[:200],
                        media_type="image",
                        error=str(e),
                    )
                    raise MediaNotAccessibleError() from e
                mime = mimetypes.guess_type(stripped)[0] or "image/jpeg"
                stripped = (
                    f"data:{mime};base64,{base64.b64encode(img_bytes).decode('utf-8')}"
                )
            media_blocks.append({"type": "image_url", "image_url": {"url": stripped}})

    return media_blocks, key_media_types


def response_format_schema(
    output_type: str,
    choices: list[str] | None = None,
    multi_choice: bool = False,
) -> dict:
    """Build the json_schema response_format dict for the eval LLM judge."""
    if output_type in ("score", "numeric"):
        result_schema: dict = {"type": "number"}
    elif output_type == "Pass/Fail":
        result_schema = {"type": "string", "enum": ["Pass", "Fail"]}
    elif output_type == "choices" and choices:
        if multi_choice:
            # NOTE: minItems / uniqueItems are NOT supported by OpenAI's
            # structured-outputs strict mode (returns 400). Keep the
            # array shape with an enum-constrained item type only;
            # "at least one, no duplicates" is enforced downstream.
            result_schema = {
                "type": "array",
                "items": {"type": "string", "enum": list(choices)},
            }
        else:
            result_schema = {"type": "string", "enum": list(choices)}
    else:
        result_schema = {"type": "string"}

    return {
        "type": "json_schema",
        "json_schema": {
            "name": "eval_result",
            "schema": {
                "type": "object",
                "properties": {
                    "result": result_schema,
                    "explanation": {"type": "string"},
                },
                "required": ["result", "explanation"],
            },
        },
    }


def choices_judge_instructions(
    choices: list[str],
    multi_choice: bool = False,
    score_hint: str = "",
) -> str:
    """Choices-typed judge instructions shared across evaluators.

    Returns the system-prompt block describing the choices contract:
    selection wording, JSON object structure, and an optional score hint.
    Identical across AgentEvaluator and CustomPromptEvaluator so both speak
    the same language to the model.
    """
    choices_str = ", ".join(f"'{c}'" for c in choices)
    if multi_choice:
        return (
            f"You MUST select ONE OR MORE of these choices: {choices_str}\n"
            "Do NOT make up new choices. Do NOT return a number. "
            "Return ONLY values from the listed choices.\n"
            "Select every choice that applies — multiple choices are "
            "allowed when more than one is supported by the input.\n"
            f"{score_hint}"
            "You MUST return a JSON object with the following fields:\n"
            f"- result: An ARRAY of strings. Each element MUST be one of: "
            f"{choices_str}. No other values allowed. Do not repeat the same choice.\n"
            "- explanation: An explanation of why you selected those choices.\n"
        )
    return (
        f"You MUST select EXACTLY ONE of these choices: {choices_str}\n"
        "Do NOT make up new choices. Do NOT return a number. "
        "Return ONLY one of the listed choices.\n"
        f"{score_hint}"
        "You MUST return a JSON object with the following fields:\n"
        f"- result: MUST be exactly one of: {choices_str}. No other value is allowed.\n"
        "- explanation: An explanation of why you selected this choice.\n"
    )


def is_valid_choices_result(
    result_value,
    choices: list[str],
    multi_choice: bool = False,
) -> bool:
    """True if ``result_value`` is a recognised verdict for the eval's choices."""
    valid = {str(c).strip().lower() for c in (choices or [])}
    if multi_choice and isinstance(result_value, list):
        actual_list = [str(c).strip().lower() for c in result_value]
        return bool(actual_list) and all(a in valid for a in actual_list)
    return str(result_value).strip().lower() in valid


def compute_choices_failure(
    result_value,
    choices: list[str],
    choice_scores: dict | None,
    pass_threshold: float,
    multi_choice: bool = False,
) -> bool:
    """Pass/fail decision for a ``choices``-typed eval verdict.

    With ``choice_scores``: looks up each picked label and compares against
    ``pass_threshold`` (mean over picks for multi_choice). Without: ordinal
    convention — the first declared choice is the pass label.
    """

    def _norm(s) -> str:
        return str(s).strip().lower()

    if multi_choice and isinstance(result_value, list):
        actual_list = [_norm(c) for c in result_value]
        if choice_scores:
            scores_lower = {_norm(k): v for k, v in choice_scores.items()}
            picked: list[float] = []
            for a in actual_list:
                v = scores_lower.get(a)
                if v is not None:
                    try:
                        picked.append(float(v))
                    except (ValueError, TypeError):
                        pass
            if not picked:
                return True
            return (sum(picked) / len(picked)) < pass_threshold
        return any(a != _norm(choices[0]) for a in actual_list)

    actual = _norm(result_value)
    if choice_scores:
        for key, val in choice_scores.items():
            if _norm(key) == actual:
                try:
                    return float(val) < pass_threshold
                except (ValueError, TypeError):
                    return True
        return True
    return actual != _norm(choices[0])
