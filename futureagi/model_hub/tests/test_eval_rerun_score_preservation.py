"""Unit and runner tests for dataset eval re-runs and prior-score preservation."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from model_hub.models.choices import CellStatus, StatusType
from model_hub.utils.eval_cell_status import (
    mark_eval_cells_stopped,
    merge_error_value_infos,
    prior_score_value,
)
from model_hub.views.eval_runner import EvaluationRunner, bulk_update_or_create_cells


class _FakeQuerySet(list):
    def values_list(self, *fields, flat=False):
        if flat and len(fields) == 1:
            return [getattr(item, fields[0]) for item in self]
        return [tuple(getattr(item, f) for f in fields) for item in self]

    def update(self, **kwargs):
        for item in self:
            for k, v in kwargs.items():
                setattr(item, k, v)
        return len(self)


def test_prior_score_value_recognizes_scores_and_ignores_error_markers():
    assert prior_score_value(SimpleNamespace(value="0.92", value_infos="{}")) == "0.92"
    assert prior_score_value(SimpleNamespace(value="ERROR", value_infos="{}")) is None
    assert prior_score_value(SimpleNamespace(value="Err", value_infos="{}")) is None
    assert prior_score_value(SimpleNamespace(value="", value_infos="{}")) is None
    archived = SimpleNamespace(
        value="ERROR",
        value_infos=json.dumps({"previous_scores": [{"value": "0.87"}]}),
    )
    assert prior_score_value(archived) == "0.87"


def test_mark_eval_cells_stopped_preserves_prior_scores_and_records_reason():
    org_id = uuid4()
    ds_id = uuid4()
    metric_id = uuid4()
    eval_col_id = uuid4()
    reason_col_id = uuid4()

    metric = SimpleNamespace(
        id=metric_id,
        dataset_id=ds_id,
        organization_id=org_id,
        source_id=None,
    )
    scored_cell = SimpleNamespace(
        id=uuid4(),
        value="0.92",
        status=CellStatus.RUNNING.value,
        value_infos=json.dumps({"reason": "prior run"}),
    )
    empty_cell = SimpleNamespace(
        id=uuid4(),
        value="",
        status=CellStatus.RUNNING.value,
        value_infos="{}",
    )
    reason_cell = SimpleNamespace(
        id=uuid4(),
        value="old reason",
        status=CellStatus.RUNNING.value,
        value_infos="{}",
    )

    col_calls = [
        _FakeQuerySet([SimpleNamespace(id=eval_col_id)]),
        _FakeQuerySet([SimpleNamespace(id=reason_col_id)]),
    ]
    cell_calls = [
        _FakeQuerySet([scored_cell, empty_cell]),
        _FakeQuerySet([reason_cell]),
    ]
    bulk_updates = []

    with (
        patch(
            "model_hub.utils.eval_cell_status.Column.objects.filter",
            side_effect=col_calls,
        ),
        patch(
            "model_hub.utils.eval_cell_status.Cell.objects.filter",
            side_effect=cell_calls,
        ),
        patch(
            "model_hub.utils.eval_cell_status.Cell.objects.bulk_update",
            side_effect=lambda objs, fields: bulk_updates.append(
                (list(objs), list(fields))
            ),
        ),
    ):
        updated = mark_eval_cells_stopped(metric, reason="Provider credential revoked")

    assert updated == 3
    assert len(bulk_updates) == 1
    assert scored_cell.status == CellStatus.ERROR.value
    assert scored_cell.value == "0.92"
    infos = json.loads(scored_cell.value_infos)
    assert infos["preserved_value"] == "0.92"
    assert infos["reason"] == "Provider credential revoked"

    assert empty_cell.status == CellStatus.ERROR.value
    assert empty_cell.value == "Provider credential revoked"
    assert reason_cell.status == CellStatus.ERROR.value
    assert reason_cell.value == "Provider credential revoked"


def test_bulk_update_or_create_cells_preserves_existing_score_when_enabled():
    ds_id = uuid4()
    col_id = uuid4()
    row_id = uuid4()
    existing = SimpleNamespace(
        row_id=row_id,
        column_id=col_id,
        dataset_id=ds_id,
        status=CellStatus.RUNNING.value,
        value="0.81",
        value_infos=json.dumps({"previous_scores": [{"value": "0.75"}]}),
    )

    with (
        patch(
            "model_hub.views.eval_runner.Cell.objects.filter",
            return_value=[existing],
        ),
        patch("model_hub.views.eval_runner.Cell.objects.bulk_update") as mock_bulk,
    ):
        updated, created = bulk_update_or_create_cells.__wrapped__(
            [row_id],
            col_id,
            ds_id,
            {
                "status": CellStatus.ERROR.value,
                "value": "Monthly evaluation quota reached.",
                "value_infos": {
                    "error_code": "USAGE_LIMIT_EXCEEDED",
                    "reason": "Monthly evaluation quota reached.",
                },
            },
            skip_completed=True,
            preserve_existing_value=True,
        )

    assert (updated, created) == (1, 0)
    mock_bulk.assert_called_once()
    assert existing.value == "0.81"
    assert existing.status == CellStatus.ERROR.value
    infos = json.loads(existing.value_infos)
    assert infos["preserved_value"] == "0.81"
    assert infos["reason"] == "Monthly evaluation quota reached."
    assert infos["previous_scores"] == [{"value": "0.75"}]


@patch(
    "ee.usage.services.metering.check_usage",
    return_value=SimpleNamespace(allowed=True),
)
def test_run_prompt_executes_unmocked_for_success_and_forced_failure(check_usage):
    """Exercise EvaluationRunner.run_prompt itself (verifying column_model and
    _without_unconfigured_jev_label resolve cleanly) on both success and failure."""
    org_id = uuid4()
    ds_id = uuid4()
    metric_id = uuid4()
    template = SimpleNamespace(
        id=uuid4(),
        name="Answer Similarity",
        config={"eval_type_id": "CustomCodeEval", "required_keys": ["output"]},
    )
    metric = SimpleNamespace(
        id=metric_id,
        name="Answer Similarity",
        model="turing_large",
        template=template,
        config={},
        organization_id=org_id,
        organization=SimpleNamespace(id=org_id),
        dataset_id=ds_id,
        source_id=None,
        status=StatusType.RUNNING.value,
    )

    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.user_eval_metric = metric
    runner.user_eval_metric_id = metric_id
    runner.organization_id = org_id
    runner.dataset_id = ds_id
    runner.cancel_event = False
    runner.eval_template = template

    # 1. Success path: run_prompt completes and marks metric COMPLETED.
    status_updates = []
    fake_uem_qs = MagicMock()
    fake_uem_qs.update.side_effect = lambda **kw: status_updates.append(kw)
    with (
        patch.object(runner, "load_user_eval_metric", return_value=None),
        patch(
            "model_hub.views.eval_runner.UserEvalMetric.objects.filter",
            return_value=fake_uem_qs,
        ),
        patch.object(runner, "update_cell", return_value=None) as mock_update,
    ):
        runner.run_prompt()

    check_usage.assert_called_once()
    mock_update.assert_called_once()
    assert metric.status == StatusType.COMPLETED.value
    assert {"status": StatusType.COMPLETED.value} in status_updates

    # 2. Forced failure path: run_prompt catches error, marks metric ERROR,
    # and delegates to mark_eval_cells_stopped preserving prior scores.
    stopped_calls = []
    with (
        patch.object(runner, "load_user_eval_metric", return_value=None),
        patch(
            "model_hub.views.eval_runner.UserEvalMetric.objects.filter",
            return_value=fake_uem_qs,
        ),
        patch.object(
            runner, "update_cell", side_effect=RuntimeError("Revoked judge key")
        ),
        patch(
            "model_hub.utils.eval_cell_status.mark_eval_cells_stopped",
            side_effect=lambda m, **kw: stopped_calls.append((m, kw)),
        ),
    ):
        with pytest.raises(RuntimeError, match="Revoked judge key"):
            runner.run_prompt()

    assert check_usage.call_count == 2
    assert metric.status == StatusType.ERROR.value
    assert {"status": StatusType.ERROR.value} in status_updates
    assert len(stopped_calls) == 1
    assert stopped_calls[0][1]["reason"]
    assert stopped_calls[0][1]["reason"].upper() not in {"ERR", "ERROR"}


def test_merge_error_value_infos_keeps_previous_scores_history():
    existing = json.dumps({"previous_scores": [{"value": "0.88"}]})
    merged = json.loads(
        merge_error_value_infos(
            existing, {"reason": "Key rejected"}, preserved_value="0.88"
        )
    )
    assert merged["preserved_value"] == "0.88"
    assert merged["reason"] == "Key rejected"
    assert merged["previous_scores"] == [{"value": "0.88"}]


@pytest.mark.django_db
def test_full_rerun_ignores_cells_of_deleted_rows(organization, workspace):
    """Save version deletes a row and leaves its cells live; a re-run never
    evaluates that row, so its cell must neither turn Running nor be counted."""
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.views.eval_runner import _resolve_column_completion_status

    dataset = Dataset.no_workspace_objects.create(
        name=f"rerun-deleted-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
    )
    eval_col = Column.objects.create(
        name="Answer Similarity",
        dataset=dataset,
        data_type="text",
        source="evaluation",
    )
    live_row, deleted_row = (
        Row.objects.create(dataset=dataset, order=i) for i in range(2)
    )
    live_cell, deleted_row_cell = (
        Cell.objects.create(
            dataset=dataset, column=eval_col, row=row, value="0.9", status=cell_status
        )
        for row, cell_status in (
            (live_row, CellStatus.PASS.value),
            (deleted_row, CellStatus.ERROR.value),
        )
    )
    deleted_row.delete()

    assert _resolve_column_completion_status(eval_col, dataset) == (
        StatusType.COMPLETED.value,
        1,
        1,
        0,
    )

    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.is_only_eval = True
    runner.replace_column_id = eval_col.id
    runner._create_or_update_column(dataset, {}, new_column=False)

    live_cell.refresh_from_db()
    deleted_row_cell.refresh_from_db()
    assert live_cell.status == CellStatus.RUNNING.value
    assert deleted_row_cell.status == CellStatus.ERROR.value


@pytest.mark.django_db
def test_db_backed_full_rerun_preserves_prior_scores_on_running_and_failure(
    organization, workspace, user
):
    """DB-backed regression (no runner/update_cell stubs) proving full re-run
    does not wipe prior cell values in _create_or_update_column or bulk RUNNING
    transitions, and preserves prior scores when per-row evaluation fails."""
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

    dataset = Dataset.no_workspace_objects.create(
        name=f"rerun-preserve-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
    )
    eval_col = Column.objects.create(
        name="Answer Similarity",
        dataset=dataset,
        data_type="text",
        source="evaluation",
    )
    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(5)]
    initial_scores = ["0.91", "0.85", "0.77", "0.95", "0.82"]
    for row, score in zip(rows, initial_scores, strict=True):
        Cell.objects.create(
            dataset=dataset,
            column=eval_col,
            row=row,
            value=score,
            status=CellStatus.PASS.value,
            value_infos=json.dumps({"score": score}),
        )

    # 1. Full re-run _create_or_update_column marks RUNNING without nulling values.
    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.is_only_eval = True
    runner.replace_column_id = eval_col.id
    returned_col = runner._create_or_update_column(dataset, {}, new_column=False)
    assert returned_col.id == eval_col.id

    for row, score in zip(rows, initial_scores, strict=True):
        cell = Cell.objects.get(dataset=dataset, column=eval_col, row=row)
        assert cell.status == CellStatus.RUNNING.value
        assert cell.value == score
        assert cell.value_infos is not None

    # 2. Bulk RUNNING write with preserve_existing_value=True keeps prior scores intact.
    bulk_update_or_create_cells(
        [r.id for r in rows],
        eval_col.id,
        dataset.id,
        {
            "value_infos": json.dumps({}),
            "value": "",
            "status": CellStatus.RUNNING.value,
        },
        preserve_existing_value=True,
    )
    for row, score in zip(rows, initial_scores, strict=True):
        cell = Cell.objects.get(dataset=dataset, column=eval_col, row=row)
        assert cell.status == CellStatus.RUNNING.value
        assert cell.value == score

    # 3. Forced error write preserves prior scores and records readable error in value_infos.
    bulk_update_or_create_cells(
        [r.id for r in rows],
        eval_col.id,
        dataset.id,
        {
            "value_infos": json.dumps({"reason": "Provider rate limit exceeded"}),
            "value": "Provider rate limit exceeded",
            "status": CellStatus.ERROR.value,
        },
        preserve_existing_value=True,
    )
    for row, score in zip(rows, initial_scores, strict=True):
        cell = Cell.objects.get(dataset=dataset, column=eval_col, row=row)
        assert cell.status == CellStatus.ERROR.value
        assert cell.value == score
        infos = json.loads(cell.value_infos)
        assert infos["preserved_value"] == score
        assert "Provider rate limit exceeded" in infos["reason"]


@pytest.mark.django_db
def test_db_backed_future_exception_preserves_score_and_writes_reason(
    organization, workspace, user
):
    """DB-backed test driving EvaluationRunner.update_cell when a row future raises:
    prior score stays in Cell.value and readable 'reason' is recorded in value_infos."""
    from model_hub.models.choices import OwnerChoices, SourceChoices
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
    from model_hub.views.eval_runner import infer_eval_result_column_data_type

    dataset = Dataset.no_workspace_objects.create(
        name=f"rerun-future-exc-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
    )
    template = EvalTemplate.objects.create(
        name=f"future-exc-tpl-{uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output"],
            "code": "def evaluate(**kwargs): return 1.0",
        },
    )
    input_col = Column.objects.create(
        name="output",
        dataset=dataset,
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    metric = UserEvalMetric.objects.create(
        name="Answer Similarity",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=template,
        status=StatusType.RUNNING.value,
        config={"mapping": {"output": str(input_col.id)}, "reason_column": True},
    )
    eval_col = Column.objects.create(
        name="Answer Similarity",
        dataset=dataset,
        data_type=infer_eval_result_column_data_type(template),
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(
        dataset=dataset,
        column=input_col,
        row=row,
        value="hello",
        status=CellStatus.PASS.value,
    )
    Cell.objects.create(
        dataset=dataset,
        column=eval_col,
        row=row,
        value="0.93",
        status=CellStatus.PASS.value,
        value_infos=json.dumps({"score": "0.93"}),
    )

    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.user_eval_metric = metric
    runner.user_eval_metric_id = metric.id
    runner.eval_template = template
    runner.organization_id = organization.id
    runner.dataset = dataset
    runner.dataset_id = dataset.id
    runner.experiment_dataset = None
    runner.is_only_eval = True
    runner.replace_column_id = eval_col.id
    runner.optimize = False
    runner.cancel_event = False
    runner.batch_id = None
    runner.is_prompt_eval = False
    runner.futureagi_eval = False
    runner.prompt_column = None

    with patch.object(
        runner,
        "_process_and_create_cell",
        side_effect=RuntimeError("Judge gateway timeout after 30s"),
    ):
        runner.update_cell(row_ids=[row.id])

    cell = Cell.objects.get(dataset=dataset, column=eval_col, row=row)
    assert cell.status == CellStatus.ERROR.value
    assert cell.value == "0.93"
    infos = json.loads(cell.value_infos)
    assert infos["preserved_value"] == "0.93"
    assert infos.get("reason")
    assert infos["reason"].strip().upper() not in {"ERR", "ERROR"}
    reason_col = Column.objects.get(
        dataset=dataset, source=SourceChoices.EVALUATION_REASON.value
    )
    reason_cell = Cell.objects.get(dataset=dataset, column=reason_col, row=row)
    assert reason_cell.status == CellStatus.ERROR.value
    assert reason_cell.value == infos["reason"]
