"""Constants-only ClickHouse SQL expressions for `environment` and `release`.

Kept free of sibling/package imports so both legacy (`query_builders/dashboard.py`)
and v2 (`v2/query_builders/filters.py`) modules can share these expressions
without introducing an import cycle.
"""

from __future__ import annotations

from typing import Final

# Match Python's str.strip() ASCII whitespace characters on ClickHouse reads:
# space, tab, newline, carriage return, vertical tab, and form feed.
_WHITESPACE_TRIM_SQL: Final[str] = r"' \t\n\r\v\f'"

_ENVIRONMENT_KEYS: Final[tuple[str, ...]] = (
    "langfuse.environment",
    "deployment.environment.name",
    "deployment.environment",
    "environment",
)

_RELEASE_KEYS: Final[tuple[str, ...]] = (
    "langfuse.release",
    "release",
    "service.version",
)

# ClickHouse's JSON column infers date/timestamp strings as Date, Date32,
# DateTime, or DateTime64(9) subcolumns. Reading only String and these typed
# date/datetime subcolumns keeps numbers and booleans unread.
_RESOURCE_DATE_SUBCOLUMN_TYPES: Final[tuple[str, ...]] = (
    "Date",
    "Date32",
    "DateTime",
    "`DateTime64(9)`",
)


def _resource_attr_path(key: str) -> str:
    return f"`{key}`" if "." in key else key


def _build_from_attrs_sql(keys: tuple[str, ...], default_sql: str) -> str:
    arms: list[str] = []
    for key in keys:
        trimmed = f"trimBoth(attrs_string['{key}'], {_WHITESPACE_TRIM_SQL})"
        arms.append(
            f"mapContains(attrs_string, '{key}') AND ({trimmed} != ''), {trimmed}"
        )
    for key in keys:
        path = _resource_attr_path(key)
        trimmed_str = (
            f"trimBoth(ifNull(resource_attrs.{path}.:String, ''), "
            f"{_WHITESPACE_TRIM_SQL})"
        )
        arms.append(f"{trimmed_str} != '', {trimmed_str}")
        for ch_type in _RESOURCE_DATE_SUBCOLUMN_TYPES:
            date_text = f"ifNull(toString(resource_attrs.{path}.:{ch_type}), '')"
            arms.append(f"{date_text} != '', {date_text}")
    return f"multiIf({', '.join(arms)}, {default_sql})"


# What the read fallback computes from the span and resource OTEL attributes
# (the first non-blank value wins, trimmed with the same ASCII whitespace as
# span writers, span keys first). Keeps 039 key order and precedence while
# extending 039's single-space trim and :Date arm with full ASCII whitespace
# trimming and typed Date32/DateTime/DateTime64(9) resource subcolumns.
ENVIRONMENT_FROM_ATTRS_SQL: Final[str] = _build_from_attrs_sql(
    _ENVIRONMENT_KEYS, "'default'"
)

RELEASE_FROM_ATTRS_SQL: Final[str] = _build_from_attrs_sql(_RELEASE_KEYS, "''")

# The read expressions. A row stored before 039 (or written by a pod or
# collector that still sent the 028 constants) holds 'default' / '' in the
# column even when its attributes name a value: parts merged under 028 keep
# the constant, and 039 changes only the DEFAULT. Those rows fall back to the
# attributes, so every reader sees the same value 039 computes for new rows.
_TRIMMED_ENVIRONMENT_COL_SQL: Final[str] = (
    f"trimBoth(toString(environment), {_WHITESPACE_TRIM_SQL})"
)
_TRIMMED_RELEASE_COL_SQL: Final[str] = (
    f"trimBoth(toString(release), {_WHITESPACE_TRIM_SQL})"
)

ENVIRONMENT_READ_SQL: Final[str] = (
    f"if({_TRIMMED_ENVIRONMENT_COL_SQL} NOT IN ('', 'default'), "
    f"{_TRIMMED_ENVIRONMENT_COL_SQL}, "
    f"{ENVIRONMENT_FROM_ATTRS_SQL})"
)

RELEASE_READ_SQL: Final[str] = (
    f"if({_TRIMMED_RELEASE_COL_SQL} != '', "
    f"{_TRIMMED_RELEASE_COL_SQL}, "
    f"{RELEASE_FROM_ATTRS_SQL})"
)

__all__ = [
    "ENVIRONMENT_FROM_ATTRS_SQL",
    "ENVIRONMENT_READ_SQL",
    "RELEASE_FROM_ATTRS_SQL",
    "RELEASE_READ_SQL",
]
