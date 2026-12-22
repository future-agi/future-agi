from tfc.temporal import temporal_activity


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
    it belong to a trace that was sent again, and a finished Ask run or report
    made after it never read the deleted spans, so none of these are retired.
    Topics' reading of a session the traces were in is, whenever it was
    stored; the session is read again with its next activity. ``span_ids``
    are the deleted traces' spans, for the scores kept on a span."""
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
