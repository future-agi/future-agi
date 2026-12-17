"""Tolerant ClickHouse read guard for optional/additive tables such as ``saved_tags``.

During rolling upgrades or distributed deployments where ClickHouse schema
bootstrap has not yet created an additive table (e.g. ``saved_tags`` from
041_saved_tags.sql), Observe readers must degrade cleanly to ingested tags
instead of failing closed with ClickHouse UNKNOWN_TABLE (error code 60).
Non-60 errors (auth failures, timeouts, syntax errors) are never swallowed.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

import structlog

logger = structlog.get_logger(__name__)

T = TypeVar("T")

_UNKNOWN_TABLE_RE = re.compile(
    r"(?:\bCode:\s*60\b|\bUNKNOWN_TABLE\b|Table\s+[^\s]+\s+does\s+not\s+exist)",
    re.IGNORECASE,
)

_CACHE_LOCK = threading.Lock()
_TABLE_EXISTS_CACHE: dict[tuple[str, str], tuple[bool, float]] = {}
_LOGGED_ONCE: set[str] = set()


def is_clickhouse_unknown_table_error(exc: BaseException) -> bool:
    """Return True only for ClickHouse UNKNOWN_TABLE (error code 60)."""
    code = getattr(exc, "code", None)
    if code == 60:
        return True
    return bool(_UNKNOWN_TABLE_RE.search(str(exc)))


def clear_saved_tags_table_cache() -> None:
    """Reset the process-local existence cache and once-only warning latch."""
    with _CACHE_LOCK:
        _TABLE_EXISTS_CACHE.clear()
        _LOGGED_ONCE.clear()


def saved_tags_table_exists(
    client: Any,
    *,
    database: str | None = None,
    table: str = "saved_tags",
    ttl_seconds: float = 60.0,
) -> bool:
    """Return whether ``table`` exists in ClickHouse, cached for ``ttl_seconds``.

    Uses a lightweight ``system.tables`` probe parameterized on database and
    table name so trace-list and filter builders can omit optional JOINs/CTEs
    when the additive table has not been bootstrapped yet.
    """
    db_name = database or getattr(client, "database", None) or "default"
    cache_key = (str(db_name), str(table))
    now = time.monotonic()

    with _CACHE_LOCK:
        cached = _TABLE_EXISTS_CACHE.get(cache_key)
        if cached is not None and (now - cached[1]) < ttl_seconds:
            return cached[0]

    exists = _probe_table_exists(client, db_name=str(db_name), table=str(table))
    with _CACHE_LOCK:
        _TABLE_EXISTS_CACHE[cache_key] = (exists, time.monotonic())
    return exists


def _probe_table_exists(client: Any, *, db_name: str, table: str) -> bool:
    query = (
        "SELECT count() FROM system.tables "
        "WHERE database = {db:String} AND name = {tbl:String}"
    )
    params = {"db": db_name, "tbl": table}
    result = client.query(query, parameters=params)
    rows = getattr(result, "result_rows", None)
    if rows is None:
        rows = list(result)
    if not rows:
        return False
    return int(rows[0][0]) > 0


def read_saved_tags_tolerant(
    query_fn: Callable[[], T],
    *,
    default: T,
    log_once_key: str = "saved_tags",
) -> T:
    """Execute ``query_fn`` and fall back to ``default`` on UNKNOWN_TABLE (code 60).

    Logs a single warning per process for ``log_once_key``; all non-60 errors
    propagate unchanged so real outages are never masked.
    """
    try:
        return query_fn()
    except Exception as exc:
        if not is_clickhouse_unknown_table_error(exc):
            raise
        with _CACHE_LOCK:
            should_log = log_once_key not in _LOGGED_ONCE
            if should_log:
                _LOGGED_ONCE.add(log_once_key)
        if should_log:
            logger.warning(
                "clickhouse_optional_table_missing",
                table=log_once_key,
                detail="Falling back to ingested tags until ClickHouse schema bootstrap creates the table.",
            )
        return default
