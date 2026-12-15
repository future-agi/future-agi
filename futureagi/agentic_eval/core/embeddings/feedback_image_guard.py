"""Ownership and content verification for feedback example images on own storage."""

from __future__ import annotations

import io
import os
import uuid
from collections.abc import Sequence
from typing import Any
from urllib.parse import unquote, urlparse

import structlog
from PIL import Image, UnidentifiedImageError

logger = structlog.get_logger(__name__)

WITHHELD_REFERENCE_PLACEHOLDER = "[withheld-reference]"
MAX_FEEDBACK_IMAGE_BYTES = 25 * 1024 * 1024

_ALLOWED_IMAGE_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".tif",
        ".tiff",
        ".avif",
        ".heic",
        ".heif",
    }
)

_MIME_TO_FAMILY: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/jpg": "jpeg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "image/x-ms-bmp": "bmp",
    "image/tiff": "tiff",
    "image/avif": "avif",
    "image/heic": "heif",
    "image/heif": "heif",
}

_PILLOW_VERIFIABLE_FAMILIES = frozenset({"png", "jpeg", "gif", "webp", "bmp", "tiff"})
_KNOWN_STORAGE_KEY_PREFIXES = (
    "images/",
    "tempcust/",
    "tempaudio/",
    "call-recordings/",
    "recordings/",
    "audio/",
    "uploads/",
)
_AUDIO_FTYP_BRANDS = frozenset({b"M4A ", b"M4B ", b"M4P ", b"mp42", b"isom", b"qt  "})
_IMAGE_FTYP_BRANDS = frozenset(
    {b"avif", b"avis", b"mif1", b"msf1", b"heic", b"heix", b"hevc", b"hevx"}
)


def _configured_buckets(bucket_names: Sequence[str] | None = None) -> tuple[str, ...]:
    if bucket_names is not None:
        return tuple(dict.fromkeys(b.strip() for b in bucket_names if b and b.strip()))
    candidates = [
        os.getenv("MINIO_BUCKET_NAME", ""),
        os.getenv("S3_CUSTOMER_DATA_BUCKET", ""),
        os.getenv("S3_BUCKET_NAME", ""),
        "fi-customer-data-dev",
    ]
    try:
        from tfc.utils.storage import UPLOAD_BUCKET_NAME

        if UPLOAD_BUCKET_NAME:
            candidates.insert(0, UPLOAD_BUCKET_NAME)
    except ImportError:
        pass
    return tuple(dict.fromkeys(b.strip() for b in candidates if b and b.strip()))


