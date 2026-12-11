from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, CancelledError

from simulate.temporal.constants import (
    EVIDENCE_REPRODUCE_TICK_SECONDS,
    QUEUE_RUNNER,
)
from simulate.temporal.types.evidence_reproduce import (
    EvidenceReproduceInput,
    EvidenceReproduceLook,
)

_LOOK_RETRY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(seconds=30),
)
_OUTAGE_PAUSE = timedelta(seconds=30)
_MAX_CONSECUTIVE_ERRORS = 5


@workflow.defn
class EvidenceReproduceWorkflow:
    """Runs private reproduce checks on drafted scenarios of an evidence import
    and settles per-case reproduction verdicts as each chunk finishes."""

    @workflow.run
    async def run(self, input: EvidenceReproduceInput) -> None:
        consecutive_errors = 0
        while True:
            try:
                look = await workflow.execute_activity(
                    "advance_evidence_reproduce",
                    input,
                    task_queue=QUEUE_RUNNER,
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=_LOOK_RETRY,
                    result_type=EvidenceReproduceLook,
                )
            except ActivityError as exc:
                if isinstance(exc.cause, CancelledError):
                    raise
                consecutive_errors += 1
                workflow.logger.warning(
                    "Evidence reproduce %s unavailable (%d/%d): %s",
                    input.evidence_import_id,
                    consecutive_errors,
                    _MAX_CONSECUTIVE_ERRORS,
                    exc,
                )
                if consecutive_errors >= _MAX_CONSECUTIVE_ERRORS:
                    raise
                await workflow.sleep(_OUTAGE_PAUSE)
                continue
            consecutive_errors = 0
            if look.done:
                return
            await workflow.sleep(timedelta(seconds=EVIDENCE_REPRODUCE_TICK_SECONDS))
