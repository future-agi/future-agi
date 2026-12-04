"""Canonical JSON bytes and digests shared by the hosted harness and versioning."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        _json_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_digest(value: object) -> str:
    return "sha256:" + hashlib.sha256(canonical_json_bytes(value)).hexdigest()


_PASSTHROUGH_SCALAR_TYPES = (str, int, float, bool)


def _json_value(value: object) -> object:
    if value is None or type(value) in _PASSTHROUGH_SCALAR_TYPES:
        return value
    if type(value) is dict:
        changed = False
        converted: dict[str, object] = {}
        for key, item in value.items():
            str_key = key if type(key) is str else str(key)
            conv_item = _json_value(item)
            if str_key is not key or conv_item is not item:
                changed = True
            converted[str_key] = conv_item
        return converted if changed else value
    if type(value) is list:
        changed = False
        converted_list = []
        for item in value:
            conv_item = _json_value(item)
            if conv_item is not item:
                changed = True
            converted_list.append(conv_item)
        return converted_list if changed else value
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return _rfc3339(value)
    return value


def _rfc3339(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    value = value.astimezone(UTC)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")
