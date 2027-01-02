"""Text that can be sent to a model and saved in the database.

A server that cuts its texts at a fixed length can leave half an emoji behind.
That cannot be written as UTF-8, and PostgreSQL takes no NUL. Either one, anywhere
in a result, would lose the whole turn.
"""

from __future__ import annotations

import re
from typing import Any

_HALF_CHARACTER = re.compile("[\ud800-\udfff]")
# How JSON writes them: a first half without a second, a second without a first, NUL.
# Every form begins with the same two characters, which makes the search fast. A pair
# behind one more backslash can be a written "\ud83d" and a lone half after it.
_WRITTEN_IN_JSON = re.compile(
    r"\\u(?:0000"
    r"|[dD][89abAB][0-9a-fA-F]{2}(?!\\u[dD][c-fC-F])"
    r"|[dD][c-fC-F](?<!(?<!\\)\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F]))"
)


def is_clean(text: str) -> bool:
    if "\0" in text:
        return False
    if text.isascii():
        return True
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def clean_text(text: str) -> str:
    """``text`` without NUL and with U+FFFD for each half of a character."""
    if is_clean(text):
        return text
    return _HALF_CHARACTER.sub("\ufffd", text.replace("\0", ""))


def may_write_unclean(json_text: str) -> bool:
    """Whether the values of a JSON text can be unclean although the text is not."""
    return _WRITTEN_IN_JSON.search(json_text) is not None


def clean_value(value: Any) -> Any:
    """``clean_text`` for every text and field name of a JSON-like value."""
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, dict):
        kept: dict[Any, Any] = {}
        for key, item in value.items():
            name = clean_text(key) if isinstance(key, str) else key
            while name is not key and (name in kept or name in value):
                # Two names became the same. No field may get lost.
                name += "\ufffd"
            kept[name] = clean_value(item)
        return kept
    if isinstance(value, (list, tuple)):
        return [clean_value(item) for item in value]
    return value
