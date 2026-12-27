"""Reads of ``environment`` and ``release`` while ``spans`` has no such columns.

028_environment_release.sql adds the two columns. Where the ClickHouse files
are applied by hand, the app can run against a table that does not have them
yet. Both values come from the spans' own attributes, so until then every read
takes them from there: the read expressions of ``env_release_sql`` give the
same value for a column that holds nothing.

The check is one read of ``system.columns``, and only a statement that names a
column asks for it. Found columns are remembered for the life of the process
(nothing drops them); a missing one is looked at again after
``RECHECK_SECONDS``, so no restart is needed once 028 is applied. A lookup that
fails is tried again after ``RETRY_SECONDS``, so the reads of one request do not
each wait for it.
"""

from __future__ import annotations

import re
import time
from typing import Any

import structlog

from tracer.services.clickhouse.application_read_policy import (
    application_read_context,
)

logger = structlog.get_logger(__name__)

ENVIRONMENT_RELEASE_COLUMNS = ("environment", "release")
RECHECK_SECONDS = 60.0
RETRY_SECONDS = 10.0
PROBE_TIMEOUT_MS = 5_000

_PROBE_SQL = (
    "SELECT countIf(name IN %(columns)s), count() FROM system.columns "
    "WHERE database = currentDatabase() AND table = 'spans'"
)
# How every read expression names a stored column, plain or behind an alias.
_STORED_COLUMN_RE = re.compile(
    r"\btoString\((?:[A-Za-z_][A-Za-z0-9_]*\.)?(?:"
    + "|".join(ENVIRONMENT_RELEASE_COLUMNS)
    + r")\)"
)

# Per process, by endpoint: (answer, monotonic time it holds until).
_answers: dict[tuple[Any, Any, Any], tuple[bool, float]] = {}
_monotonic = time.monotonic


def clear_environment_release_columns_cache() -> None:
    """Forget every answer; for tests and configuration reloads."""
    _answers.clear()


def environment_release_columns_exist(client: Any | None = None) -> bool:
    """Whether ``spans`` stores both columns on ``client``'s database (the
    direct-write one without a client).

    False only when the table is visible and lacks a column. A role sees only
    the columns it may read, so no row at all says nothing about the table: a
    lookup without an answer keeps the ordinary SQL. One that fails keeps the
    last answer, or the ordinary SQL when there is none.
    """
    if client is None:
        from tracer.services.clickhouse.v2.query_service import get_v2_query_client

        client = get_v2_query_client()
    key = (
        getattr(client, "host", None),
        getattr(client, "port", None),
        getattr(client, "database", None),
    )
    known = _answers.get(key)
    if known is not None and _monotonic() < known[1]:
        return known[0]
    try:
        # The application read policy sends no time limit; this one has its own.
        with application_read_context(False):
            rows = client.execute_read_with_progress(
                _PROBE_SQL,
                {"columns": ENVIRONMENT_RELEASE_COLUMNS},
                timeout_ms=PROBE_TIMEOUT_MS,
                settings={"max_threads": 1},
            )[0]
        found, visible = (int(value) for value in rows[0])
    except Exception as exc:  # noqa: BLE001 - a failed lookup keeps the last answer
        logger.warning(
            "environment_release_columns_probe_failed", error_type=type(exc).__name__
        )
        # Read again: another request may have got its answer in the meantime.
        exist, until = _answers.get(key, (True, 0.0))
        _answers[key] = (exist, max(until, _monotonic() + RETRY_SECONDS))
        return exist
    if found == len(ENVIRONMENT_RELEASE_COLUMNS):
        _answers[key] = (True, float("inf"))
        return True
    exist = visible == 0
    if not exist:
        logger.warning("environment_release_columns_missing", database=key[2])
    _answers[key] = (exist, _monotonic() + RECHECK_SECONDS)
    return exist


def read_environment_release_from_attributes(sql: str, client: Any) -> str:
    """``sql`` as it can run on ``client``'s ``spans``.

    While the table lacks the columns, each stored value a read expression
    names becomes an empty one, and the expression goes on to the attributes.
    Any other statement comes back unchanged, without a lookup.
    """
    if _STORED_COLUMN_RE.search(sql) is None or environment_release_columns_exist(
        client
    ):
        return sql
    return _STORED_COLUMN_RE.sub("toString('')", sql)


__all__ = [
    "ENVIRONMENT_RELEASE_COLUMNS",
    "clear_environment_release_columns_cache",
    "environment_release_columns_exist",
    "read_environment_release_from_attributes",
]
