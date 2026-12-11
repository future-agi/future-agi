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


def test_run_prompt_executes_unmocked_for_success_and_forced_failure():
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

    mock_update.assert_called_once()
    assert metric.status == StatusType.COMPLETED.value
    assert {"status": StatusType.COMPLETED.value} in status_updates

    # 2. Forced failure path: run_prompt catches error, marks metric FAILED,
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

    assert str(metric.status).lower() in {"failed", "error"}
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
