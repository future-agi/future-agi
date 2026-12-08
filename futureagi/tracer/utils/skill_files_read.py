"""Only bounded integer ordinals and counts may leave the file-read namespace."""

from __future__ import annotations

import json
from typing import Any, TypeGuard

PREFIX = "fi.skill.files_read."
ORDINAL_KEY = PREFIX + "ordinal"
UNMANAGED_COUNT_KEY = PREFIX + "unmanaged_count"
DROPPED_COUNT_KEY = PREFIX + "dropped_count"
MAX_ENTRIES = 32
MAX_ORDINAL = 999_999
MAX_COUNT = 2**31 - 1


def valid_ordinals(values: Any) -> TypeGuard[list[int] | tuple[int, ...]]:
    return (
        isinstance(values, list | tuple)
        and len(values) <= MAX_ENTRIES
        and all(type(value) is int and 0 <= value <= MAX_ORDINAL for value in values)
    )


def reserved(key):
    return isinstance(key, str) and (
        key == "fi.skill.files_read" or key.startswith(PREFIX)
    )


def sanitize_skill_files_read(attributes: dict[str, Any]) -> dict[str, Any]:
    """Drop unknown keys and malformed values without retaining any emitter text."""

    if not any(reserved(key) for key in attributes):
        return attributes
    result = {key: value for key, value in attributes.items() if not reserved(key)}
    ordinals = attributes.get(ORDINAL_KEY)
    if valid_ordinals(ordinals):
        result[ORDINAL_KEY] = list(ordinals)
    for key in (UNMANAGED_COUNT_KEY, DROPPED_COUNT_KEY):
        value = attributes.get(key)
        if type(value) is int and 0 <= value <= MAX_COUNT:
            result[key] = value
    return result


def _json_value(value, default):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def nonspan_attributes(value):
    value = _json_value(value, {})
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if not reserved(k)}


def stored_events(value):
    events = _json_value(value, [])
    if not isinstance(events, list):
        return []
    return [
        {**event, "attributes": nonspan_attributes(event["attributes"])}
        if isinstance(event, dict) and "attributes" in event
        else event
        for event in events
    ]


def stored_file_attributes(value, *, ch_numbers=False):
    """Check historical JSON (including text JSON) at each copy/read boundary."""
    value = _json_value(value, {})
    if not isinstance(value, dict):
        return {}
    if ch_numbers:
        # Numeric maps in ClickHouse represent even integer counts as Float64.
        for key in (UNMANAGED_COUNT_KEY, DROPPED_COUNT_KEY):
            count = value.get(key)
            if type(count) is float and count.is_integer() and 0 <= count <= MAX_COUNT:
                value = {**value, key: int(count)}
    result = sanitize_skill_files_read(value)
    if "eval_attributes" in result:
        result = {
            **result,
            "eval_attributes": stored_file_attributes(result["eval_attributes"]),
        }
    return result
