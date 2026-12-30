"""Deployment-wide usage counts read from TrajectDB's ``spans``.

These are deployment-wide aggregates (no project/workspace filter): the
self-hosted instance reports its total activity for the window.

Each function raises when TrajectDB cannot answer rather than returning 0, so
the caller (``collectors._safe_count``) records the metric as *unknown* (null)
instead of masking an outage as genuine zero usage.

``spans`` keeps one row per ``(trace_id, span_id)`` and hides deleted spans by
itself. Windows compare ``start_ns``, integer nanoseconds since the epoch, so
no server timezone is involved.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tracer.services.trajectdb.query_service import TrajectDbQueryService

_QUERY_TIMEOUT_MS = 15000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_WINDOW = "start_ns >= {start:Int64} AND start_ns < {end:Int64}"


def _window_params(window_start: datetime, window_end: datetime) -> dict[str, int]:
    """The window in nanoseconds since the epoch."""
    for moment in (window_start, window_end):
        if moment.tzinfo is None:
            # A naive bound has no defined instant; never guess the local zone.
            raise ValueError("telemetry count windows must be timezone-aware")
    return {
        "start": (window_start - _EPOCH) // timedelta(microseconds=1) * 1000,
        "end": (window_end - _EPOCH) // timedelta(microseconds=1) * 1000,
    }


def _scalar(query: str, params: dict) -> int:
    """Run a single-cell aggregate query and return it as an int."""
    result = TrajectDbQueryService().execute(
        query, params, timeout_ms=_QUERY_TIMEOUT_MS
    )
    return int(result.scalar(0))


def count_spans(window_start: datetime, window_end: datetime) -> int:
    """Total non-deleted spans that started in the window."""
    return _scalar(
        f"SELECT count() FROM spans WHERE {_WINDOW}",
        _window_params(window_start, window_end),
    )


def count_traces(window_start: datetime, window_end: datetime) -> int:
    """Distinct traces (by ``trace_id``) with a span that started in the window."""
    return _scalar(
        f"SELECT uniqExact(trace_id) FROM spans WHERE {_WINDOW}",
        _window_params(window_start, window_end),
    )


def ingesting_project_ids(
    window_start: datetime,
    window_end: datetime,
) -> list[str]:
    """Project IDs that ingested at least one span in the window.

    Used to derive active users from real ingest activity (SDK-only users
    who never touch the UI), not just app-entity creators.
    """
    result = TrajectDbQueryService().execute(
        f"SELECT DISTINCT project_id FROM spans WHERE {_WINDOW}",
        _window_params(window_start, window_end),
        timeout_ms=_QUERY_TIMEOUT_MS,
    )
    return [str(project_id) for (project_id,) in result.rows if project_id]
