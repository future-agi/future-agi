"""Old names of ``tracer.services.trajectdb.writers`` for callers not moved yet.

Nothing here writes to ClickHouse. Goes with its last caller: the views
``observation_span``, ``project_version``, ``trace`` and ``trace_session``.
"""

from tracer.services.trajectdb.writers.deletes import (
    delete_sessions_on_commit as retire_session_spans_on_commit,
)
from tracer.services.trajectdb.writers.deletes import (
    delete_traces_on_commit as retire_trace_spans_on_commit,
)
from tracer.services.trajectdb.writers.spans import (
    store_stored_spans_on_commit,
)
from tracer.services.trajectdb.writers.spans import (
    stored_spans as stored_span_rows,
)


def span_dual_write_enabled() -> bool:
    """Always: the write to TrajectDB is the primary one and has no switch."""
    return True


def mirror_stored_spans_on_commit(span_ids, *, previous_spans=()) -> None:
    store_stored_spans_on_commit(span_ids, previous=previous_spans)


__all__ = [
    "mirror_stored_spans_on_commit",
    "retire_session_spans_on_commit",
    "retire_trace_spans_on_commit",
    "span_dual_write_enabled",
    "stored_span_rows",
]
