"""Selected-row reruns keep each row's and each metric's outcome to itself.

The seam is ``EvaluationRunner._process_eval_result``, patched with
``autospec=True`` so every call must match the real method's signature and the
recorded calls show what the runner passed to it. That method is the whole
per-row step (usage logging, the evaluator, its own error handler, the reason
cell and error localization), so these tests prove the task's isolation when a
row's processing raises out of the runner. An evaluator error that the
method's own handler turns into an error result is not exercised here.

The dataset, rows, cells, metrics, template versions, the task, its thread pool
and its terminal writes are all real. The terminal write for failed rows is
spied on (``wraps=``), never replaced, so each test can name exactly which rows
it finished. Analytics events are captured instead of sent, the usage gate
admits every run, and the evaluator class lookup returns a placeholder because
the step that would use it is replaced.
"""

import json
from dataclasses import dataclass
from threading import Barrier, Event, Lock, Thread
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError, connection

from accounts.models import Organization
from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.utils import eval_cell_status
from model_hub.views.develop_dataset import run_evaluation_task
from model_hub.views.eval_runner import EvaluationRunner
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)

FAILED_REASON = "Evaluation failed. Please rerun the evaluation."
FINISHED = (CellStatus.ERROR.value, FAILED_REASON)
PREVIOUS = (CellStatus.PASS.value, "previous result")


def passed(order):
    return (CellStatus.PASS.value, f"row-{order}")


@dataclass
class RerunDataset:
    dataset: Dataset
    metric: UserEvalMetric
    column: Column
    reason_column: Column
    rows: list
    analytics: MagicMock


def add_metric(dataset, template, name, *, reason=False):
    metric = UserEvalMetric.objects.create(
        name=name,
        dataset=dataset,
        organization=dataset.organization,
        workspace=dataset.workspace,
        template=template,
        config={"mapping": {}},
    )
    column = Column.objects.create(
        name=f"{name} score",
        dataset=dataset,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        data_type="text",
    )
    columns = [column]
    if reason:
        columns.append(
            Column.objects.create(
                name=f"{name} reason",
                dataset=dataset,
                source=SourceChoices.EVALUATION_REASON.value,
                source_id=f"{column.id}-sourceid-{metric.id}",
                data_type="text",
            )
        )
    for row in Row.objects.filter(dataset=dataset):
        for col in columns:
            Cell.objects.create(
                dataset=dataset,
                row=row,
                column=col,
                value="previous result",
                value_infos=json.dumps({"reason": "previous reasoning"}),
                status=CellStatus.PASS.value,
            )
    return metric, columns


@pytest.fixture
def rerun(organization, workspace):
    # The task runs on a worker that has no request workspace context.
    clear_workspace_context()
    dataset = Dataset.objects.create(
        name="Rerun parity dataset", organization=organization, workspace=workspace
    )
    rows = [Row.objects.create(dataset=dataset, order=index) for index in range(3)]
    template = EvalTemplate.objects.create(
        name="Rerun parity template",
        organization=organization,
        workspace=workspace,
        config={},
    )
    metric, (column, reason_column) = add_metric(
        dataset, template, "Rerun parity metric", reason=True
    )
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=MagicMock(allowed=True),
        ),
        patch(
            "model_hub.views.develop_dataset.get_mixpanel_properties", return_value={}
        ) as analytics,
        patch("model_hub.views.develop_dataset.track_mixpanel_event"),
        patch("evaluations.engine.registry.get_eval_class", return_value=object),
    ):
        yield RerunDataset(
            dataset=dataset,
            metric=metric,
            column=column,
            reason_column=reason_column,
            rows=rows,
            analytics=analytics,
        )


def evaluation_call(on_row=None):
    """Replace only the per-row processing step, keeping its real signature.

    ``on_row(runner, row)`` runs first and may raise to fail that row.
    """

    def evaluate(runner, row, *args, **kwargs):
        if on_row is not None:
            on_row(runner, row)
        value = f"row-{row.order}"
        return {"reason": value}, CellStatus.PASS.value, value

    return patch.object(
        EvaluationRunner, "_process_eval_result", autospec=True, side_effect=evaluate
    )


def finished_rows_spy():
    """Record each terminal write for failed rows while keeping it real."""
    return patch.object(
        eval_cell_status,
        "mark_rerun_cells_failed",
        wraps=eval_cell_status.mark_rerun_cells_failed,
    )


