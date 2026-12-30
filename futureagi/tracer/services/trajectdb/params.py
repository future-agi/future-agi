"""Bind query parameters for TrajectDB's ClickHouse HTTP route.

Two placeholder styles:

``{name:Type}``
    Sent as ``param_<name>`` and bound by the server. TrajectDB caps the
    request line at 8 KiB and takes parameters nowhere else, so the largest
    values are written into the statement as literals once the URL is full.
``%(name)s``
    Written into the statement as a literal of the Python type: a tuple
    becomes ``(...)``, a list ``[...]``. A statement that uses this style
    writes a plain percent sign as ``%%``, also inside string literals.

Literals escape backslash and quote. ``/`` reads backslash escapes whatever
``X-TrajectDB-Sql-Dialect`` says, so never use them with the standard dialect.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from urllib.parse import quote
from uuid import UUID

# Quoted text and comments first, so a placeholder inside one is left alone.
_TOKEN = re.compile(
    r"""
    (?P<skip>
        '(?:[^'\\]|\\.|'')*'
      | "(?:[^"\\]|\\.|"")*"
      | `(?:[^`\\]|\\.|``)*`
      | --[^\n]*
      | /\*.*?\*/
    )
    | \{\s*(?P<typed>[A-Za-z_]\w*)\s*:\s*(?P<type>[^{}]+?)\s*\}
    | %\((?P<python>[A-Za-z_]\w*)\)s
    | (?P<percent>%%)
    """,
    re.X | re.S,
)
_NUMERIC_TYPE = re.compile(
    r"\A(?:U?Int(?:8|16|32|64|128|256)|Float(?:32|64)|Decimal\d*(?:\([\d\s,]*\))?)\Z"
)
_NUMBER = re.compile(r"\A[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")
_IDENTIFIER = re.compile(r"\A[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?\Z")
_ESCAPES = str.maketrans(
    {
        "\\": "\\\\",
        "'": "\\'",
        "\n": "\\n",
        "\t": "\\t",
        "\r": "\\r",
        "\0": "\\0",
        "\b": "\\b",
        "\f": "\\f",
    }
)


def identifier(name: str) -> str:
    """``name`` (``table`` or ``database.table``), refused unless it is plain."""
    if not _IDENTIFIER.match(name):
        raise ValueError(f"not a plain TrajectDB identifier: {name!r}")
    return name


def datetime_text(value: datetime) -> str:
    """UTC text of fixed width, so stored values also sort as text.

    TrajectDB returns a stored ``DateTime64`` exactly as it was written, so
    every writer must use this one format. A naive value is taken as UTC.
    """
    aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    return aware.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def _text(value: Any) -> str:
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return datetime_text(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float, Decimal, UUID)):
        return str(value)
    raise TypeError(f"cannot bind a {type(value).__name__} as a query parameter")


def _number(value: Any) -> str:
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("a non-finite number cannot be a query parameter")
    text = repr(value) if isinstance(value, float) else str(value)
    if not _NUMBER.match(text):
        raise ValueError(f"cannot bind a {type(value).__name__} as a number")
    return text


def _quoted(text: str) -> str:
    return f"'{text.translate(_ESCAPES)}'"


def text_literal(text: str) -> str:
    """``text`` as a SQL literal for ``POST /``, where it cannot be bound.

    Never double the quotes instead: that route also reads ``\\'`` as a quote,
    so a text with a backslash before a quote would end its own literal and run
    as SQL. ``/api/v1/query`` reads a backslash as itself under the standard
    dialect, so a text with one must not go there.
    """
    return _quoted(text)


def _unwrapped(ch_type: str) -> str:
    ch_type = ch_type.strip()
    for wrapper in ("Nullable(", "LowCardinality("):
        if ch_type.startswith(wrapper) and ch_type.endswith(")"):
            return _unwrapped(ch_type[len(wrapper) : -1])
    return ch_type


def _typed_literal(value: Any, ch_type: str) -> str:
    """SQL literal for a ``{name:Type}`` value."""
    if value is None:
        return "NULL"
    base = _unwrapped(ch_type)
    if base.startswith("Array(") and base.endswith(")"):
        if not isinstance(value, (list, tuple, set, frozenset)):
            raise TypeError(f"{ch_type} needs a list, not {type(value).__name__}")
        item_type = base[len("Array(") : -1]
        return "[" + ",".join(_typed_literal(item, item_type) for item in value) + "]"
    if base.startswith(("Map(", "Tuple(")):
        raise TypeError(f"{ch_type} cannot be a query parameter")
    if base == "Identifier":
        return identifier(_text(value))
    if _NUMERIC_TYPE.match(base):
        return _number(value)
    if base == "Bool":
        return "true" if _text(value).lower() in ("true", "1") else "false"
    return _quoted(_text(value))


def _url_text(value: Any, ch_type: str) -> str:
    """``param_<name>`` text: the literal, except that a top-level string has
    escapes but no quotes and NULL is ``\\N``."""
    if value is None:
        return "\\N"
    literal = _typed_literal(value, ch_type)
    return literal[1:-1] if literal.startswith("'") else literal


def _python_literal(value: Any) -> str:
    """SQL literal for a ``%(name)s`` value, by its Python type."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        return _number(value)
    if isinstance(value, tuple):
        return "(" + ",".join(_python_literal(item) for item in value) + ")"
    if isinstance(value, (list, set, frozenset)):
        return "[" + ",".join(_python_literal(item) for item in value) + "]"
    return _quoted(_text(value))


def bind_parameters(
    sql: str, params: Mapping[str, Any] | None, *, url_budget: int
) -> tuple[str, dict[str, str], bool]:
    """``(statement, url_params, inlined)`` for ``sql`` run with ``params``.

    ``url_budget`` is the most bytes ``url_params`` may take once encoded;
    ``inlined`` tells whether any value was written into the statement. A
    placeholder without a value raises ``ValueError``; a value without a
    placeholder is not sent.
    """
    values = params or {}
    types: dict[str, str] = {}
    python_style = False
    for match in _TOKEN.finditer(sql):
        name = match["typed"] or match["python"]
        if name is None:
            continue
        if name not in values:
            raise ValueError(f"missing query parameter {name!r}")
        if match["typed"]:
            types.setdefault(name, match["type"])
        else:
            python_style = True
    if not types and not python_style:
        return sql, {}, False

    url_params = {name: _url_text(values[name], kind) for name, kind in types.items()}
    costs = {
        name: len(quote(text, safe="")) + len(name) + len("&param_=")
        for name, text in url_params.items()
    }
    total = sum(costs.values())
    for name in sorted(costs, key=costs.__getitem__, reverse=True):
        if total <= url_budget:
            break
        total -= costs[name]
        del url_params[name]

    def replace(match: re.Match[str]) -> str:
        if (name := match["python"]) is not None:
            return _python_literal(values[name])
        if (name := match["typed"]) is not None:
            if name in url_params:
                return match[0]
            return _typed_literal(values[name], match["type"])
        return match[0].replace("%%", "%") if python_style else match[0]

    inlined = python_style or len(url_params) < len(types)
    return (_TOKEN.sub(replace, sql) if inlined else sql), url_params, inlined


__all__ = ["bind_parameters", "datetime_text", "identifier", "text_literal"]
