from tfc.temporal import temporal_activity


@temporal_activity(max_retries=5, retry_delay=60, time_limit=3600, queue="tasks_s")
def tombstone_trace_spans_task(project_id: str, trace_ids: list[str]):
    """Tombstone every live ClickHouse span of these soft-deleted PG traces.

    Queued after commit by ``span_writer.retire_trace_spans_on_commit``, which
    reads and writes nothing in ClickHouse itself: this task writes every
    tombstone. A failure raises, so the activity is retried; a retry is
    idempotent (see ``span_writer.tombstone_trace_spans``).
    """
    from tracer.services.clickhouse.v2 import span_writer

    span_writer.tombstone_trace_spans(project_id, trace_ids)


@temporal_activity(max_retries=5, retry_delay=60, time_limit=3600, queue="tasks_s")
def tombstone_session_spans_task(project_id: str, session_ids: list[str]):
    """Tombstone every live ClickHouse span of the traces in deleted sessions.

    Queued after commit by ``span_writer.retire_session_spans_on_commit``
    (the CH-only session delete). The session's membership is read here, in
    ClickHouse, not on the request. A failure raises, so the activity is
    retried; a retry is idempotent (tombstoned traces are no longer members).
    """
    from tracer.services.clickhouse.v2 import span_writer

    return span_writer.tombstone_session_spans(project_id, session_ids)