def finished_rows(spy):
    """(metric id, sorted row ids) of each terminal write for failed rows."""
    return sorted(
        (str(call.args[0]), sorted(str(row_id) for row_id in call.args[1]))
        for call in spy.call_args_list
    )


def ids(*rows):
    return sorted(str(row.id) for row in rows)


def rerun_rows(rerun, rows, metrics=None):
    run_evaluation_task._original_func(
        {
            "metric_ids": [str(metric.id) for metric in metrics or [rerun.metric]],
            "row_ids": [str(row.id) for row in rows],
        }
    )


def calls_by_row(evaluate):
    """(metric id, row order, keyword arguments) of each evaluation call."""
    return sorted(
        (str(call.args[0].user_eval_metric_id), call.args[1].order, call.kwargs)
        for call in evaluate.call_args_list
    )


def column_state(column):
    return list(
        Cell.objects.filter(column=column)
        .order_by("row__order")
        .values_list("status", "value")
    )


def status_of(metric):
    return UserEvalMetric.objects.get(id=metric.id).status


def completion_events(rerun):
    return [
        (str(call.kwargs["eval"].id), call.kwargs["count"], call.kwargs["failed"])
        for call in rerun.analytics.call_args_list
        if "failed" in call.kwargs
    ]


def test_a_row_whose_processing_raises_finishes_only_that_row(rerun):
    def fail_first_row(runner, row):
        if row.order == 0:
            raise RuntimeError("row processing failed")

    with evaluation_call(fail_first_row) as evaluate, finished_rows_spy() as spy:
        rerun_rows(rerun, rerun.rows[:2])

    metric_id = str(rerun.metric.id)
    # The terminal write names only the failed row. Checked on the call, not
    # only on the cells, because the sibling's own write could hide a write
    # that also finished it.
    assert finished_rows(spy) == [(metric_id, ids(rerun.rows[0]))]
    # The rerun path passes the selected-row flag to the evaluation call.
    assert calls_by_row(evaluate) == [
        (metric_id, 0, {"selected_row": True}),
        (metric_id, 1, {"selected_row": True}),
    ]
    # The failed row's score and reason both read as failed, with none of the
    # previous run's reasoning; the sibling row keeps its new result and the
    # unselected row is untouched.
    assert column_state(rerun.column) == [FINISHED, passed(1), PREVIOUS]
    assert column_state(rerun.reason_column)[0] == FINISHED
    assert column_state(rerun.reason_column)[1][0] != CellStatus.ERROR.value
    assert column_state(rerun.reason_column)[2] == PREVIOUS
    for column in (rerun.column, rerun.reason_column):
        failed = Cell.objects.get(row=rerun.rows[0], column=column)
        assert "previous" not in str(failed.value_infos)
    assert status_of(rerun.metric) == StatusType.FAILED.value
    assert completion_events(rerun) == [(metric_id, 1, 1)]


def test_a_database_error_in_a_later_metric_fails_only_that_metric(rerun):
    """The first metric's rows are running when the second metric's
    organization load fails on the task's connection."""
    first, (first_column,) = add_metric(
        rerun.dataset, rerun.metric.template, "First metric"
    )
    rows_started, waited = Event(), []
    table = f'FROM "{Organization._meta.db_table}"'
    reads = []

    def second_organization_load_fails(execute, sql, params, many, context):
        if sql.lstrip().upper().startswith("SELECT") and table in sql:
            reads.append(sql)
            # Read 1 is the first metric's setup, read 2 the second's.
            if len(reads) == 2:
                waited.append(rows_started.wait(20))
                raise OperationalError("connection lost during metric setup")
        return execute(sql, params, many, context)

    def mark_started(runner, row):
        rows_started.set()

    try:
        with (
            evaluation_call(mark_started) as evaluate,
            finished_rows_spy() as spy,
            connection.execute_wrapper(second_organization_load_fails),
        ):
            rerun_rows(rerun, rerun.rows[:2], [first, rerun.metric])
    finally:
        connection.close()

    assert waited == [True]
    # Only the failed metric's selected rows are finished as failed.
    assert finished_rows(spy) == [(str(rerun.metric.id), ids(*rerun.rows[:2]))]
    # No row of the failed metric reached the evaluator.
    assert calls_by_row(evaluate) == [
        (str(first.id), 0, {"selected_row": True}),
        (str(first.id), 1, {"selected_row": True}),
    ]
    assert status_of(first) == StatusType.COMPLETED.value
    assert column_state(first_column) == [passed(0), passed(1), PREVIOUS]
    assert status_of(rerun.metric) == StatusType.FAILED.value
    for column in (rerun.column, rerun.reason_column):
        assert column_state(column) == [FINISHED, FINISHED, PREVIOUS]
    assert completion_events(rerun) == [
        (str(first.id), 2, 0),
        (str(rerun.metric.id), 0, 2),
    ]


