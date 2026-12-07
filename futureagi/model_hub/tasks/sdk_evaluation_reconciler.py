"""Reconcile SDK Evaluation rows that were never picked up by a workflow."""

from datetime import timedelta

import structlog
from django.db import close_old_connections
from django.utils import timezone

from sdk.utils.evaluation_workflow_state import ABSENT as _ABSENT
from sdk.utils.evaluation_workflow_state import workflow_state as _workflow_state
from tfc.temporal import temporal_activity

logger = structlog.get_logger(__name__)

# A PENDING row older than this with no running workflow is considered lost.
PENDING_EVALUATION_THRESHOLD = timedelta(minutes=15)
RECONCILE_BATCH_SIZE = 200

RECONCILED_MESSAGE = "The evaluation did not start. Please retry."


@temporal_activity(time_limit=300, queue="default")
def reconcile_pending_evaluations():
    """Mark long-PENDING SDK evaluations with no running workflow as FAILED."""
    from model_hub.models.evaluation import Evaluation, StatusChoices

    close_old_connections()
    try:
        cutoff = timezone.now() - PENDING_EVALUATION_THRESHOLD
        candidate_ids = list(
            Evaluation.no_workspace_objects.filter(
                status=StatusChoices.PENDING, created_at__lt=cutoff
            ).values_list("id", flat=True)[:RECONCILE_BATCH_SIZE]
        )

        failed = 0
        for evaluation_id in candidate_ids:
            if _workflow_state(str(evaluation_id)) != _ABSENT:
                continue
            # Conditional on PENDING so progress from a worker is never lost.
            failed += Evaluation.no_workspace_objects.filter(
                id=evaluation_id, status=StatusChoices.PENDING
            ).update(
                status=StatusChoices.FAILED,
                error_message=RECONCILED_MESSAGE,
                updated_at=timezone.now(),
            )

        if candidate_ids:
            logger.warning(
                "reconcile_pending_evaluations",
                candidates=len(candidate_ids),
                marked_failed=failed,
            )
        return {"candidates": len(candidate_ids), "marked_failed": failed}
    except Exception as e:
        logger.exception("reconcile_pending_evaluations_error", error=str(e))
    finally:
        close_old_connections()
