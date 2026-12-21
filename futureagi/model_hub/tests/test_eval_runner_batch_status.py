"""Regression tests for sequential-batch eval status settling and deleted-row exclusion."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from model_hub.models.choices import CellStatus, StatusType
from model_hub.models.develop_dataset import Cell, Row
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.tests.test_eval_runner_usage_declined import (
    eval_run,  # noqa: F401 - pytest fixture
    limiter,  # noqa: F401 - pytest fixture
    pre_check_allows,  # noqa: F401 - pytest fixture
    runner_for,
    status_of,
)
from model_hub.views.eval_runner import UsageLimitDeclined
from tfc.constants.api_calls import APICallStatusChoices

pytestmark = pytest.mark.django_db(transaction=True)


def test_sequential_batch_declined_first_batch_waits_for_final_batch(
    eval_run,  # noqa: F811
    limiter,  # noqa: F811
    pre_check_allows,  # noqa: F811
):
    """A sequential-batch eval with one declined batch followed by a passing batch
    never shows FAILED or COMPLETED before the last batch finishes."""
    row_1 = eval_run.rows[0]
    runner_1 = runner_for(eval_run)
    runner_2 = runner_for(eval_run)
    runner_1.load_user_eval_metric()
    batch_column = runner_1._create_or_update_column(
        eval_run.dataset,
        runner_1._get_column_config(eval_run.dataset),
        new_column=True,
    )
    # Pre-seed pending cells for all rows on the batch column as the scheduler does.
    Cell.objects.filter(column=batch_column).delete()
    for row in eval_run.rows:
        Cell.objects.create(
            dataset=eval_run.dataset,
            column=batch_column,
            row=row,
            value="",
            status=CellStatus.RUNNING.value,
        )
    UserEvalMetric.objects.filter(id=eval_run.metric.id).update(
        status=StatusType.RUNNING.value
    )

    # Batch 1: usage limiter declines row_1.
    runner_1.run_prompt(row_ids=[row_1.id])

    # Still running — must NOT show FAILED or COMPLETED between batches.
    assert status_of(eval_run.metric) == StatusType.RUNNING.value

    # Batch 2: allow usage and succeed on all remaining rows.
    limiter.status = APICallStatusChoices.PROCESSING.value
    remaining_ids = [r.id for r in eval_run.rows[1:]]
    with patch.object(
        runner_2.__class__,
        "_process_eval_result",
        return_value=({"reason": "ok"}, CellStatus.PASS.value, "pass"),
    ):
        runner_2.run_prompt(row_ids=remaining_ids)

    assert status_of(eval_run.metric) == StatusType.COMPLETED.value


def test_all_eval_cells_declined_excludes_deleted_rows(
    eval_run,  # noqa: F811
):
    """Deleted rows do not count in _all_eval_cells_declined."""
    Cell.objects.filter(column=eval_run.eval_column).delete()
    active_row = eval_run.rows[0]
    deleted_row = eval_run.rows[1]
    Row.objects.filter(id=deleted_row.id).update(deleted=True)

    declined_info = json.dumps(
        {"reason": "plan limit", "error_code": UsageLimitDeclined.error_code}
    )
    Cell.objects.create(
        dataset=eval_run.dataset,
        column=eval_run.eval_column,
        row=active_row,
        value="",
        status=CellStatus.ERROR.value,
        value_infos=declined_info,
    )
    Cell.objects.create(
        dataset=eval_run.dataset,
        column=eval_run.eval_column,
        row=deleted_row,
        value="pass",
        status=CellStatus.PASS.value,
        value_infos=json.dumps({"reason": "old pass on deleted row"}),
    )

    runner = runner_for(eval_run)
    assert runner._all_eval_cells_declined(eval_run.dataset) is True


def test_out_of_order_batch_completion_never_overwrites_failed_with_completed(
    eval_run,  # noqa: F811
    limiter,  # noqa: F811
    pre_check_allows,  # noqa: F811
):
    """If the final batch settles an all-declined metric as FAILED, a racing
    non-final batch finishing afterward must not overwrite FAILED with COMPLETED."""
    row_1, row_2 = eval_run.rows[0], eval_run.rows[1]
    declined_info = json.dumps(
        {"reason": "plan limit", "error_code": UsageLimitDeclined.error_code}
    )
    Cell.objects.filter(column=eval_run.eval_column).delete()
    for row in (row_1, row_2):
        Cell.objects.create(
            dataset=eval_run.dataset,
            column=eval_run.eval_column,
            row=row,
            value="",
            status=CellStatus.ERROR.value,
            value_infos=declined_info,
        )
    # Simulate a racing non-final batch task that already started before the
    # final batch settled the all-declined metric as FAILED.
    runner = runner_for(eval_run)
    runner.load_user_eval_metric()

    eval_run.metric.status = StatusType.FAILED.value
    eval_run.metric.save(update_fields=["status"])
    assert status_of(eval_run.metric) == StatusType.FAILED.value

    runner._check_and_update_eval_status(eval_run.eval_column.id, batch_declined=False)

    assert status_of(eval_run.metric) == StatusType.FAILED.value
