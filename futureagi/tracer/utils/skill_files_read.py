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


def _without_file_evidence(attributes, prefix=""):
    """Remove the reserved subtree, whether keys are dotted or expanded by CH."""
    result = attributes
    for key, value in attributes.items():
        path = f"{prefix}{key}"
        if path in ("fi", "fi.skill") and isinstance(value, dict):
            cleaned = _without_file_evidence(value, f"{path}.")
            if cleaned is value:
                continue
        elif reserved(path):
            cleaned = None
        else:
            continue
        if result is attributes:
            result = attributes.copy()
        if cleaned:
            result[key] = cleaned
        else:
            del result[key]
    return result


def sanitize_skill_files_read(attributes: dict[str, Any]) -> dict[str, Any]:
    """Drop unknown keys and malformed values without retaining any emitter text."""

    result = _without_file_evidence(attributes)
    if result is attributes:
        return attributes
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


def _json_object(value):
    """``value`` as a dict, read as the call-link resolver reads a container: a
    dict as it is, JSON text decoded, and decoded once more when it held quoted
    JSON text (a ``String`` column read through ``toJSONString``). Anything
    else reads ``{}``."""
    for _ in range(2):
        if not isinstance(value, str):
            break
        text = value.strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def nonspan_attributes(value):
    value = _json_value(value, {})
    if not isinstance(value, dict):
        return {}
    return _without_file_evidence(value)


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
        # Decoded as the call-link resolver decodes it, so a call link held as
        # quoted JSON text stays a link after the file evidence is taken out.
        result = {
            **result,
            "eval_attributes": stored_file_attributes(
                _json_object(result["eval_attributes"])
            ),
        }
    return result
