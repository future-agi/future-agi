"""Short scheduled maintenance only. Paid execution uses SkillsJobWorkflow."""

from tfc.temporal import temporal_activity


@temporal_activity(
    name="reconcile_skills_jobs", queue="tasks_l", time_limit=60, max_retries=0
)
def reconcile_skills_jobs() -> dict:
    from model_hub.services.skills_hub.v11.jobs import reconcile_jobs

    return reconcile_jobs(batch_size=100)


@temporal_activity(
    name="purge_skills_payloads", queue="tasks_l", time_limit=120, max_retries=0
)
def purge_skills_payloads() -> dict:
    from model_hub.services.skills_hub.v11.jobs import purge_expired_payloads
    from model_hub.services.skills_hub.v12.capture import purge_expired_captures
    from model_hub.services.skills_hub.v12.consumers import (
        purge_expired_consumer_metadata,
    )

    return {
        **purge_expired_payloads(batch_size=100),
        "context_capture_payloads": purge_expired_captures(batch_size=100),
        "context_consumer_metadata": purge_expired_consumer_metadata(batch_size=100),
    }


@temporal_activity(
    name="record_skill_label_consequences",
    queue="tasks_l",
    time_limit=120,
    max_retries=0,
)
def record_skill_label_consequences() -> dict:
    from model_hub.services.skills_hub.consequences import evaluate_due_consequences

    # The job stops starting reads at its own time budget, inside the limit;
    # moves it did not reach stay due and lead the next run.
    return evaluate_due_consequences(batch_size=20)


@temporal_activity(
    name="purge_skills_webhook_events",
    queue="tasks_l",
    time_limit=120,
    max_retries=0,
)
def purge_skills_webhook_events() -> dict:
    # Its own schedule and budget: drains batches until caught up or the budget
    # is spent, and reports whether eligible events remain.
    from model_hub.services.skills_hub.events.delivery import purge_webhook_events

    return purge_webhook_events(batch_size=500)


@temporal_activity(
    name="deliver_skills_webhooks", queue="tasks_l", time_limit=120, max_retries=0
)
def deliver_skills_webhooks() -> dict:
    # Retries are driven by delivery rows and their backoff, not by Temporal.
    from model_hub.services.skills_hub.events.delivery import deliver_due_webhooks

    return deliver_due_webhooks(batch_size=10)
