"""
Linear-time parsing of ``{{name}}`` placeholders in user-supplied node text.

Shared by the http_request and llm_prompt nodes: input ports are created from
the names found here, and the runners fill the same placeholders. The text has
no length cap, so parsing uses plain string searches instead of a regex: a lazy
group between optional whitespace runs backtracks in cubic time on long
whitespace input.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import NamedTuple

_OPEN = "{{"
_CLOSE = "}}"


class Placeholder(NamedTuple):
    """A ``{{name}}`` in a text, where ``text[start:end]`` includes the braces."""

    start: int
    end: int
    name: str


def iter_placeholders(
    text: str, *, require_name: bool = False
) -> Iterator[Placeholder]:
    """
    Yield the placeholders of ``text`` from left to right, without overlaps.

    A placeholder runs from a ``{{`` to the next ``}}``. Its name is the text
    between them without surrounding whitespace, and cannot contain a newline.

    Args:
        text: The text to scan.
        require_name: By default a blank ``{{ }}`` is a placeholder with an
            empty name. When True every name has at least one character; see
            ``_name_from_blank`` for what a blank ``{{ }}`` gives.
    """
    start = text.find(_OPEN)
    while start != -1:
        body_start = start + len(_OPEN)
        close = text.find(_CLOSE, body_start)
        if close == -1:
            return
        body = text[body_start:close]
        name = body.strip()

        if "\n" in name:
            # Any "{{" before the last newline of the name has that newline in
            # its own name too, except the nearest one when only whitespace
            # follows it. Skipping the others keeps the scan linear.
            newline = text.rfind("\n", body_start, body_start + len(body.rstrip()))
            nearest = text.rfind(_OPEN, start + 1, newline)
            start = text.find(_OPEN, max(start + 1, nearest))
            continue

        if require_name and not name:
            name, close = _name_from_blank(text, body, close)
            if not name:
                start = text.find(_OPEN, close)
                continue

        end = close + len(_CLOSE)
        yield Placeholder(start, end, name)
        start = text.find(_OPEN, end)


def _name_from_blank(text: str, body: str, close: int) -> tuple[str, int]:
    """
    The name and closing position of a blank ``{{ }}`` that must have a name.

    The name is the text from the blank's own ``}}`` up to the next ``}}`` when
    both are on one line, else the last whitespace character that is not a
    newline. It is empty when there is neither.
    """
    next_close = text.find(_CLOSE, close + 1)
    if next_close != -1:
        name = text[close:next_close].rstrip()
        if "\n" not in name:
            return name, next_close
    return body.replace("\n", "")[-1:], close


def render_placeholders(text: str, resolve: Callable[[str], str]) -> str:
    """Replace each placeholder with ``resolve(name)``; the result is not rescanned."""
    parts: list[str] = []
    position = 0
    for placeholder in iter_placeholders(text):
        parts.append(text[position : placeholder.start])
        parts.append(resolve(placeholder.name))
        position = placeholder.end
    parts.append(text[position:])
    return "".join(parts)


def is_single_placeholder(text: str) -> bool:
    """True when ``text`` is one named placeholder and nothing else but whitespace."""
    stripped = text.strip()
    if not (stripped.startswith(_OPEN) and stripped.endswith(_CLOSE)):
        return False
    body = stripped[len(_OPEN) : -len(_CLOSE)]
    return "{" not in body and "}" not in body and bool(body.strip())
