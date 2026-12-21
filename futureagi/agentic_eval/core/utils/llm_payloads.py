"""
Utilities for building provider-aware LLM message content blocks.

This module provides helper functions to standardize various input types
(images, audio, PDFs, etc.) into the appropriate content block format for
different LLM providers (OpenAI, Vertex AI, Bedrock, etc.).
"""

import base64
import copy
import json
import mimetypes
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Union

import structlog

from agentic_eval.core.utils.model_config import LiteLlmProvider
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from tfc.utils.media_url_redaction import redact_media_error, redact_media_url
from tfc.utils.ssrf_guard import SsrfBlocked, safe_fetch
from tfc.utils.storage import download_image_from_url

logger = structlog.get_logger(__name__)

ContentBlock = Dict[str, Any]
Message = Dict[str, Any]


def _provider_value(provider: Union[str, LiteLlmProvider]) -> str:
    """Extract string value from provider enum or string."""
    return provider.value if isinstance(provider, LiteLlmProvider) else str(provider)


def extract_media_bytes(input_value: Any) -> Optional[bytes]:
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


def _is_local_filesystem_path(value: str) -> bool:
    """Return True if value looks like a local filesystem path or file:// URI."""
    s = value.strip()
    if not s:
        return False
    lower = s.lower()
    if lower.startswith("file://"):
        return True
    if any(s.startswith(prefix) for prefix in ("/", "./", "../", "~/", "\\")):
        return True
    if len(s) >= 3 and s[0].isalpha() and s[1] == ":" and s[2] in ("\\", "/"):
        return True
    return os.path.isabs(s)


def _safe_download_remote_bytes(url: str, *, key: str = "file_id") -> bytes:
    """Download remote media bytes via SSRF-safe safe_fetch (validates redirects)."""
    try:
        resp = safe_fetch(url, method="GET", timeout=60)
    except SsrfBlocked as exc:
        logger.warning(
            "llm_payload_ssrf_blocked",
            key=key,
            url=url[:200],
            error=str(exc),
        )
        raise MediaNotAccessibleError(key=key) from exc
    except Exception as exc:
        logger.warning(
            "llm_payload_fetch_failed",
            key=key,
            url=url[:200],
            error=str(exc),
        )
        raise MediaNotAccessibleError(key=key) from exc
    if resp.status_code < 200 or resp.status_code >= 300:
        logger.warning(
            "llm_payload_fetch_status_error",
            key=key,
            url=url[:200],
            status_code=resp.status_code,
        )
        raise MediaNotAccessibleError(key=key)
    return bytes(resp.content)


def normalize_to_bytes(input_value: Any) -> bytes | None:
    """
    Convert raw bytes/dict inputs to raw bytes.

    Local filesystem paths are intentionally NOT read from disk (C1202).

    Returns:
        bytes or None if extraction fails
    """
    return extract_media_bytes(input_value)


def standardize_to_data_uri(input_value: Any, default_mime: str) -> str:
    """
    Standardize various inputs into a data URI or URL string.

    Handles:
    - Raw bytes/bytearrays → data URI
    - Dicts with bytes → data URI
    - Existing data URIs or remote URLs → returns as-is
    - Rejects local filesystem paths and file:// URIs (C1202)

    Args:
        input_value: The input to standardize
        default_mime: MIME type to use for data URIs

    Returns:
        A data URI or URL string
    """
    # 1. Attempt to get raw bytes from input (bytes/bytearray/dict only — never local files)
    raw_bytes = normalize_to_bytes(input_value)
    if raw_bytes:
        b64 = base64.b64encode(raw_bytes).decode("utf-8")
        return f"data:{default_mime};base64,{b64}"

    if isinstance(input_value, str):
        s = input_value.strip()

        # 2. Explicitly reject cloud-storage bucket URIs (gs://, s3://) and local paths
        lower_s = s.lower()
        if lower_s.startswith(("gs://", "s3://")):
            raise MediaNotAccessibleError(key="disallowed_uri_scheme")

        # 3. Return as-is if it's already an HTTP(S) URL or encoded data URI
        if lower_s.startswith(("http://", "https://", "data:")):
            return s

        # 4. Explicitly reject local filesystem paths and file:// URIs
        if _is_local_filesystem_path(s):
            raise MediaNotAccessibleError(key="local_file_path")

        # 4. If it's a plain string that looks like base64, assume it needs a prefix
        if len(s) > 100 and "," not in s and not s.startswith("http"):
            return f"data:{default_mime};base64,{s}"

        return s

    return str(input_value)


