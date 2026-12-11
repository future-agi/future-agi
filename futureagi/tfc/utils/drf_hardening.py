"""DRF parser and content-negotiation hardening (OME-1911).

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

ALLOWED_JSON_CHARSETS = frozenset({"utf-8", "utf8", "utf_8", "utf-8-sig", "ascii"})
DEFAULT_MAX_JSON_BODY_BYTES = 10 * 1024 * 1024  # 10 MiB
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


class SafeJSONParser(JSONParser):
    """JSONParser that blocks byte-transform charsets and enforces bounded reads."""

    def parse(self, stream, media_type=None, parser_context=None):
        parser_context = parser_context or {}
        params: dict[str, Any] = {}
        if media_type and ";" in media_type:
            for part in media_type.split(";")[1:]:
                if "=" in part:
                    k, v = part.split("=", 1)
                    params[k.strip().lower()] = v.strip().strip('"').strip("'")
        encoding = _normalized_charset(params)
        max_bytes = _max_json_body_bytes()

        raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ParseError(
                f"Request body exceeds maximum allowed size ({max_bytes} bytes)."
            )
        if not raw:
            return {}
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError as exc:
            raise ParseError("Request body is not valid UTF-8.") from exc
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ParseError(f"JSON parse error - {exc}") from exc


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
