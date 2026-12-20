"""DRF parser and content-negotiation hardening.

- ``SafeJSONParser`` restricts JSON body decoding to strict UTF-8 / ASCII
  charsets (blocking Python byte-transform codecs such as ``unicode_escape``,
  ``idna``, ``punycode``, ``bz2``, ``zlib``, ``base64`` that can amplify a
  small wire payload past ``DATA_UPLOAD_MAX_MEMORY_SIZE``) and enforces a hard
  read limit on the raw stream before decoding.
- ``BoundedContentNegotiation`` caps the ``Accept`` header byte length and
  media-range count before DRF's content negotiation runs to prevent CPU
  exhaustion from crafted unbounded ``Accept`` lists.
"""

from __future__ import annotations

import codecs
import json
from typing import Any

from django.conf import settings
from rest_framework.exceptions import NotAcceptable, ParseError
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.parsers import JSONParser
from rest_framework.utils import json as drf_json

ALLOWED_JSON_CHARSETS = frozenset({"utf-8", "utf8", "utf_8", "utf-8-sig", "ascii"})
DEFAULT_MAX_JSON_BODY_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_MAX_JSON_DEPTH = 1000
MAX_ACCEPT_HEADER_BYTES = 1024
MAX_ACCEPT_MEDIA_RANGES = 16


def _normalized_charset(media_type_params: dict[str, Any] | None) -> str:
    raw = ""
    if isinstance(media_type_params, dict):
        raw = str(media_type_params.get("charset") or "").strip().lower()
    if not raw:
        return "utf-8"
    try:
        canonical = codecs.lookup(raw).name.lower()
    except LookupError as exc:
        raise ParseError("Unsupported JSON charset.") from exc
    if raw not in ALLOWED_JSON_CHARSETS and canonical not in ALLOWED_JSON_CHARSETS:
        raise ParseError("Unsupported JSON charset; only UTF-8 is accepted.")
    return "utf-8"


def _max_json_body_bytes() -> int:
    configured = getattr(
        settings, "DATA_UPLOAD_MAX_MEMORY_SIZE", DEFAULT_MAX_JSON_BODY_BYTES
    )
    if configured is None or configured <= 0:
        return DEFAULT_MAX_JSON_BODY_BYTES
    return int(configured)


def _enforce_max_json_depth(value: Any, max_depth: int) -> None:
    """Iteratively reject decoded JSON nested deeper than ``max_depth``."""
    if not isinstance(value, dict | list):
        return
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise ParseError("JSON parse error - nesting is too deep")
        next_depth = depth + 1
        children = current.values() if isinstance(current, dict) else current
        for child in children:
            if isinstance(child, dict | list):
                if next_depth > max_depth:
                    raise ParseError("JSON parse error - nesting is too deep")
                stack.append((child, next_depth))


def parse_safe_json_stream(
    stream: Any,
    *,
    media_type: str | None = None,
    max_bytes: int | None = None,
    strict: bool = True,
    max_depth: int | None = DEFAULT_MAX_JSON_DEPTH,
) -> Any:
    """Decode a JSON byte stream with charset, size, and nesting-depth caps."""
    params: dict[str, Any] = {}
    if media_type and ";" in media_type:
        for part in media_type.split(";")[1:]:
            if "=" in part:
                k, v = part.split("=", 1)
                params[k.strip().lower()] = v.strip().strip('"').strip("'")
    encoding = _normalized_charset(params)
    limit = (
        int(max_bytes)
        if max_bytes is not None and max_bytes > 0
        else _max_json_body_bytes()
    )

    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ParseError(f"Request body exceeds maximum allowed size ({limit} bytes).")
    if not raw:
        return {}
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError as exc:
        raise ParseError("Request body is not valid UTF-8.") from exc
    try:
        parse_constant = drf_json.strict_constant if strict else None
        parsed = json.loads(text, parse_constant=parse_constant)
    except RecursionError as exc:
        raise ParseError("JSON parse error - nesting is too deep") from exc
    except ValueError as exc:
        raise ParseError(f"JSON parse error - {exc}") from exc
    if max_depth is not None and max_depth > 0:
        _enforce_max_json_depth(parsed, max_depth)
    return parsed


class SafeJSONParser(JSONParser):
    """JSONParser that blocks byte-transform charsets and enforces bounded reads."""

    max_body_bytes: int | None = None

    def get_max_body_bytes(self) -> int:
        if self.max_body_bytes is not None and self.max_body_bytes > 0:
            return int(self.max_body_bytes)
        return _max_json_body_bytes()

    def parse(self, stream, media_type=None, parser_context=None):
        return parse_safe_json_stream(
            stream,
            media_type=media_type,
            max_bytes=self.get_max_body_bytes(),
            strict=bool(self.strict),
        )


class BoundedContentNegotiation(DefaultContentNegotiation):
    """DefaultContentNegotiation that bounds the Accept header length and item count."""

    def select_renderer(self, request, renderers, format_suffix=None):
        accept = ""
        if hasattr(request, "META") and isinstance(request.META, dict):
            accept = str(request.META.get("HTTP_ACCEPT") or "")
        if len(accept) > MAX_ACCEPT_HEADER_BYTES:
            raise NotAcceptable("Accept header is too large.")
        if accept and accept.count(",") >= MAX_ACCEPT_MEDIA_RANGES:
            raise NotAcceptable("Accept header contains too many media ranges.")
        return super().select_renderer(request, renderers, format_suffix=format_suffix)
