"""The text of a converted span attribute, for code that reads it as text."""

from typing import Any


def text_attribute(value: Any) -> str:
    """*value* when it is a string, and "" for anything else.

    A converted span attribute can be a number, a bool, a list or a dict where
    text is expected: a double that is not finite ("NaN", "Infinity" or
    "-Infinity") is read back as a float. Code that calls string methods on
    such an attribute (a span kind, an operation name, a provider or model
    name) reads it through this, so any value that is not text reads as no
    text.
    """
    return value if isinstance(value, str) else ""
