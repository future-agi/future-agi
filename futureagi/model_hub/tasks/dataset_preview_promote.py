"""Scores a promoted run; the queue receives only its id."""

from django.db import close_old_connections

from tfc.temporal import temporal_activity


@temporal_activity(time_limit=3600, queue="tasks_l")
def score_promoted_run(run_id: str) -> str:
    # Imported here: the evaluators import this package.
    from model_hub.services.dataset_preview_promote_job import run_preview_promotion

    try:
        close_old_connections()
        return run_preview_promotion(run_id)
    finally:
        close_old_connections()
