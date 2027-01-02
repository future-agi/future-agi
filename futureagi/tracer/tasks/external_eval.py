"""
External Evaluation Tasks

Tasks for processing external evaluation configurations.
"""

import structlog

from tfc.temporal import temporal_activity

logger = structlog.get_logger(__name__)


@temporal_activity(
    max_retries=0,
    time_limit=3600,
    queue="default",
)
def process_external_evals() -> None:
    """
    Process pending external evaluation configurations.

    Finds all pending ExternalEvalConfig records and triggers
    their processing asynchronously.
    """
    from temporalio.common import WorkflowIDConflictPolicy

    from tfc.temporal.drop_in.runner import is_workflow_already_started
    from tracer.models.external_eval_config import ExternalEvalConfig, StatusChoices
    from tracer.utils.external_eval import run_external_eval_config

    logger.info("Processing external evals")

    pending_config_ids = list(
        ExternalEvalConfig.objects.filter(status=StatusChoices.PENDING)
        .order_by("id")
        .values_list("id", flat=True)
    )

    if not pending_config_ids:
        logger.info("No pending configs to process")
        return

    logger.info("external_eval_pending_configs_found", count=len(pending_config_ids))

    for config_id in pending_config_ids:
        claimed = ExternalEvalConfig.objects.filter(
            id=config_id, status=StatusChoices.PENDING
        ).update(status=StatusChoices.PROCESSING)
        if claimed == 0:
            continue

        try:
            run_external_eval_config.apply_async(
                args=(config_id,),
                task_id=f"external-eval-{config_id}",
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            )
        except Exception as exc:  # noqa: BLE001
            if is_workflow_already_started(exc):
                logger.info("external_eval_already_started", config_id=str(config_id))
                continue

            logger.exception("external_eval_dispatch_failed", config_id=str(config_id))
            ExternalEvalConfig.objects.filter(
                id=config_id, status=StatusChoices.PROCESSING
            ).update(status=StatusChoices.PENDING)
