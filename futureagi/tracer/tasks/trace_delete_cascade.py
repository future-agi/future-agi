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


@temporal_activity(max_retries=5, retry_delay=60, time_limit=300, queue="tasks_s")
def retire_merged_session_copies_task(
    project_id: str, session_ids: list[str], cutoff: str, whole: bool = False
):
    """Finish a Postgres trace or session delete that could not ask ClickHouse
    which ids its sessions were merged with: remove what was read from them
    under those ids. A failure raises so the activity is retried, and a
    repeat finds nothing left. ``cutoff`` (ISO 8601) is when the delete
    committed: an Ask run or report made since is kept."""
    from datetime import datetime

    from tracer.models.project import Project
    from tracer.services.analysis_retention import (
        equivalent_session_ids,
        retire_session_copies,
    )

    if not Project.no_workspace_objects.filter(id=project_id).exists():
        return
    retire_session_copies(
        project_id=project_id,
        session_ids=equivalent_session_ids(session_ids),
        whole=whole,
        cutoff=datetime.fromisoformat(cutoff),
    )
