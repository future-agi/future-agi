from django.utils import timezone

from tfc.temporal import temporal_activity

# Over two hours of attempts (the wait between them grows to five minutes).
# No schedule queues these jobs again, so a TrajectDB outage, or an upgrade
# that leaves an older worker running, must not use all the attempts up while
# deleted data is still on screen, or stored data is not on it yet.
_MAX_RETRIES = 30


@temporal_activity(
    max_retries=_MAX_RETRIES, retry_delay=60, time_limit=3600, queue="tasks_s"
)
def store_spans_task(span_ids: list[str], moved: list[list[str]] | None = None):
    """Send these spans to TrajectDB from Postgres, after the write that
    followed their commit failed (``writers.spans.store_spans``). ``moved``
    are old ``[project, trace, span]`` ids to erase. A failure raises, so the
    activity is retried; a repeat changes nothing."""
    from tracer.services.trajectdb.writers import spans

    return spans.resend_spans(span_ids, moved or [])


@temporal_activity(
    max_retries=_MAX_RETRIES, retry_delay=60, time_limit=3600, queue="tasks_s"
)
def store_traces_task(trace_ids: list[str]):
    """``store_spans_task`` for the traces' own fields
    (``writers.traces.store_traces``)."""
    from tracer.services.trajectdb.writers import traces

    return traces.write_stored_traces(trace_ids)


@temporal_activity(
    max_retries=_MAX_RETRIES, retry_delay=60, time_limit=3600, queue="tasks_s"
)
def tombstone_trace_spans_task(project_id: str, trace_ids: list[str]):
    """Erase these soft-deleted Postgres traces from TrajectDB.

    Queued after commit by ``writers.deletes.delete_traces_on_commit``, which
    reads and writes nothing itself. A failure raises, so the activity is
    retried; a repeat goes on with what is left. The traces' own rows go
    first: a retry finds the spans by their ids whatever was done before.
    """
    from tracer.services.trajectdb.writers import deletes

    deletes.retire_trace_rows(project_id, trace_ids)
    deletes.delete_traces(project_id, trace_ids)


@temporal_activity(
    max_retries=_MAX_RETRIES, retry_delay=60, time_limit=3600, queue="tasks_s"
)
def tombstone_session_spans_task(project_id: str, session_ids: list[str]):
    """Erase the traces of deleted sessions from TrajectDB.

    Queued after commit by ``writers.deletes.delete_sessions_on_commit`` (the
    delete of a session without a Postgres row). Which traces they are is read
    here, not on the request. A failure raises, so the activity is retried; a
    repeat goes on with the traces that are left.

    The scores kept on a span of theirs, with no trace, go before the spans:
    afterwards nothing says which spans those were. The eval results stored on
    the sessions and on the traces are left to a job of their own
    (``retire_session_results_task``), also when no span was left to erase,
    which reads the traces back from ``deleted_traces``. Only when that job
    can't be started does this raise all the same.
    """
    from tracer.services.trace_delete import retire_span_scores_of_sessions
    from tracer.services.trajectdb.writers import deletes
    from tracer.tasks.trace_delete_cascade import retire_session_results_task

    retire_span_scores_of_sessions(project_id, session_ids)
    erased = deletes.delete_sessions(project_id, session_ids)
    retire_session_results_task.delay(
        project_id, list(session_ids), timezone.now().isoformat()
    )
    return erased
