"""Shared helpers for CSV export cell preparation and formula-prefix escaping."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from tfc.services.csv_export import is_plain_csv_text

CSV_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")


def prepare_csv_cell(value: Any) -> Any:
    """Normalise a dynamic CSV cell while preserving numeric types.

    ``None`` maps to ``""``. Non-boolean numeric values (``int``, ``float``,
    ``Decimal``) are returned unchanged so negative scores such as ``-0.5``
    stay numeric and are not prefixed with a leading apostrophe by
    :func:`escape_csv_cell`. All other values are converted with ``str()``.
    """
    if value is None:
        return ""
    if not isinstance(value, bool) and isinstance(value, int | float | Decimal):
        return value
    return str(value)


def escape_csv_cell(value: Any) -> Any:
    """Prefix spreadsheet formula-starting strings with a leading apostrophe."""
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(CSV_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def escape_csv_cell_unless_plain(value: Any) -> Any:
    """:func:`escape_csv_cell`, with a number, a phone number, an ``@`` name and
    a ``- `` list item left as they are."""
    if isinstance(value, str) and is_plain_csv_text(value):
        return value
    return escape_csv_cell(value)
