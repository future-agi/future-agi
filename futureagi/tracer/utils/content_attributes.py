"""Which attribute a span's input or output column is read from.

A span whose normalization profile opts in to ``content_presence`` uses
presence: the first explicit alias the span has wins even when it is empty,
null, false or zero, so an empty or redacted value is never replaced by other
content. With no alias, only a message list is used. Every other span keeps the
first non-empty value, as before.
"""

from collections.abc import Callable
from typing import Any

from tracer.utils.normalization import uses_content_presence

_EMPTY_PLACEHOLDERS: tuple[Any, ...] = (None, "", "[]", [])


def io_aliases(direction: str) -> tuple[str, str, str]:
    """The explicit keys for ``input`` or ``output``, highest precedence first."""
    return f"{direction}.value", f"fi.llm.{direction}", f"raw.{direction}"


def has_io_alias(attributes: dict[str, Any], direction: str) -> bool:
    return any(key in attributes for key in io_aliases(direction))


def content_attribute(
    attributes: dict[str, Any], direction: str, parse: Callable[[Any], Any]
) -> Any:
    """The parsed ``input`` or ``output`` column value, or None."""
    value_key, llm_key, raw_key = io_aliases(direction)
    messages = attributes.get(f"gen_ai.{direction}.messages")
    if not uses_content_presence(attributes):
        value = attributes.get(llm_key) or attributes.get(value_key)
        if value in _EMPTY_PLACEHOLDERS and attributes.get(raw_key) is not None:
            value = attributes.get(raw_key)
        if value in _EMPTY_PLACEHOLDERS:
            value = messages
        return parse(value) if value else None
    for key in (value_key, llm_key, raw_key):
        if key in attributes:
            value = attributes[key]
            return None if value is None or value == "" else parse(value)
    parsed = parse(messages) if isinstance(messages, str | list) else None
    return parsed if isinstance(parsed, list) else None