def extract_own_storage_key(
    value: object,
    bucket_names: Sequence[str] | None = None,
) -> tuple[str, str] | None:
    """Return ``(bucket, object_key)`` if *value* refers to own storage, else ``None``."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower.startswith("data:"):
        return None

    parsed = urlparse(cleaned)
    if parsed.scheme in ("s3", "gs"):
        bucket = (parsed.netloc or "").strip()
        key = unquote(parsed.path or "").lstrip("/")
        return (bucket, key)

    if parsed.scheme in ("http", "https"):
        from tfc.utils.storage import is_own_storage_url

        for bucket in _configured_buckets(bucket_names):
            if is_own_storage_url(cleaned, bucket):
                raw_path = unquote(parsed.path or "")
                bucket_prefix = f"/{bucket}/"
                if raw_path.lower().startswith(bucket_prefix.lower()):
                    key = raw_path[len(bucket_prefix) :]
                else:
                    key = raw_path.lstrip("/")
                return (bucket, key)
        return None

    if any(lower.startswith(prefix) for prefix in _KNOWN_STORAGE_KEY_PREFIXES):
        buckets = _configured_buckets(bucket_names)
        default_bucket = buckets[0] if buckets else "fi-customer-data-dev"
        return (default_bucket, unquote(cleaned).lstrip("/"))

    return None


def is_valid_feedback_dataset_image_key(
    object_key: object, *, dataset_id: object
) -> bool:
    """Return True iff *object_key* matches ``images/<dataset_id>/<uuid>`` exactly."""
    if not isinstance(object_key, str) or not object_key:
        return False
    if dataset_id is None:
        return False
    expected_dataset = str(dataset_id).strip()
    if not expected_dataset or expected_dataset.lower() == "unknown":
        return False

    if (
        "\\" in object_key
        or "\x00" in object_key
        or "?" in object_key
        or "#" in object_key
    ):
        return False

    decoded = unquote(object_key)
    if "\\" in decoded or "\x00" in decoded:
        return False

    parts = decoded.lstrip("/").split("/")
    if len(parts) != 3:
        return False
    if any(part in ("", ".", "..") for part in parts):
        return False
    if parts[0] != "images":
        return False
    if parts[1] != expected_dataset:
        return False

    leaf = parts[2]
    stem = leaf
    dot_idx = leaf.rfind(".")
    if dot_idx != -1:
        ext = leaf[dot_idx:].lower()
        if ext not in _ALLOWED_IMAGE_EXTENSIONS:
            return False
        stem = leaf[:dot_idx]

    try:
        uuid.UUID(stem)
    except (ValueError, TypeError, AttributeError):
        return False
    return True


def _detect_magic_family(raw_bytes: bytes) -> str | None:
    """Detect raster image family from magic bytes; explicitly reject audio signatures."""
    if len(raw_bytes) < 4:
        return None

    if raw_bytes.startswith((b"ID3", b"OggS", b"fLaC")):
        return None
    if (
        len(raw_bytes) >= 2
        and raw_bytes[0] == 0xFF
        and raw_bytes[1] in (0xFB, 0xF3, 0xF2, 0xE3)
    ):
        return None
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        return None
    if len(raw_bytes) >= 12 and raw_bytes[4:8] == b"ftyp":
        brand = raw_bytes[8:12]
        if brand in _AUDIO_FTYP_BRANDS:
            return None
        if brand in _IMAGE_FTYP_BRANDS:
            return "avif" if brand in (b"avif", b"avis") else "heif"
        return None

    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "webp"
    if raw_bytes.startswith(b"BM"):
        return "bmp"
    if raw_bytes.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    return None


def is_verified_raster_image(raw_bytes: bytes, content_type: str | None) -> bool:
    """Verify both Content-Type and magic bytes represent a real raster image (never audio)."""
    if not raw_bytes or len(raw_bytes) > MAX_FEEDBACK_IMAGE_BYTES:
        return False
    base_mime = (content_type or "").split(";", 1)[0].strip().lower()
    if not base_mime or base_mime.startswith(("audio/", "video/")):
        return False
    declared_family = _MIME_TO_FAMILY.get(base_mime)
    if declared_family is None:
        return False

    detected_family = _detect_magic_family(raw_bytes)
    if detected_family is None or detected_family != declared_family:
        return False

    if detected_family in _PILLOW_VERIFIABLE_FAMILIES:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                img.verify()
        except (UnidentifiedImageError, OSError, ValueError):
            return False

    return True


def _dataset_belongs_to_org(dataset_id: str, organization_id: str) -> bool:
    from model_hub.models.develop_dataset import Dataset

    try:
        return bool(
            Dataset.no_workspace_objects.filter(
                id=dataset_id,
                organization_id=organization_id,
            ).exists()
        )
    except (ValueError, TypeError):
        return False


def _read_own_storage_object_with_content_type(
    bucket_name: str,
    object_key: str,
) -> tuple[str | None, bytes]:
    from tfc.utils.storage import get_storage_client

    response = get_storage_client().get_object(bucket_name, object_key)
    try:
        content_type: str | None = None
        headers = getattr(response, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            raw_ct = headers.get("Content-Type") or headers.get("content-type")
            content_type = str(raw_ct) if raw_ct else None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = response.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FEEDBACK_IMAGE_BYTES:
                raise ValueError("Object exceeds maximum allowed image size")
            chunks.append(chunk)
        return content_type, b"".join(chunks)
    finally:
        response.close()
        release_conn = getattr(response, "release_conn", None)
        if callable(release_conn):
            release_conn()


def verify_own_storage_feedback_image(
    value: str,
    *,
    dataset_id: object,
    organization_id: object,
) -> bool:
    """Return True iff *value* on own storage belongs to the run org+dataset and is a real image."""
    extracted = extract_own_storage_key(value)
    if extracted is None:
        return False
    bucket_name, object_key = extracted
    if not bucket_name or organization_id is None:
        return False
    org_str = str(organization_id).strip()
    if not org_str or org_str.lower() == "unknown":
        return False

    if not is_valid_feedback_dataset_image_key(object_key, dataset_id=dataset_id):
        return False

    dataset_str = str(dataset_id).strip()
    if not _dataset_belongs_to_org(dataset_str, org_str):
        return False

    try:
        content_type, raw_bytes = _read_own_storage_object_with_content_type(
            bucket_name, object_key
        )
    except (OSError, ValueError, RuntimeError):
        logger.warning(
            "feedback_example_image_read_failed",
            dataset_id=dataset_str,
            organization_id=org_str,
        )
        return False

    return is_verified_raster_image(raw_bytes, content_type)


def process_feedback_examples_safely(
    embedding_manager: Any,
    dpp_examples: list,
    inputs: list[str],
    feedback_col_name: str,
    corrected_label_col_name: str,
    *,
    organization_id: object = None,
    dataset_id: object = None,
):
    """Format feedback examples while gating own-storage images before judge handoff.

    Own-storage image references must pass exact ``images/<dataset>/<uuid>``
    ownership for the run organization and dataset plus real raster Content-Type
    and magic-byte validation (never audio). Rejected references are replaced
    with ``[withheld-reference]`` without invoking ``upload_image_to_s3``.
    """
    if not dpp_examples:
        return ""

    raw_input_types = getattr(embedding_manager, "input_types", None)
    input_types: list[str] = (
        list(raw_input_types) if isinstance(raw_input_types, (list, tuple, set)) else []
    )
    decode_path = embedding_manager.decode_path

    # Fast path when no example carries an own-storage image reference.
    has_own_storage_image = False
    if isinstance(dpp_examples, (list, tuple)):
        for example in dpp_examples:
            if not example or not isinstance(example[0], dict):
                continue
            for input_idx, input_type in enumerate(input_types):
                if input_type != "image" or input_idx >= len(inputs):
                    continue
                raw_val = example[0].get(inputs[input_idx])
                if isinstance(raw_val, str) and raw_val:
                    if extract_own_storage_key(decode_path(raw_val)) is not None:
                        has_own_storage_image = True
                        break
            if has_own_storage_image:
                break

    if not has_own_storage_image:
        return embedding_manager.process_examples(
            dpp_examples,
            inputs=inputs,
            feedback_col_name=feedback_col_name,
            corrected_label_col_name=corrected_label_col_name,
        )

    from tfc.utils.storage import upload_image_to_s3

    try:
        from ee.prompts.eval_prompts import FEEDBACK_FEWSHOT_PROMPT
    except ImportError:
        FEEDBACK_FEWSHOT_PROMPT = ""

    content: list[dict[str, object]] = [
        {"type": "text", "text": FEEDBACK_FEWSHOT_PROMPT}
    ]
    for example_idx, example in enumerate(dpp_examples):
        row = example[0]
        row_dataset_id = row.get("dataset_id") or dataset_id
        for input_idx, input_type in enumerate(input_types):
            if input_idx >= len(inputs):
                logger.warning(
                    "feedback_example_input_length_mismatch",
                    input_idx=input_idx,
                )
                continue
            column_name = inputs[input_idx]
            if input_type == "image":
                formatted_str = decode_path(row[column_name])
                content.append(
                    {
                        "type": "text",
                        "text": f"<example_image_{example_idx + 1}_{input_idx + 1}>",
                    }
                )
                if extract_own_storage_key(
                    formatted_str
                ) is not None and not verify_own_storage_feedback_image(
                    formatted_str,
                    dataset_id=row_dataset_id,
                    organization_id=organization_id,
                ):
                    content.append(
                        {"type": "text", "text": WITHHELD_REFERENCE_PLACEHOLDER}
                    )
                else:
                    fewshot_image_url = upload_image_to_s3(
                        formatted_str,
                        bucket_name=os.environ.get(
                            "S3_CUSTOMER_DATA_BUCKET", "fi-customer-data-dev"
                        ),
                        object_key=f"tempcust/{uuid.uuid4()}",
                    )
                    content.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": fewshot_image_url},
                        }
                    )
                content.append(
                    {
                        "type": "text",
                        "text": f"</example_image_{example_idx + 1}_{input_idx + 1}>",
                    }
                )
            elif input_type == "text":
                content.append({"type": "text", "text": f"{row[str(column_name)]}"})

        feedback_text = (
            f"Feedback: {row[feedback_col_name]}, " if row[feedback_col_name] else ""
        )
        corrected_label = (
            f"Corrected Label: {row[corrected_label_col_name]}"
            if row[corrected_label_col_name]
            else ""
        )
        content.append({"type": "text", "text": f"{feedback_text}{corrected_label}"})

    return content
