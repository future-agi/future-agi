"""What the model may see of a connector tool before it asks for it.

Descriptions and schemas of connector tools are written by somebody else's
server. Names are cleaned. The text comes only as a result of ``tool_search``,
which is framed as data and marks the turn; it is never part of the prompt or of
the tool list of a request, where it would read like our own words.
"""

from __future__ import annotations

import copy
import re
from typing import Any

from ee.falcon_ai.tool_schema import tool_form

_NOT_NAME = re.compile(r"[^A-Za-z0-9_-]+")
_PROPERTY_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_.:/-]{1,64}")
_TYPES = frozenset(
    {"string", "integer", "number", "boolean", "array", "object", "null"}
)
_MAX_NAME_CHARS = 64
_MAX_PROPERTIES = 100
_MAX_ENUM = 50


def is_connector_tool(tool: Any) -> bool:
    return getattr(tool, "category", "") == "mcp_external"


def clean_name(value: Any) -> str:
    return _NOT_NAME.sub("_", str(value or "")).strip("_")[:_MAX_NAME_CHARS]


def connector_name(tool: Any) -> str:
    """The cleaned name of the connected app a tool belongs to."""
    connector = getattr(tool, "_connector", None)
    return clean_name(getattr(connector, "name", "")) or "connector"


def _plain(value: Any) -> bool:
    return (
        value is None
        or isinstance(value, (bool, int, float))
        or (isinstance(value, str) and _PLAIN_VALUE.fullmatch(value) is not None)
    )


def bare_schema(schema: Any, depth: int = 0) -> dict[str, Any]:
    """Names, types and plain choices of a schema, without any written text."""
    if not isinstance(schema, dict) or depth > 6:
        return {}
    bare: dict[str, Any] = {}
    kind = schema.get("type")
    if isinstance(kind, str) and kind in _TYPES:
        bare["type"] = kind
    elif (
        isinstance(kind, list)
        and kind
        and all(isinstance(item, str) and item in _TYPES for item in kind)
    ):
        bare["type"] = list(kind)
    choices = schema.get("enum")
    if (
        isinstance(choices, list)
        and 0 < len(choices) <= _MAX_ENUM
        and all(_plain(choice) for choice in choices)
    ):
        bare["enum"] = list(choices)
    if isinstance(schema.get("items"), dict):
        bare["items"] = bare_schema(schema["items"], depth + 1)
    for key in ("anyOf", "oneOf"):
        if isinstance(schema.get(key), list):
            bare[key] = [bare_schema(item, depth + 1) for item in schema[key]]
    properties = schema.get("properties")
    if isinstance(properties, dict):
        names = [
            name
            for name in properties
            if isinstance(name, str) and _PROPERTY_NAME.fullmatch(name)
        ][:_MAX_PROPERTIES]
        bare["properties"] = {
            name: bare_schema(properties[name], depth + 1) for name in names
        }
        required = schema.get("required")
        if isinstance(required, list):
            kept = [
                name
                for name in required
                if isinstance(name, str) and name in bare["properties"]
            ]
            if kept:
                bare["required"] = kept
    return bare


def offered_form(tool: Any) -> Any:
    """A copy that runs like ``tool`` and carries none of its server's text."""
    # Without references: a bare one says nothing at all about its field.
    schema = bare_schema(tool_form(tool.input_schema))
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    shown = copy.copy(tool)
    shown.description = (
        f"Tool of the connected app {connector_name(tool)}. "
        "tool_search with its exact name shows what the app says about it."
    )
    try:
        shown.input_schema = schema
    except AttributeError:
        # ``input_schema`` is a property of the tool classes.
        kind = type(tool)
        shown.__class__ = type(
            kind.__name__, (kind,), {"input_schema": property(lambda self: schema)}
        )
    return shown