def six_rows(rerun):
    rows = rerun.rows + [
        Row.objects.create(dataset=rerun.dataset, order=index) for index in range(3, 6)
    ]
    for row in rows[3:]:
        for column in (rerun.column, rerun.reason_column):
            Cell.objects.create(
                dataset=rerun.dataset,
                row=row,
                column=column,
                status=CellStatus.PASS.value,
                value="previous result",
            )
    return rows


def run_with_mid_batch_switch(rerun, rows, switch):
    """Run six rows on the task's five workers. The first five wait for each
    other, then ``switch`` runs once before any of them goes on, so the sixth
    row starts only after it. Records, per row, what that row's runner ran and
    stamped, and whether the switch had already happened."""
    switched = Event()

    def switch_once():
        switch()
        switched.set()

    first_wave = Barrier(5, action=switch_once, timeout=20)
    executions, lock = {}, Lock()

    def record(runner, row):
        # Read before waiting: only a row that starts after the switch sees it.
        started_after_switch = switched.is_set()
        if row.order < 5:
            first_wave.wait()
        try:
            seen = (
                runner.version_number,
                runner._get_effective_eval_config().get("rule_prompt"),
                runner.source_configs.get("version_id"),
                runner.source_configs.get("version_number"),
                started_after_switch,
            )
        except Exception as error:
            seen = error
        with lock:
            executions[row.order] = seen

    with evaluation_call(record) as evaluate:
        rerun_rows(rerun, rows)
    return executions, evaluate


def test_queued_rows_run_the_pinned_version_stamped_before_fanout(rerun):
    template = rerun.metric.template
    stamped = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        config_snapshot={"rule_prompt": "original instructions"},
    )
    rerun.metric.pinned_version = stamped
    rerun.metric.save(update_fields=["pinned_version"])
    rows = six_rows(rerun)

    def repin_to_a_new_version():
        EvalTemplateVersion.objects.filter(eval_template=template).update(
            is_default=False
        )
        newer = EvalTemplateVersion.objects.create(
            eval_template=template,
            version_number=2,
            is_default=True,
            config_snapshot={"rule_prompt": "new instructions"},
        )
        EvalTemplate.objects.filter(id=template.id).update(config=newer.config_snapshot)
        UserEvalMetric.objects.filter(id=rerun.metric.id).update(pinned_version=newer)

    executions, evaluate = run_with_mid_batch_switch(
        rerun, rows, repin_to_a_new_version
    )

    assert (
        UserEvalMetric.objects.get(id=rerun.metric.id).pinned_version.version_number
        == 2
    )
    ran = (1, "original instructions", str(stamped.id), 1)
    # Every row, including the one that started after the pin moved, runs and
    # stamps the version pinned when the batch fanned out.
    assert executions == {
        **dict.fromkeys(range(5), (*ran, False)),
        5: (*ran, True),
    }
    assert {call.kwargs["selected_row"] for call in evaluate.call_args_list} == {True}
    assert column_state(rerun.column) == [passed(order) for order in range(6)]
    assert status_of(rerun.metric) == StatusType.COMPLETED.value


def test_unpinned_queued_rows_run_the_default_version_stamped_before_fanout(
    rerun,
):
    """An unpinned metric's rows run the default version resolved before
    fan-out, as in the 1.59.1 release. The row queued behind a newly activated
    default still runs and stamps the version its record names."""
    template = rerun.metric.template
    EvalTemplate.objects.filter(id=template.id).update(
        config={"rule_prompt": "original instructions"}
    )
    stamped = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        config_snapshot={"rule_prompt": "original instructions"},
    )
    rows = six_rows(rerun)

    def activate_a_new_default():
        EvalTemplateVersion.objects.filter(eval_template=template).update(
            is_default=False
        )
        newer = EvalTemplateVersion.objects.create(
            eval_template=template,
            version_number=2,
            is_default=True,
            config_snapshot={"rule_prompt": "new instructions"},
        )
        EvalTemplate.objects.filter(id=template.id).update(config=newer.config_snapshot)

    executions, evaluate = run_with_mid_batch_switch(
        rerun, rows, activate_a_new_default
    )

    assert EvalTemplateVersion.objects.get(
        eval_template=template, is_default=True
    ).config_snapshot == {"rule_prompt": "new instructions"}
    ran = (1, "original instructions", str(stamped.id), 1)
    # Every row, including the one that started after the new default was
    # activated, runs and stamps the default resolved when the batch fanned out.
    assert executions == {
        **dict.fromkeys(range(5), (*ran, False)),
        5: (*ran, True),
    }
    assert {call.kwargs["selected_row"] for call in evaluate.call_args_list} == {True}
    assert column_state(rerun.column) == [passed(order) for order in range(6)]
    assert status_of(rerun.metric) == StatusType.COMPLETED.value


