from tfc.temporal import temporal_activity


@temporal_activity(max_retries=5, retry_delay=60, time_limit=3600, queue="tasks_s")
def tombstone_feedback_vectors_task(feedback_ids: list[str]):
    """Tombstone the few-shot vectors of deleted ``Feedback`` records.

    Queued after commit by ``model_hub.signals`` when a delete cascades to
    several records: each tombstone waits for its ClickHouse mutation, which a
    request should not do once per record. A failure raises, so the activity is
    retried; a retry is idempotent.
    """
    from model_hub.models.evals_metric import revoke_feedback_vectors

    revoke_feedback_vectors(feedback_ids)
