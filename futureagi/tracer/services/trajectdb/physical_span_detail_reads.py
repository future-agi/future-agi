"""One span as a list row pointed at it, or an explicit refusal.

A list row names a span by its project, trace, type, service and hour, and says
which version it showed. The span is served only while that is still true:
nothing is looked up by the bare id, which another trace can hold too.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import (
    SPAN_FIELDS,
    SpanReadScope,
    TrajectDbSpanReader,
)
from tracer.services.trajectdb.trace_detail_reads import (
    TRACE_DETAIL_DEADLINE_MS,
    DetailReader,
    TraceDetailReadUnavailable,
    detail_row,
)


class PhysicalSpanDetailError(RuntimeError):
    """``code`` is ``span_reference_not_found``, ``span_reference_changed`` or
    ``span_reference_unavailable``."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def read_physical_span_detail(
    *,
    analytics: TrajectDbQueryService | None = None,
    span_id: str,
    reference: Mapping[str, Any],
    authorized_project_id: Any,
) -> dict[str, Any]:
    """The span ``reference`` names, with its edited tags. ``reference`` was
    validated by the caller."""
    project_id = str(reference["project_id"])
    if project_id != str(authorized_project_id):
        raise PhysicalSpanDetailError("span_reference_not_found")
    reader: TrajectDbSpanReader = DetailReader(analytics, TRACE_DETAIL_DEADLINE_MS)
    params: dict[str, Any] = {
        "span_id": str(span_id),
        "trace_id": str(reference["trace_id"]),
    }
    where = SpanReadScope.of(project_id=project_id).where(params)
    try:
        rows = reader.rows(
            [*SPAN_FIELDS, "service_name", "version_ns"],
            [*where, "trace_id = {trace_id:String}", "span_id = {span_id:String}"],
            params,
        )
        if not rows:
            raise PhysicalSpanDetailError("span_reference_not_found")
        row = reader.with_saved_tags(rows[:1])[0]
    except TraceDetailReadUnavailable as error:
        raise PhysicalSpanDetailError("span_reference_unavailable") from error
    start_hour = row["start_time"].replace(minute=0, second=0, microsecond=0)
    stored = (
        row["observation_type"],
        row["service_name"],
        start_hour,
        row["start_time"],
        str(row["version_ns"]),
    )
    shown = (
        reference["observation_type"],
        reference["service_name"],
        _utc(reference["start_hour"]),
        _utc(reference["expected_start_time"]),
        str(reference["expected_version"]),
    )
    if stored != shown:
        raise PhysicalSpanDetailError("span_reference_changed")
    return {
        **detail_row(row),
        "service_name": row["service_name"],
        "start_hour": start_hour,
        "_version": str(row["version_ns"]),
        "is_deleted": 0,
        "resource_attrs": row["resource_attrs"],
    }


__all__ = ["PhysicalSpanDetailError", "read_physical_span_detail"]
