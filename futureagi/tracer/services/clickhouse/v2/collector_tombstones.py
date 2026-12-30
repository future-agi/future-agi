"""Old names of ``tracer.services.trajectdb.writers.deletes`` for callers not
moved yet. Nothing here reads or writes ClickHouse."""

from tracer.services.trajectdb.writers import deletes
from tracer.services.trajectdb.writers.deletes import (
    every_span_deleted,
    span_counts,
)

_READ_TIMEOUT_MS = deletes.READ_TIMEOUT_MS
# Used by ``session_graph`` in its own ClickHouse statement.
_LIVE_IDENTITY = "project_id, observation_type, service_name, start_time, trace_id, id"


def clickhouse_reads_enabled() -> bool:
    """Always: TrajectDB has no switch."""
    return True


def live_span_counts(
    project_id, trace_ids, *, server_execution_cap_ms: int | None = None
) -> dict[str, int]:
    return deletes.live_span_counts(
        project_id, trace_ids, timeout_ms=server_execution_cap_ms or _READ_TIMEOUT_MS
    )


def deleted_trace_ids(
    project_id, trace_ids, *, observation_type: str = "", service_name: str = ""
) -> set[str]:
    """``observation_type`` and ``service_name`` narrowed a ClickHouse scan; the
    ``deleted_traces`` lookup is by id."""
    return deletes.deleted_trace_ids(project_id, trace_ids)


__all__ = [
    "clickhouse_reads_enabled",
    "deleted_trace_ids",
    "every_span_deleted",
    "live_span_counts",
    "span_counts",
]
