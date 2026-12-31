"""What the Observe lists show for a set of filters, on the test's TrajectDB.

Seed the spans with ``_tdb_seed`` and name the ones the filter should leave::

    assert listed_spans(project, [leaf], start=AT, end=AT + HOUR) == {"matching"}
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    ObserveTraceViewListBuilder,
    SpanViewListBuilder,
)


def _window(start: datetime, end: datetime) -> dict[str, Any]:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }


def _listed(
    builder: Any,
    key: str,
    project_id: Any,
    filters: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    options: dict[str, Any],
) -> set[str]:
    sql, params = builder(
        project_id=str(project_id),
        filters=[_window(start, end), *filters],
        **options,
    ).build()
    return {str(row[key]) for row in get_trajectdb_client().query(sql, params).as_dicts()}


def listed_spans(
    project_id: Any,
    filters: list[dict[str, Any]],
    *,
    start: datetime,
    end: datetime,
    **options: Any,
) -> set[str]:
    """The ids of the spans on the first page of the span list."""
    return _listed(
        SpanViewListBuilder, "span_id", project_id, filters, start, end, options
    )


def listed_traces(
    project_id: Any,
    filters: list[dict[str, Any]],
    *,
    start: datetime,
    end: datetime,
    **options: Any,
) -> set[str]:
    """The ids of the traces on the first page of the trace list."""
    return _listed(
        ObserveTraceViewListBuilder, "trace_id", project_id, filters, start, end, options
    )
