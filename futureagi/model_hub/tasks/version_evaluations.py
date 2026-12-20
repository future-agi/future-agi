"""Runs a queued version evaluation; the broker receives only its id."""

from celery import shared_task

from model_hub.services import version_evaluations
from tfc.routers import force_primary


@shared_task(soft_time_limit=7000, time_limit=7200)
@force_primary()
def run_version_evaluation(evaluation_id):
    version_evaluations.execute(evaluation_id)


@shared_task(name="model_hub.sweep_version_evaluations")
@force_primary()
def sweep_version_evaluations():
    return version_evaluations.sweep_stale()
