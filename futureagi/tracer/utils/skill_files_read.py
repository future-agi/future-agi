"""Only bounded integer ordinals and counts may leave the file-read namespace."""

from __future__ import annotations

import json
from collections.abc import Iterable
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


RESERVED_KEY_MESSAGE = "Skill file-read evidence keys cannot be requested."


def reserved(key: Any) -> bool:
    return isinstance(key, str) and (
        key == "fi.skill.files_read" or key.startswith(PREFIX)
    )


# The exact keys that hold the evidence namespace as a nested value: a stored
# object (or its JSON text) under one of them can carry ``files_read`` inside.
CONTAINER_KEYS = ("fi", "fi.skill")


def reserved_value_key(key: Any) -> bool:
    """Whether the values stored under ``key`` may not be read back as they are.

    The evidence keys themselves, and the two container keys that hold them as
    a nested object. Reads of values by key name refuse all of these; lists and
    searches of key names are unaffected."""
    return reserved(key) or (isinstance(key, str) and key in CONTAINER_KEYS)


def reserved_keys(keys: Iterable[Any]) -> tuple[str, ...]:
    """The reserved evidence keys among ``keys``, in deterministic order.

    A request for one of these names is refused with ``RESERVED_KEY_MESSAGE``
    wherever attribute keys are read back, so a key name cannot be used to ask
    for the evidence."""
    return tuple(sorted({key for key in keys if reserved(key)}))


def _without_file_evidence(attributes, prefix=""):
    """Remove the reserved subtree, whether keys are dotted or expanded by CH.

    A ``fi`` or ``fi.skill`` value held as JSON text is decoded as a container
    is everywhere else; text that does not decode to an object cannot be shown
    free of evidence and is dropped."""
    result = attributes
    for key, value in attributes.items():
        path = f"{prefix}{key}"
        if path in CONTAINER_KEYS and isinstance(value, str):
            decoded = _json_object(value)
            cleaned = _without_file_evidence(decoded, f"{path}.") if decoded else None
            if cleaned is decoded:
                # No evidence in it: the text stays as it was stored.
                continue
        elif path in CONTAINER_KEYS and isinstance(value, dict):
            cleaned = _without_file_evidence(value, f"{path}.")
            if cleaned is value:
                continue
        elif path in CONTAINER_KEYS and isinstance(value, list):
            # A list of objects held at a container key: each object is the
            # container's value. Anything else in it cannot be shown free of
            # evidence, so the list is dropped.
            items = [
                _without_file_evidence(item, f"{path}.")
                if isinstance(item, dict)
                else None
                for item in value
            ]
            if all(item is old for item, old in zip(items, value, strict=True)):
                continue
            cleaned = None if any(item is None for item in items) else items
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

    result: dict[str, Any] = _without_file_evidence(attributes)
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


def _read_object(value):
    """``value`` as a dict, read as the call-link resolver reads a container: a
    dict as it is, JSON text decoded, and decoded once more when it held quoted
    JSON text (a ``String`` column read through ``toJSONString``). None when it
    does not read as one."""
    for _ in range(2):
        if not isinstance(value, str):
            break
        text = value.strip()
        if not text:
            return None
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            return None
    return value if isinstance(value, dict) else None


def _json_object(value):
    """``_read_object``, or ``{}`` for a value that does not read as a dict."""
    value = _read_object(value)
    return {} if value is None else value


def nonspan_attributes(value):
    return _without_file_evidence(_json_object(value))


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
    """Check historical JSON (including text JSON) at each copy/read boundary.

    Every level is decoded as the call-link resolver decodes a container, so a
    call link held as quoted JSON text stays a link after the file evidence is
    taken out."""
    value = _json_object(value)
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


# The checks below take file evidence out of a value as the ones above do, but
# return the value itself when it holds none, and keep text as text when it
# does, so a later step reads the value in the form it was sent. Text that
# names the namespace is always written again from what it reads as. A value
# that does not read as its container is kept as sent unless it names the
# namespace; then it is stored empty, as the checks above read it.

# The dotted and the expanded form of a file-read key both hold this.
_NAMESPACE_MARK = "files_read"


def _names_namespace(value):
    """Whether *value*, as text or written as JSON text, holds the namespace's
    last key segment. A value that cannot be written as JSON counts as one
    that does."""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, default=str)
        except (TypeError, ValueError, RecursionError):
            return True
    return _NAMESPACE_MARK in value


def _unread(value, empty):
    """*value*, which does not read as its container, as sent, or *empty* when
    it names the namespace."""
    return empty if _names_namespace(value) else value


def _read_list(value):
    """*value* as a list, with JSON text decoded once as ``stored_events``
    reads it. None when it does not read as one."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value if isinstance(value, list) else None


def _json_text(value):
    """*value* as JSON text with non-ASCII characters kept as they are, or
    escaped when one cannot be encoded as UTF-8 (a lone surrogate)."""
    text = json.dumps(value, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value)
    return text


def _as_sent(cleaned, sent):
    return _json_text(cleaned) if isinstance(sent, str) else cleaned


def _checked(value, read, cleaned):
    """*value* itself when its check took nothing out of *read*, the value it
    reads as. Text that names the namespace is written again from *cleaned*
    even then: a repeated key can hold a copy its reading does not show."""
    if cleaned is read and not (isinstance(value, str) and _names_namespace(value)):
        return value
    return _as_sent(cleaned, value)


def nonspan_attributes_as_sent(value):
    """``nonspan_attributes``, or *value* itself when it holds no file evidence."""
    attributes = _read_object(value)
    if attributes is None:
        return _unread(value, {})
    return _checked(value, attributes, _without_file_evidence(attributes))


def events_as_sent(value):
    """``stored_events``, or *value* itself when no event holds file evidence.
    An event left with none keeps its attributes as sent."""
    events = _read_list(value)
    if events is None:
        return _unread(value, [])
    cleaned = events
    for i, event in enumerate(events):
        if not isinstance(event, dict) or "attributes" not in event:
            continue
        attributes = nonspan_attributes_as_sent(event["attributes"])
        if attributes is not event["attributes"]:
            if cleaned is events:
                cleaned = list(events)
            cleaned[i] = {**event, "attributes": attributes}
    return _checked(value, events, cleaned)


def file_attributes_as_sent(value):
    """``stored_file_attributes``, or *value* itself when it holds no file
    evidence. A nested ``eval_attributes`` is checked the same way."""
    attributes = _read_object(value)
    if attributes is None:
        return _unread(value, {})
    cleaned = sanitize_skill_files_read(attributes)
    if "eval_attributes" in cleaned:
        legacy = file_attributes_as_sent(cleaned["eval_attributes"])
        if legacy is not cleaned["eval_attributes"]:
            cleaned = {**cleaned, "eval_attributes": legacy}
    return _checked(value, attributes, cleaned)
