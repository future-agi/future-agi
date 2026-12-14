"""
Helper for transitioning run-prompt cells to a terminal state when their
prompt run fails or is recovered. Kept separate from the view and task layers
so both can import it without a circular import.
"""

from __future__ import annotations

import json

import structlog

from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.develop_dataset import Cell

logger = structlog.get_logger(__name__)


def fail_running_run_prompt_cells(run_prompt_ids, *, reason: str) -> int:
    """Mark the RUNNING cells of the given run prompts as errored.

    Only existing RUNNING cells change; PASS/ERROR cells and other prompts'
    cells are left alone. It never creates cells and never raises: a database
    error is logged and 0 is returned so callers can keep finishing.
    """
    try:
        return Cell.objects.filter(
            deleted=False,
            status=CellStatus.RUNNING.value,
            column__source=SourceChoices.RUN_PROMPT.value,
            column__source_id__in=[str(i) for i in run_prompt_ids],
            column__deleted=False,
        ).update(
            status=CellStatus.ERROR.value,
            value=reason,
            value_infos=json.dumps({"reason": reason}),
        )
    except Exception as e:
        logger.exception("fail_running_run_prompt_cells_error", error=str(e))
        return 0
