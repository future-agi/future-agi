"""Shared CSV cell helpers for simulation exports."""

from decimal import Decimal
from typing import Any

CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def prepare_csv_cell(value: Any) -> Any:
    """Keep numbers numeric before CSV serialization and stringify other objects."""
    if value is None:
        return ""
    if isinstance(value, int | float | Decimal) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value
    return str(value)


def escape_csv_cell(value: Any) -> Any:
    """Prefix string cells that spreadsheets interpret as formulas.

    Non-string values (including negative numbers such as ``-0.5``) are
    returned unchanged so numeric scores stay numeric.
    """
    if value is None:
        return ""
    if isinstance(value, str) and value.startswith(CSV_FORMULA_PREFIXES):
        return f"'{value}"
    return value
