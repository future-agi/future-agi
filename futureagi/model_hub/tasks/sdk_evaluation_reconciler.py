"""Reconcile SDK Evaluation rows that no workflow will settle."""

from datetime import timedelta

import structlog
from django.db import close_old_connections
from django.utils import timezone

from sdk.utils.evaluation_workflow_state import ABSENT as _ABSENT
from sdk.utils.evaluation_workflow_state import workflow_state as _workflow_state
from tfc.temporal import temporal_activity
from tfc.temporal.evaluations.types import EVALUATION_ACTIVITY_TIMEOUT

logger = structlog.get_logger(__name__)

# A PENDING row older than this with no running workflow is considered lost.
PENDING_EVALUATION_THRESHOLD = timedelta(minutes=15)
# A PROCESSING row is considered lost once its last claim is older than any
# attempt can run, plus a margin for a retry to start. Each attempt renews the
# claim. Age is what protects a batched evaluation: it runs in its batch's
# workflow, so a lookup by evaluation id never finds a running one.
PROCESSING_EVALUATION_THRESHOLD = EVALUATION_ACTIVITY_TIMEOUT + timedelta(hours=1)
RECONCILE_BATCH_SIZE = 200

RECONCILED_MESSAGE = "The evaluation did not start. Please retry."
RECONCILED_PROCESSING_MESSAGE = "The evaluation did not finish. Please retry."


def _fail_lost_rows(rows, status, message: str) -> tuple[int, int]:
    """Fail the ``rows`` with no running workflow; return (candidates, failed)."""
    from model_hub.models.evaluation import Evaluation, StatusChoices

    candidates = list(rows.values_list("id", "updated_at")[:RECONCILE_BATCH_SIZE])
    failed = 0
    for evaluation_id, updated_at in candidates:
        if _workflow_state(str(evaluation_id)) != _ABSENT:
            continue
        # Conditional on the row as read, so progress from a worker, including
        # a new claim, is never lost.
        failed += Evaluation.no_workspace_objects.filter(
            id=evaluation_id, status=status, updated_at=updated_at
        ).update(
            status=StatusChoices.FAILED,
            error_message=message,
            updated_at=timezone.now(),
        )
    return len(candidates), failed


@temporal_activity(time_limit=300, queue="default")
def reconcile_pending_evaluations():
    """Mark lost SDK evaluations with no running workflow as FAILED.

    Covers rows left PENDING by a workflow that never ran them and rows left
    PROCESSING by one that ended without storing an outcome.
    """
    from model_hub.models.evaluation import Evaluation, StatusChoices

    close_old_connections()
    try:
        now = timezone.now()
        pending, pending_failed = _fail_lost_rows(
            Evaluation.no_workspace_objects.filter(
                status=StatusChoices.PENDING,
                created_at__lt=now - PENDING_EVALUATION_THRESHOLD,
            ),
            StatusChoices.PENDING,
            RECONCILED_MESSAGE,
        )
        # An SDK row has no data until its result is stored. Dataset runs keep
        # PROCESSING rows of their own, with data and without a workflow.
        processing, processing_failed = _fail_lost_rows(
            Evaluation.no_workspace_objects.filter(
                status=StatusChoices.PROCESSING,
                updated_at__lt=now - PROCESSING_EVALUATION_THRESHOLD,
                data__isnull=True,
            ),
            StatusChoices.PROCESSING,
            RECONCILED_PROCESSING_MESSAGE,
        )

        candidates = pending + processing
        failed = pending_failed + processing_failed
        if candidates:
            logger.warning(
                "reconcile_pending_evaluations",
                candidates=candidates,
                marked_failed=failed,
                processing_candidates=processing,
                processing_marked_failed=processing_failed,
            )
        return {"candidates": candidates, "marked_failed": failed}
    except Exception as e:
        logger.exception("reconcile_pending_evaluations_error", error=str(e))
    finally:
        close_old_connections()
