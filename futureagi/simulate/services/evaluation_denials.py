"""Persist refused grading without inventing a score or changing model choices."""

import threading

from django.utils import timezone

from model_hub.models.choices import StatusType
from simulate.services.scoring_status import (
    locked_store_eval_row,
    update_eval_config_status_if_changed,
)
from simulate.utils.eval_summary import derive_kpi_output_type


def record_evaluation_denial(
    call_execution,
    eval_config,
    denial,
    *,
    expected_reset: str | None = None,
    child_rerun_id: str | None = None,
    cancel_event=None,
    owner_lost=None,
):
    # FAILED is the existing terminal state used by completion/rerun selectors.
    # The explicit denial payload distinguishes blocked grading from a crash.
    row = {
        "status": StatusType.FAILED.value,
        # Legacy readers recognize this sentinel. The code lives in denial.
        "error": "error",
        "denial": denial.as_dict(),
        "reason": str(denial),
        "name": eval_config.name,
        "timestamp": timezone.now().isoformat(),
        "output": None,
        "output_type": derive_kpi_output_type(eval_config.eval_template),
    }
    local_owner_lost = owner_lost
    if child_rerun_id is not None and local_owner_lost is None:
        local_owner_lost = threading.Event()
    # A refused regrade leaves the harness's own result in place.
    written = locked_store_eval_row(
        call_execution,
        str(eval_config.id),
        row,
        expected_reset=expected_reset,
        child_rerun_id=child_rerun_id,
        cancel_event=cancel_event,
        owner_lost=local_owner_lost,
    )
    if (local_owner_lost is not None and local_owner_lost.is_set()) or (
        cancel_event is not None and cancel_event.is_set()
    ):
        return
    if not written and expected_reset is not None:
        return
    update_eval_config_status_if_changed(eval_config, StatusType.FAILED.value)