def test_overlapping_reruns_keep_each_others_failure(rerun):
    """A rerun of row 1 is in flight when a rerun of row 0 starts, fails its
    row and finishes. The rerun of row 1 then finishes with a passing row, and
    must leave the metric FAILED, because row 0 is still failed."""
    failing_row, passing_row = rerun.rows[0], rerun.rows[1]
    finished = []

    def run_rerun(row):
        try:
            rerun_rows(rerun, [row])
            finished.append((row.order, status_of(rerun.metric)))
        except Exception as error:
            finished.append((row.order, error))
        finally:
            connection.close()

    def overlap(runner, row):
        if row.order == failing_row.order:
            raise RuntimeError("evaluator unavailable")
        overlapping = Thread(target=run_rerun, args=(failing_row,))
        overlapping.start()
        overlapping.join(30)

    with evaluation_call(overlap) as evaluate, finished_rows_spy() as spy:
        run_rerun(passing_row)

    metric_id = str(rerun.metric.id)
    # Only the overlapping rerun's failed row is finished as failed.
    assert finished_rows(spy) == [(metric_id, ids(failing_row))]
    assert calls_by_row(evaluate) == [
        (metric_id, 0, {"selected_row": True}),
        (metric_id, 1, {"selected_row": True}),
    ]
    # The overlapping rerun finishes first; each rerun leaves the metric FAILED.
    assert finished == [
        (failing_row.order, StatusType.FAILED.value),
        (passing_row.order, StatusType.FAILED.value),
    ]
    assert column_state(rerun.column) == [FINISHED, passed(1), PREVIOUS]
    assert status_of(rerun.metric) == StatusType.FAILED.value
    assert completion_events(rerun) == [(metric_id, 0, 1), (metric_id, 1, 0)]


@pytest.mark.parametrize(
    ("metric_flag", "template_flag"), [(False, False), (True, False), (False, True)]
)
def test_selected_rows_gate_localization_like_full_runs_without_a_saved_setting(
    rerun, metric_flag, template_flag
):
    """The selected-row flag only lets a saved run setting decide. With none
    saved, a selected row follows the metric and template flags, exactly as a
    full run does."""
    EvalTemplate.objects.filter(id=rerun.metric.template_id).update(
        error_localizer_enabled=template_flag
    )
    UserEvalMetric.objects.filter(id=rerun.metric.id).update(
        error_localizer=metric_flag
    )
    runner = EvaluationRunner(
        user_eval_metric_id=rerun.metric.id,
        is_only_eval=True,
        update_metric_status=False,
    )
    assert "run_config" not in runner.user_eval_metric.config
    expected = metric_flag or template_flag
    assert runner._error_localizer_enabled(selected_row=True) is expected
    assert runner._error_localizer_enabled(selected_row=False) is expected


@pytest.mark.parametrize(("saved", "metric_flag"), [(False, True), (True, False)])
def test_a_saved_run_setting_decides_localization_for_selected_rows_only(
    rerun, saved, metric_flag
):
    """Records base behaviour that the 1.59.1 release did not have.

    At the release every run, selected rows included, localized errors when
    the metric or template flag was on, whatever ``run_config`` held. At base
    a saved ``run_config.error_localizer_enabled`` decides for selected rows,
    while a full run of the same metric still follows the flags."""
    UserEvalMetric.objects.filter(id=rerun.metric.id).update(
        config={"mapping": {}, "run_config": {"error_localizer_enabled": saved}},
        error_localizer=metric_flag,
    )
    EvalTemplate.objects.filter(id=rerun.metric.template_id).update(
        error_localizer_enabled=False
    )
    runner = EvaluationRunner(
        user_eval_metric_id=rerun.metric.id,
        is_only_eval=True,
        update_metric_status=False,
    )
    assert runner._error_localizer_enabled(selected_row=True) is saved
    assert runner._error_localizer_enabled(selected_row=False) is metric_flag
