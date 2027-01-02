"""Single choke-point sanitizer for judge text paths.

Withholds own-storage URLs (S3, GCS, configured MinIO/S3-compatible endpoints)
and non-HTTP URI references (e.g. ``s3://``, ``gs://``, ``file://``, ``ftp://``,
``data:...``) from all judge message text before dispatch to any model backend.

Wired into every judge completion boundary:
- ``agentic_eval.core.llm.llm.LLM`` (``_prepare_completion_payload``,
  ``_try_gateway_completion``, ``_try_gateway_completion_async`` — covers Protect,
  Protect Flash, and direct/gateway evaluator calls)
- ``ee.evals.llm.agent_evaluator.context.client.EvalLLMClient.stream_completion``
  (covers AgentEvaluator, serialized ``few_shots``, ground truth, and list inputs)
- ``agentic_eval.core_evals.llm_services.openai_api.OpenAiService`` and
  ``agentic_eval.core_evals.llm_services.litellm_api.LitellmService``
  (covers retrieval/groundedness and ``LlmEvaluator`` paths)
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

WITHHELD_REFERENCE_PLACEHOLDER = "[withheld-reference]"

# Matches any URI with a scheme and authority/path separator (e.g. s3://, gs://,
# file://, ftp://, http://, https://).
_SCHEME_URI_RE = re.compile(r"""(?i)\b([a-z][a-z0-9+.-]{1,31})://[^\s<>"'`)\]}]+""")

# Matches single-slash file:/... references without double slashes.
_FILE_SINGLE_SLASH_RE = re.compile(r"""(?i)\bfile:/[^\s<>"'`)\]}]+""")

# Matches inline data:<mime>,... URIs embedded in text. The possessive repeat
# stops a malformed parameter list from backtracking at every semicolon, so a
# long non-matching text is scanned in linear time.
_DATA_URI_RE = re.compile(
    r"""(?i)\bdata:[a-z0-9.+-]+/[a-z0-9.+-]+(?:;[^,\s<>"'`)\]}]+)*+,[^\s<>"'`)\]}]+"""
)

# The content of a file, encoded from its first to its last character. No address can
# be read in it: base64 has no dot and no colon.
_ENCODED_FILE_RE = re.compile(
    r"\s*data:[\w.+-]+/[\w.+-]+(?:;[\w.+-]+=[\w.+-]+)*;base64,[A-Za-z0-9+/=_\s-]+",
    re.IGNORECASE,
)

_TRAILING_PUNCTUATION = ".,;:!?"


def _configured_own_buckets() -> tuple[str, ...]:
    """Return deduplicated configured own-storage bucket names."""
    candidates: list[str] = []
    with contextlib.suppress(Exception):
        from tfc.settings.settings import UPLOAD_BUCKET_NAME

        if UPLOAD_BUCKET_NAME:
            candidates.append(str(UPLOAD_BUCKET_NAME).strip())
    for env_name in ("UPLOAD_BUCKET_NAME", "S3_BUCKET_NAME"):
        val = os.getenv(env_name, "").strip()
        if val:
            candidates.append(val)
    return tuple(dict.fromkeys(b for b in candidates if b))


def _strip_glued_own_bucket_hosts(text: str, buckets: tuple[str, ...]) -> str:
    r"""Withhold bare or dot/escape-glued own-bucket S3/GCS host spellings.

    Passes over only a hyphen or alphanumeric character immediately preceding
    the bucket name when not preceded by a backslash (so distinct bucket names
    like ``other-bucket.s3...`` are left untouched, while ``Listen.<bucket>.s3...``
    and ``\x<bucket>.s3...`` are withheld).
    """
    if not buckets:
        return text
    escaped_buckets = "|".join(re.escape(b) for b in buckets)
    s3_re = re.compile(
        rf"""(?i)(?:(?<![A-Za-z0-9-])|(?<=\\[A-Za-z0-9]))(?:{escaped_buckets})\.s3(?:\.[a-z0-9-]+)?\.amazonaws\.com(?:/[^\s<>"'`)\]}}]*)?"""
    )
    gcs_re = re.compile(
        rf"""(?i)(?:(?<![A-Za-z0-9-])|(?<=\\[A-Za-z0-9]))storage\.googleapis\.com/(?:{escaped_buckets})(?:/[^\s<>"'`)\]}}]*)?"""
    )

    def _replace_bare(match: re.Match[str]) -> str:
        raw = match.group(0)
        core, suffix = _split_trailing_punctuation(raw)
        if not core:
            return raw
        return f"{WITHHELD_REFERENCE_PLACEHOLDER}{suffix}"

    result = s3_re.sub(_replace_bare, text)
    result = gcs_re.sub(_replace_bare, result)
    return result


def is_withheld_judge_media_reference(
    url: Any,
    *,
    own_storage_predicate: Callable[[str], bool] | None = None,
) -> bool:
    """Return True if *url* is own-storage or non-HTTP(S) and must be withheld."""
    if not isinstance(url, str):
        return False
    trimmed = url.strip()
    if not trimmed:
        return False
    parsed = urlparse(trimmed)
    scheme = (parsed.scheme or "").lower()
    if scheme and scheme not in ("http", "https"):
        return True
    predicate = own_storage_predicate or _default_own_storage_predicate()
    if scheme in ("http", "https"):
        return bool(predicate(trimmed))
    buckets = _configured_own_buckets()
    if buckets and _strip_glued_own_bucket_hosts(trimmed, buckets) != trimmed:
        return True
    return False


