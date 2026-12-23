from tfc.temporal import temporal_activity

# What is left of a delete that ClickHouse could not answer for is recorded
# nowhere but in its queued retry, so the retry outlasts a long outage: about
# ten hours, one try every five minutes after the first few (inside the 13
# hours a job's workflow may run). A try costs a failed read or two.
_OUTLAST_CLICKHOUSE = 120


@temporal_activity(max_retries=5, retry_delay=60, time_limit=300, queue="tasks_s")
def retire_ch_only_dependents_task(
    project_id: str,
    trace_ids: list[str],
    cutoff: str | None = None,
    span_ids: list[str] | None = None,
):
    """Finish the cascade of a public trace delete that failed after the
    tombstones and the audit entry were written. The cascade is idempotent; a
    failure raises so the activity is retried. ``cutoff`` is the deletion time
    (ISO 8601): eval results, scores, annotations and comments created after
    it belong to a trace that was sent again, and an Ask run or report made
    after it, finished or not, never read the deleted spans, so none of these
    are retired; the results of an Ask run made before it that has ended are,
    whenever they were stored. ``span_ids`` are the deleted traces' spans, for
    the scores kept on a span.

    Removing what is found by trace id also fences the project's reads, which
    ends the reports and Topics batches being read just then. Once that has
    committed this is not run again: ``retire_ch_only_session_copies_task``
    finishes the rest. Only when that can't be started either does this raise
    all the same."""
    from datetime import datetime

    from tracer.models.project import Project
    from tracer.services.trace_delete import _retire_ch_only_dependents

    project = Project.no_workspace_objects.filter(id=project_id).first()
    if project is None:
        return
    _retire_ch_only_dependents(
        project,
        list(trace_ids),
        cutoff=datetime.fromisoformat(cutoff) if cutoff else None,
        span_ids=span_ids or (),
    )


@temporal_activity(
    max_retries=_OUTLAST_CLICKHOUSE, retry_delay=60, time_limit=300, queue="tasks_s"
)
def retire_ch_only_session_copies_task(
    project_id: str, trace_ids: list[str], cutoff: str, fenced_at: str
):
    """Finish the cascade of a public trace delete that ClickHouse did not
    answer: mark the traces' own rows there, and remove what was read from the
    sessions they were in, under every id those were merged with. A failure
    raises so the activity is retried, and a repeat finds nothing left. It
    fences nothing, so whatever was begun since the delete goes on. A trace
    sent again, an Ask run or a report made since ``cutoff`` (the deletion
    time) and a Topics reading begun since ``fenced_at`` (ISO 8601 both) are
    kept."""
    from datetime import datetime

    from tracer.models.project import Project
    from tracer.services.trace_delete import finish_ch_traces

    if not Project.no_workspace_objects.filter(id=project_id).exists():
        return
    finish_ch_traces(
        project_id,
        list(trace_ids),
        cutoff=datetime.fromisoformat(cutoff),
        fenced_at=datetime.fromisoformat(fenced_at),
    )


@temporal_activity(
    max_retries=_OUTLAST_CLICKHOUSE, retry_delay=60, time_limit=300, queue="tasks_s"
)
def retire_merged_session_copies_task(
    project_id: str, session_ids: list[str], cutoff: str, whole: bool = False
):
    """Finish a Postgres trace or session delete that could not ask ClickHouse
    which ids its sessions were merged with: remove what was read from them
    under those ids. A failure raises so the activity is retried, and a
    repeat finds nothing left. ``cutoff`` (ISO 8601) is when the delete, and
    its fence, committed: an Ask run, a report or a Topics reading made since
    is kept."""
    from datetime import datetime

    from tracer.models.project import Project
    from tracer.services.analysis_retention import (
        equivalent_session_ids,
        retire_session_copies,
    )

    if not Project.no_workspace_objects.filter(id=project_id).exists():
        return
    committed_at = datetime.fromisoformat(cutoff)
    retire_session_copies(
        project_id=project_id,
        session_ids=equivalent_session_ids(session_ids),
        whole=whole,
        cutoff=committed_at,
        fenced_at=committed_at,
    )
