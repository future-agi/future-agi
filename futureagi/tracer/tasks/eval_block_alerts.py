"""Scheduled Temporal activity for continuous-eval plan-block workspace emails."""

from __future__ import annotations

import structlog

from tfc.temporal.drop_in import temporal_activity
from tracer.services.eval_tasks.block_notifications import (
    check_and_notify_blocked_continuous_evals,
)

logger = structlog.get_logger(__name__)


@temporal_activity(time_limit=300, queue="tasks_s", max_retries=0)
def check_continuous_eval_block_alerts():
    """Email workspaces when continuous evals are blocked by plan limits or credits."""
    result = check_and_notify_blocked_continuous_evals()
    logger.info("continuous_eval_block_alerts_completed", **result)
    return result


__all__ = ["check_continuous_eval_block_alerts"]