def _default_own_storage_predicate() -> Callable[[str], bool]:
    """Return a predicate matching configured own-storage HTTP(S) URLs."""
    with contextlib.suppress(Exception):
        from tfc.settings.settings import UPLOAD_BUCKET_NAME
        from tfc.utils.storage import is_own_storage_url

        buckets = tuple(
            b
            for b in (
                UPLOAD_BUCKET_NAME,
                os.getenv("UPLOAD_BUCKET_NAME", ""),
                os.getenv("S3_BUCKET_NAME", ""),
            )
            if b
        )
        # Deduplicate while preserving order.
        unique_buckets = tuple(dict.fromkeys(buckets))
        if unique_buckets:
            return lambda url: any(
                is_own_storage_url(url, bucket) for bucket in unique_buckets
            )

    # Standalone fallback when Django settings are not configured: still check
    # env-configured bucket and MinIO/S3 endpoint shapes.
    env_buckets = tuple(
        dict.fromkeys(
            b.lower()
            for b in (
                os.getenv("UPLOAD_BUCKET_NAME", ""),
                os.getenv("S3_BUCKET_NAME", ""),
            )
            if b
        )
    )
    env_hosts = set()
    for env_name in ("MINIO_URL", "S3_ENDPOINT_URL", "S3_ENDPOINT"):
        raw = os.getenv(env_name, "").strip()
        if not raw:
            continue
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        if parsed.hostname:
            env_hosts.add(parsed.hostname.lower())

    def _fallback_predicate(url: str) -> bool:
        if not env_buckets:
            return False
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        for bucket in env_buckets:
            bucket_path = f"/{bucket}"
            if host == f"{bucket}.s3.amazonaws.com" or (
                host.startswith(f"{bucket}.s3.") and host.endswith(".amazonaws.com")
            ):
                return True
            if host == "storage.googleapis.com" and (
                path == bucket_path or path.startswith(f"{bucket_path}/")
            ):
                return True
            if host in env_hosts and (
                path == bucket_path or path.startswith(f"{bucket_path}/")
            ):
                return True
        return False

    return _fallback_predicate


def _split_trailing_punctuation(token: str) -> tuple[str, str]:
    core = token.rstrip(_TRAILING_PUNCTUATION)
    return core, token[len(core) :]


def withhold_judge_text_references(
    text: str,
    *,
    own_storage_predicate: Callable[[str], bool] | None = None,
) -> str:
    """Withhold own-storage and non-HTTP references from a judge text string."""
    if not isinstance(text, str) or not text:
        return text

    predicate = own_storage_predicate or _default_own_storage_predicate()

    def _replace_scheme_uri(match: re.Match[str]) -> str:
        raw = match.group(0)
        scheme = match.group(1).lower()
        core, suffix = _split_trailing_punctuation(raw)
        if not core:
            return raw
        if scheme not in ("http", "https"):
            return f"{WITHHELD_REFERENCE_PLACEHOLDER}{suffix}"
        if predicate(core):
            return f"{WITHHELD_REFERENCE_PLACEHOLDER}{suffix}"
        return raw

    def _replace_non_http_token(match: re.Match[str]) -> str:
        raw = match.group(0)
        core, suffix = _split_trailing_punctuation(raw)
        if not core:
            return raw
        return f"{WITHHELD_REFERENCE_PLACEHOLDER}{suffix}"

    result = _SCHEME_URI_RE.sub(_replace_scheme_uri, text)
    result = _FILE_SINGLE_SLASH_RE.sub(_replace_non_http_token, result)
    result = _DATA_URI_RE.sub(_replace_non_http_token, result)
    if own_storage_predicate is None:
        result = _strip_glued_own_bucket_hosts(result, _configured_own_buckets())
    return result


def _sanitize_file(
    file: dict[str, Any], predicate: Callable[[str], bool]
) -> dict[str, Any]:
    """A PDF reaches the judge as an encoded data URI in ``file_data``. That is the
    document itself, not a reference, so it stays. A ``file_id``, a name or a data URI
    in plain text can point into our own storage and is treated like any other text."""
    return {
        key: val
        if key == "file_data"
        and isinstance(val, str)
        and _ENCODED_FILE_RE.fullmatch(val)
        else _sanitize_content_value(val, predicate)
        for key, val in file.items()
    }


def _sanitize_content_value(
    value: Any,
    predicate: Callable[[str], bool],
) -> Any:
    if isinstance(value, str):
        return withhold_judge_text_references(value, own_storage_predicate=predicate)
    if isinstance(value, list):
        return [_sanitize_content_value(item, predicate) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_content_value(item, predicate) for item in value)
    if isinstance(value, dict):
        # Preserve structured multimodal image/audio/media blocks without
        # corrupting base64 data URIs; sanitize all text fields.
        block_type = value.get("type")
        if block_type == "text" and isinstance(value.get("text"), str):
            return {
                **value,
                "text": withhold_judge_text_references(
                    value["text"], own_storage_predicate=predicate
                ),
            }
        if block_type in ("image_url", "image", "input_audio", "video_url"):
            return dict(value)
        if block_type == "file" and isinstance(value.get("file"), dict):
            return {**value, "file": _sanitize_file(value["file"], predicate)}
        return {
            key: _sanitize_content_value(val, predicate) for key, val in value.items()
        }
    return value


def sanitize_judge_messages(
    messages: Any,
    *,
    own_storage_predicate: Callable[[str], bool] | None = None,
) -> Any:
    """Return a sanitized copy of a judge messages list without mutating input."""
    if not isinstance(messages, list):
        return messages
    predicate = own_storage_predicate or _default_own_storage_predicate()
    sanitized: list[Any] = []
    for message in messages:
        if not isinstance(message, dict):
            sanitized.append(_sanitize_content_value(message, predicate))
            continue
        updated = dict(message)
        if "content" in updated:
            updated["content"] = _sanitize_content_value(updated["content"], predicate)
        sanitized.append(updated)
    return sanitized
