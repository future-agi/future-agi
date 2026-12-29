"""Shared session-ID filter helpers for the session query builders.

Both the session list (``SessionListQueryBuilder``) and the session
time-series (``SessionTimeSeriesQueryBuilder``) translate a frontend
``session``/``session_id``/``trace_session_id`` filter into the same
``trace_session_id {IN|NOT IN} (...)`` predicate. The only difference is
the column expression each binds against:

- the list builder applies it in the OUTER ``WHERE`` of its remap-resolved
  subquery, where the column is already projected as ``trace_session_id``;
- the time-series builder applies it inline, so it passes the full
  ``resolved_id_expr(...)`` expression.

Keeping the translation in one place avoids the two copies drifting on
operator/null/empty-value handling.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from tracer.utils.filter_operators import normalize_col_type

# Frontend column aliases that target the session identity.
SESSION_ID_FILTER_COLS = frozenset({"session", "session_id", "trace_session_id"})
# A topic of Insights › Topics as one filter (``topics.observe_filter``): its
# value is the topic, and the read that draws it puts the topic's units in its
# place. A chart's filters are kept with its snapshot and sent to a worker,
# where a list of ids has no room.
TOPIC_FILTER_COL = "insights_topic"

_NEGATED_OPS = ("not_equals", "not_in")
_NATIVE_SESSION_COL_TYPES = frozenset({"", "NORMAL", "SYSTEM_METRIC"})
_CANONICAL_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def is_native_session_id_filter(item: dict[str, Any]) -> bool:
    """Return True when ``item`` targets the native UUID session column."""
    if not isinstance(item, dict):
        return False
    col_id = item.get("column_id") or item.get("columnId")
    if col_id not in SESSION_ID_FILTER_COLS:
        return False
    config = item.get("filter_config") or item.get("filterConfig") or {}
    if not isinstance(config, dict):
        return False
    col_type = normalize_col_type(config.get("col_type") or config.get("colType"))
    return col_type.upper() in _NATIVE_SESSION_COL_TYPES


def parse_session_id_uuid(value: Any) -> str:
    """Return a canonical lowercase UUID string or raise on invalid input."""
    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        UnsupportedFilterShapeError,
    )

    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, str):
        candidate = value.strip()
        if _CANONICAL_UUID_RE.fullmatch(candidate):
            return str(uuid.UUID(candidate))
    raise UnsupportedFilterShapeError("Session ID filter values must be valid UUIDs.")


def build_session_id_filter_clause(
    filters: list[dict],
    params: dict[str, Any],
    *,
    session_col: str,
    param_prefix: str,
) -> str:
    """Build a ``session_col {IN|NOT IN} (...)`` predicate from filters.

    Iterates ``filters`` for any native session-identity column and emits an
    ``AND``-joined clause, binding canonical UUID tuples into ``params``.
    Non-UUID values raise ``UnsupportedFilterShapeError``.
    ``is_null``/``is_not_null`` and empty value lists degrade to the
    constant ``0 = 1`` / ``1 = 1`` that matches the operator's intent.

    Args:
        filters: frontend filter dicts.
        params: query param dict, mutated in place with bound tuples.
        session_col: SQL expression the predicate binds against
            (a bare column or a resolved-id expression).
        param_prefix: unique prefix for generated placeholder names so two
            builders sharing a param dict never collide.
    """
    clauses: list[str] = []
    counter = 0

    for item in filters:
        if not is_native_session_id_filter(item):
            continue

        config = item.get("filter_config") or item.get("filterConfig") or {}
        filter_op = config.get("filter_op") or config.get("filterOp")

        if filter_op in ("is_null", "is_not_null"):
            clauses.append("0 = 1" if filter_op == "is_null" else "1 = 1")
            continue

        raw_value = config.get("filter_value", config.get("filterValue"))
        raw_values = raw_value if isinstance(raw_value, list) else [raw_value]
        values = [
            parse_session_id_uuid(value)
            for value in raw_values
            if value is not None and value != ""
        ]

        if not values:
            clauses.append("1 = 1" if filter_op in _NEGATED_OPS else "0 = 1")
            continue

        counter += 1
        param_name = f"{param_prefix}{counter}"
        params[param_name] = tuple(values)
        operator = "NOT IN" if filter_op in _NEGATED_OPS else "IN"
        clauses.append(f"{session_col} {operator} %({param_name})s")

    return " AND ".join(clauses)


__all__ = [
    "SESSION_ID_FILTER_COLS",
    "TOPIC_FILTER_COL",
    "build_session_id_filter_clause",
    "is_native_session_id_filter",
    "parse_session_id_uuid",
]
