"""Shared parser for JSON-encoded array query parameters in simulate serializers."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any, TypeVar

from rest_framework import serializers

T = TypeVar("T")

MAX_JSON_ARRAY_QUERY_ITEMS = 100


def parse_uuid_query_item(
    item: Any, *, invalid_message: str = "Invalid UUID: {item}"
) -> uuid.UUID:
    """Validate and coerce a single query-array item into a ``uuid.UUID``."""
    try:
        return uuid.UUID(str(item))
    except (ValueError, AttributeError, TypeError) as exc:
        raise serializers.ValidationError(invalid_message.format(item=item)) from exc


def parse_json_array_query_param(
    value: Any,
    *,
    allow_empty: bool = True,
    max_items: int | None = MAX_JSON_ARRAY_QUERY_ITEMS,
    item_validator: Callable[[Any], T] | None = None,
    invalid_json_message: str = "Must be valid JSON.",
    not_array_message: str = "Must be a JSON array.",
    empty_message: str = "List cannot be empty.",
    too_many_message: str | None = None,
) -> list[T]:
    """Parse and validate a JSON-encoded list query parameter with an optional item cap."""
    try:
        parsed = json.loads(value)
    except (json.JSONDecodeError, TypeError) as exc:
        raise serializers.ValidationError(invalid_json_message) from exc
    if not isinstance(parsed, list):
        raise serializers.ValidationError(not_array_message)
    if not allow_empty and not parsed:
        raise serializers.ValidationError(empty_message)
    if max_items is not None and len(parsed) > max_items:
        msg = (
            too_many_message
            if too_many_message is not None
            else f"Cannot specify more than {max_items} items."
        )
        raise serializers.ValidationError(msg)
    if item_validator is None:
        return parsed
    return [item_validator(item) for item in parsed]
