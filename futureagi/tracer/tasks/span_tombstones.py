from django.utils import timezone

from tfc.temporal import temporal_activity

# Over two hours of attempts (the wait between them grows to five minutes).
# No schedule queues these jobs again, so a ClickHouse outage, or an upgrade
# that leaves an older worker running, must not use all the attempts up while
# the deleted data is still on screen.
_MAX_RETRIES = 30


@temporal_activity(
    max_retries=_MAX_RETRIES, retry_delay=60, time_limit=3600, queue="tasks_s"
)
def tombstone_trace_spans_task(project_id: str, trace_ids: list[str]):
    """Tombstone every live ClickHouse span of these soft-deleted PG traces.

    Queued after commit by ``span_writer.retire_trace_spans_on_commit``, which
    reads and writes nothing in ClickHouse itself: this task writes every
    tombstone. A failure raises, so the activity is retried; a retry is
    idempotent (see ``span_writer.tombstone_trace_spans``).
    """
    from tracer.services.clickhouse.v2 import span_writer

    span_writer.tombstone_trace_spans(project_id, trace_ids)


@temporal_activity(
    max_retries=_MAX_RETRIES, retry_delay=60, time_limit=3600, queue="tasks_s"
)
def tombstone_session_spans_task(project_id: str, session_ids: list[str]):
    """Tombstone every live ClickHouse span of the traces in deleted sessions.

    Queued after commit by ``span_writer.retire_session_spans_on_commit``
    (the CH-only session delete). The session's membership is read here, in
    ClickHouse, not on the request. A failure raises, so the activity is
    retried; a retry is idempotent (tombstoned traces are no longer members).

    The eval results stored on the sessions and on those traces are left to a
    job of their own (``retire_session_results_task``), also when no span was
    left to write. This one takes whatever the sessions hold when it runs, so
    running it again for the results would take the traces sent since. Only
    when that job can't be started does this raise all the same.
    """
    from tracer.services.clickhouse.v2 import span_writer
    from tracer.tasks.trace_delete_cascade import retire_session_results_task

    written = span_writer.tombstone_session_spans(project_id, session_ids)
    retire_session_results_task.delay(
        project_id, list(session_ids), timezone.now().isoformat()
    )
    return written