def build_text_content(text: Any) -> ContentBlock:
    return {"type": "text", "text": "" if text is None else str(text)}


def _coerce_image_url(image_input: Union[str, bytes], *, media_type: str) -> str:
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
    provider: Union[str, LiteLlmProvider],
    image_input: Union[str, bytes, dict],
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


def _coerce_audio_base64(audio_input: Union[str, bytes]) -> str:
    if isinstance(audio_input, bytes):
        return base64.b64encode(audio_input).decode("utf-8")

    s = str(audio_input).strip()
    if s.startswith("data:audio/") and ";base64," in s:
        return s.split(",", 1)[1]
    return s


def build_audio_content(
    *,
    provider: Union[str, LiteLlmProvider],
    audio_input: Union[str, bytes],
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


def _coerce_pdf_bytes(pdf_input: str | bytes) -> bytes:
    if isinstance(pdf_input, bytes):
        return pdf_input

    s = str(pdf_input).strip()
    if s.startswith("data:") and ";base64," in s:
        return base64.b64decode(s.split(",", 1)[1])
    if _is_local_filesystem_path(s):
        raise MediaNotAccessibleError(key="pdf_input")
    try:
        return base64.b64decode(s, validate=True)
    except Exception as exc:
        raise ValueError(
            "Invalid PDF input: expected raw bytes, data URI, or base64 string; "
            "local filesystem paths are not allowed."
        ) from exc


def build_pdf_content(
    *,
    provider: Union[str, LiteLlmProvider],
    pdf_input: Optional[Union[str, bytes]] = None,
    file_id: Optional[str] = None,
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
            pdf_bytes = _safe_download_remote_bytes(str(file_id), key="file_id")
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
    provider: Union[str, LiteLlmProvider],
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
            raw_bytes = _safe_download_remote_bytes(str(file_id), key="file_id")
            data_url = (
                f"data:{mime_type};base64,{base64.b64encode(raw_bytes).decode('utf-8')}"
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
    r"https?://\S+\.(png|jpg|jpeg|gif|webp|svg|bmp|tiff)(\?|$)",
    re.IGNORECASE,
)


def is_url_like(value: Any) -> bool:
    """Check if value is a remote HTTP(S) URL or data URI (never gs:// or s3://)."""
    if not isinstance(value, str):
        return False
    text = value.strip().lower()
    return (
        text.startswith("http://")
        or text.startswith("https://")
        or text.startswith("data:")
    )


def build_media_content_block(
    value: Any,
    media_type: str,
    key: str,
) -> List[ContentBlock]:
    """
    Build content blocks for a single input of known modality.

    Wraps media in XML tags (<key>...</key>) for model context.
    Handles: image, images, audio, pdf.

    Args:
        value: The input value (URL, base64, data URI, JSON array, etc.)
        media_type: Detected modality ("image", "images", "audio", "pdf")
        key: Parameter name used for XML tagging

    Returns:
        List of content blocks. Empty list if value is empty/None.
    """
    blocks: List[ContentBlock] = []

    if media_type in ("image", "images"):
        image_inputs: List[Any]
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
            if img_str.startswith("data:"):
                url = img_str
            elif img_str.startswith(("http://", "https://")):
                # Download and base64-encode — S3/private URLs aren't accessible from providers.
                # Uses download_image_from_url which validates with Pillow.
                try:
                    img_bytes = download_image_from_url(img_str)
                except Exception as e:
                    logger.warning(
                        "media_download_failed",
                        key=key,
                        url=redact_media_url(img_str),
                        media_type="image",
                        error=redact_media_error(e, raw_url=img_str),
                    )
                    raise MediaNotAccessibleError(key=key) from e
                mime = mimetypes.guess_type(img_str)[0] or "image/jpeg"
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
        if val_str.startswith("data:"):
            data_uri = val_str
        elif val_str.startswith(("http://", "https://")):
            from agentic_eval.core.llm.audio_utils import download_audio_url_to_base64

            try:
                b64_data, audio_fmt = download_audio_url_to_base64(val_str)
            except Exception as e:
                logger.warning(
                    "media_download_failed",
                    key=key,
                    url=redact_media_url(val_str),
                    media_type="audio",
                    error=redact_media_error(e, raw_url=val_str),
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
        if is_url_like(value) and not str(value).startswith("data:"):
            pdf_block: ContentBlock = {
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


def detect_and_build_media_blocks(
    inputs: Dict[str, Any],
    required_keys: List[str],
    input_data_types: Optional[Dict[str, str]] = None,
    image_urls: Optional[List[str]] = None,
) -> tuple:
    """
    Two-stage modality detection + content block building.

    Stage 1: Fast regex for extensioned image URLs (no network call).
    Stage 2: Batch detect_input_type() for remaining values (content sniffing).

    Args:
        inputs: Dict of input values keyed by parameter name.
        required_keys: Keys to process from inputs.
        input_data_types: Explicit modality overrides per key (from eval config).
        image_urls: Additional explicit image URLs to include.

    Returns:
        (media_blocks, key_to_modality_map)
        - media_blocks: content blocks for all detected media
        - key_to_modality_map: {key: detected_modality} for keys with media
    """
    input_data_types = input_data_types or {}
    key_media_types: Dict[str, str] = {}
    remaining: Dict[str, Any] = {}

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
            remaining[key] = val
            continue

        if not isinstance(val, str) or not val.strip():
            continue

        # Fast regex for image URLs
        if _IMAGE_EXT_PAT.search(val):
            key_media_types[key] = "image"
            continue

        remaining[key] = val

    # Stage 2: batch detect_input_type for remaining values
    if remaining:
        from agentic_eval.core.utils.functions import detect_input_type

        try:
            detected = detect_input_type(remaining) or {}
        except MediaNotAccessibleError:
            raise
        except Exception:
            detected = {}

        for key, media_type in detected.items():
            if isinstance(media_type, str) and media_type in _SUPPORTED_MEDIA:
                key_media_types[key] = media_type
            elif str(media_type).lower() == "file":
                val = remaining.get(key, "") if isinstance(remaining, dict) else ""
                if isinstance(val, str) and val.startswith(("http://", "https://")):
                    logger.warning(
                        "media_unreachable_stage2",
                        key=key,
                        url=redact_media_url(val),
                    )
                    raise MediaNotAccessibleError(key=key)

    # Build content blocks from detected types
    media_blocks: List[ContentBlock] = []
    for key in required_keys:
        media_type = key_media_types.get(key)
        if not media_type:
            continue
        val = inputs.get(key, "")
        blocks = build_media_content_block(val, media_type, key)
        media_blocks.extend(blocks)

    # Add explicit image_urls not already covered
    if image_urls:
        for url in image_urls:
            if isinstance(url, str) and url.strip():
                media_blocks.append(
                    {"type": "image_url", "image_url": {"url": url.strip()}}
                )

    return media_blocks, key_media_types


def _enforce_strict_json_schema(node):
    """Recursively enforce strict OpenAI json_schema rules on schema objects.

    Strict structured-output endpoints require ``additionalProperties: False``
    on every ``object`` schema and require ``required`` to name every property key.
    """
    if isinstance(node, list):
        for item in node:
            _enforce_strict_json_schema(item)
        return node
    if not isinstance(node, dict):
        return node

    properties = node.get("properties")
    if node.get("type") == "object" or isinstance(properties, dict):
        node["additionalProperties"] = False
        if isinstance(properties, dict):
            required = list(node.get("required") or [])
            for key in properties:
                if key not in required:
                    required.append(key)
            node["required"] = required
            for prop_schema in properties.values():
                _enforce_strict_json_schema(prop_schema)

    for key in ("items", "additionalProperties"):
        child = node.get(key)
        if isinstance(child, (dict, list)):
            _enforce_strict_json_schema(child)

    for branch_key in ("anyOf", "oneOf", "allOf"):
        branches = node.get(branch_key)
        if isinstance(branches, list):
            _enforce_strict_json_schema(branches)

    for defs_key in ("$defs", "definitions"):
        defs = node.get(defs_key)
        if isinstance(defs, dict):
            for def_schema in defs.values():
                _enforce_strict_json_schema(def_schema)

    return node


def strict_json_schema_response_format(
    name: str, schema: dict[str, Any]
) -> dict[str, Any]:
    """Build a strict OpenAI-compatible ``json_schema`` response_format dict."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": name,
            "schema": _enforce_strict_json_schema(copy.deepcopy(schema)),
        },
    }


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

    return strict_json_schema_response_format(
        "eval_result",
        {
            "type": "object",
            "properties": {
                "result": result_schema,
                "explanation": {"type": "string"},
            },
            "required": ["result", "explanation"],
        },
    )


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
        seen: set[str] = set()
        actual_list: list[str] = []
        for c in result_value:
            norm = _norm(c)
            if norm in seen:
                continue
            seen.add(norm)
            actual_list.append(norm)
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
