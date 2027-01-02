"""The scheduled work on deleted projects."""

from __future__ import annotations

from tfc.temporal.drop_in import temporal_activity

__all__ = ["retire_deleted_projects"]

# One pass's own time, under the schedule's minute so that the next pass is
# not skipped. The activity's limit leaves room for the batch that starts at
# the end of it. The longest is a page of spans: one read of its rows, one of
# whose they are, capped at a minute each, and a write.
PASS_SECONDS = 40


# No retry: a pass that stops leaves its project due, and a later one goes on.
@temporal_activity(time_limit=300, max_retries=0, queue="tasks_xl")
def retire_deleted_projects() -> dict[str, int]:
    """Marks the traces, spans, evaluations and scores of deleted projects as
    deleted (``tracer.services.project_retirement.run_due``)."""
    from tracer.services import project_retirement

    return project_retirement.run_due(PASS_SECONDS)
