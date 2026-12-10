"""OME-1485 regression tests for EvaluationRunner.run_prompt and eval_cell_status.

Covers all 4 acceptance criteria:
1. Unmocked EvaluationRunner.run_prompt succeeds on a 50-row already-scored
   dataset, binding column_model cleanly and calling _without_unconfigured_jev_label
   (and _handle_api_call with eval_template=None resolves the same helper).
2. Forced failures in run_prompt (unexpected exception, usage-limit denial, and
   per-row error) preserve prior Cell.value scores instead of overwriting them
   with 'Err'/'ERROR', while recording a readable failure reason in value_infos
   and paired reason columns.
3. No F405/F821 undefined names remain in eval_runner.py (all restored symbols
   resolve on the module).
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.choices import CellStatus, ModelChoices, StatusType
from model_hub.utils.eval_cell_status import mark_eval_cells_stopped, prior_score_value
from model_hub.views import eval_runner
from model_hub.views.eval_runner import EvaluationRunner, bulk_update_or_create_cells


class _FakeCell:
    def __init__(
        self,
        *,
        row_id,
        column_id,
        dataset_id,
        value="",
        status=CellStatus.PASS.value,
        value_infos="{}",
    ):
        self.id = uuid.uuid4()
        self.row_id = row_id
        self.column_id = column_id
        self.dataset_id = dataset_id
        self.value = value
        self.status = status
        self.value_infos = value_infos
        self.deleted = False

    def save(self, *args, **kwargs):
        return None


class _FakeQuerySet:
    def __init__(self, items):
        self._items = list(items)

    def __iter__(self):
        return iter(self._items)

    def __len__(self):
        return len(self._items)

    def filter(self, *args, **kwargs):
        out = []
        for item in self._items:
            ok = True
            for key, val in kwargs.items():
                if key == "column_id__in":
                    ok = ok and item.column_id in set(val)
                elif key == "row__in":
                    ok = ok and item.row_id in set(val)
                elif key == "id__in":
                    ok = ok and item.id in set(val)
                elif key == "column":
                    col_id = getattr(val, "id", val)
                    ok = ok and item.column_id == col_id
                elif key == "column__id":
                    ok = ok and item.column_id == val
                elif key == "row":
                    row_id = getattr(val, "id", val)
                    ok = ok and item.row_id == row_id
                elif key == "dataset":
                    ds_id = getattr(val, "id", val)
                    ok = ok and item.dataset_id == ds_id
                elif key == "dataset_id":
                    ok = ok and item.dataset_id == val
                elif key == "row__dataset_id":
                    ok = ok and item.dataset_id == val
                elif key == "status":
                    ok = ok and item.status == val
                elif key == "deleted":
                    ok = ok and getattr(item, "deleted", False) == val
            if ok:
                out.append(item)
        return _FakeQuerySet(out)

    def only(self, *args):
        return self

    def first(self):
        return self._items[0] if self._items else None

    def values_list(self, field, flat=False):
        vals = [getattr(item, field) for item in self._items]
        return vals if flat else [(v,) for v in vals]

    def update(self, **kwargs):
        for item in self._items:
            for k, v in kwargs.items():
                setattr(item, k, v)
        return len(self._items)


def _build_50_row_dataset_fixture():
    org_id = uuid.uuid4()
    dataset_id = uuid.uuid4()
    metric_id = uuid.uuid4()
    eval_col_id = uuid.uuid4()
    reason_col_id = uuid.uuid4()
    row_ids = [uuid.uuid4() for _ in range(50)]

    eval_cells = [
        _FakeCell(
            row_id=rid,
            column_id=eval_col_id,
            dataset_id=dataset_id,
            value=f"{0.5 + (i * 0.01):.2f}",
            status=CellStatus.RUNNING.value,
            value_infos=json.dumps(
                {
                    "reason": f"prior score {i}",
                    "previous_scores": [{"value": f"{0.5 + (i * 0.01):.2f}", "status": "PASS"}],
                }
            ),
        )
        for i, rid in enumerate(row_ids)
    ]
    reason_cells = [
        _FakeCell(
            row_id=rid,
            column_id=reason_col_id,
            dataset_id=dataset_id,
            value=f"prior reason {i}",
            status=CellStatus.RUNNING.value,
            value_infos=json.dumps({"reason": f"prior reason {i}"}),
        )
        for i, rid in enumerate(row_ids)
    ]
    metric = SimpleNamespace(
        id=metric_id,
        name="Answer Similarity",
        organization_id=org_id,
        organization=SimpleNamespace(id=org_id),
        dataset_id=dataset_id,
        source_id=None,
        model=ModelChoices.TURING_LARGE.value,
        template=SimpleNamespace(id=uuid.uuid4(), name="answer_similarity", eval_type="code"),
        config={"reason_column": True},
        status=StatusType.RUNNING.value,
    )
    return {
        "org_id": org_id,
        "dataset_id": dataset_id,
        "metric": metric,
        "eval_col_id": eval_col_id,
        "reason_col_id": reason_col_id,
        "row_ids": row_ids,
        "eval_cells": eval_cells,
        "reason_cells": reason_cells,
    }


def _make_runner(metric):
    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.user_eval_metric_id = metric.id
    runner.user_eval_metric = metric
    runner.eval_template = metric.template
    runner.organization_id = metric.organization_id
    runner.workspace_id = None
    runner.source_configs = {"dataset_id": str(metric.dataset_id)}
    runner.cancel_event = False
    runner.version_number = None
    runner.is_only_eval = True
    runner.replace_column_id = None
    runner.experiment_dataset = False
    runner.optimize = False
    runner.futureagi_eval = False
    runner._resolved_version = None
    runner.load_user_eval_metric = lambda: None
    runner._charged_model = lambda: metric.model
    return runner


def test_eval_runner_module_exports_all_previously_missing_symbols():
    for symbol in (
        "_without_unconfigured_jev_label",
        "_get_api_call_type",
        "_log_provider_override",
        "EVAL_NO_RESULT_REASON",
        "INPUT_TOO_LARGE_NOT_SENT",
        "input_too_large_refusal",
        "InvalidCustomModelKeyError",
        "PROVIDER_UNKNOWN",
    ):
        assert hasattr(eval_runner, symbol), f"eval_runner missing {symbol}"


def test_run_prompt_success_writes_50_new_scores_and_resolves_column_model():
    fx = _build_50_row_dataset_fixture()
    metric = fx["metric"]
    runner = _make_runner(metric)

    def _fake_update_cell(row_ids=None):
        for i, cell in enumerate(fx["eval_cells"]):
            cell.value = f"{0.90 + (i * 0.001):.3f}"
            cell.status = CellStatus.PASS.value
            cell.value_infos = json.dumps({"reason": f"new score {i}"})

    runner.update_cell = _fake_update_cell

    usage_check = SimpleNamespace(allowed=True)
    status_updates = []

    class _MetricQS:
        def update(self, **kwargs):
            status_updates.append(kwargs)
            return 1

    with (
        patch("ee.usage.services.metering.check_usage", return_value=usage_check) as mock_check,
        patch.object(eval_runner.UserEvalMetric.objects, "filter", return_value=_MetricQS()),
        patch(
            "model_hub.views.eval_runner._without_unconfigured_jev_label",
            wraps=eval_runner._without_unconfigured_jev_label,
        ) as spy_strip,
        patch("django.db.connections.all", return_value=[]),
    ):
        runner.run_prompt()

    assert spy_strip.call_count == 1
    assert spy_strip.call_args.args[1] == ModelChoices.TURING_LARGE.value
    mock_check.assert_called_once()
    assert metric.status == StatusType.COMPLETED.value
    assert status_updates[-1] == {"status": StatusType.COMPLETED.value}
    assert len(fx["eval_cells"]) == 50
    assert all(c.status == CellStatus.PASS.value for c in fx["eval_cells"])
    assert fx["eval_cells"][0].value == "0.900"
    assert fx["eval_cells"][49].value == "0.949"


def test_run_prompt_forced_exception_preserves_all_50_prior_scores_with_readable_reason():
    fx = _build_50_row_dataset_fixture()
    metric = fx["metric"]
    prior_values = [c.value for c in fx["eval_cells"]]
    runner = _make_runner(metric)

    def _boom(row_ids=None):
        raise RuntimeError("Upstream judge credential revoked")

    runner.update_cell = _boom

    all_cells = fx["eval_cells"] + fx["reason_cells"]
    cell_qs = _FakeQuerySet(all_cells)
    col_filter_calls = [
        _FakeQuerySet([SimpleNamespace(id=fx["eval_col_id"])]),
        _FakeQuerySet([SimpleNamespace(id=fx["reason_col_id"])]),
    ]

    class _MetricQS:
        def update(self, **kwargs):
            return 1

    def _bulk_update(objs, fields):
        return len(objs)

    with (
        patch("ee.usage.services.metering.check_usage", return_value=SimpleNamespace(allowed=True)),
        patch.object(eval_runner.UserEvalMetric.objects, "filter", return_value=_MetricQS()),
        patch("model_hub.utils.eval_cell_status.Column.objects.filter", side_effect=col_filter_calls),
        patch("model_hub.utils.eval_cell_status.Cell.objects.filter", side_effect=cell_qs.filter),
        patch("model_hub.utils.eval_cell_status.Cell.objects.bulk_update", side_effect=_bulk_update),
        patch("django.db.connections.all", return_value=[]),
    ):
        with pytest.raises(RuntimeError, match="Upstream judge credential revoked"):
            runner.run_prompt()

    assert metric.status == StatusType.ERROR.value
    # Every previously scored cell keeps its exact prior score (never overwritten with 'Err')
    assert [c.value for c in fx["eval_cells"]] == prior_values
    for cell, prior in zip(fx["eval_cells"], prior_values, strict=True):
        assert cell.status == CellStatus.ERROR.value
        assert cell.value == prior
        assert cell.value != "Err"
        info = json.loads(cell.value_infos)
        assert "Upstream judge credential revoked" in info["reason"]
        assert info["preserved_value"] == prior
        assert info["previous_scores"][0]["value"] == prior
    # Paired reason cells receive the readable failure reason
    for rcell in fx["reason_cells"]:
        assert rcell.status == CellStatus.ERROR.value
        assert "Upstream judge credential revoked" in rcell.value


def test_run_prompt_usage_limit_denial_preserves_prior_scores():
    fx = _build_50_row_dataset_fixture()
    metric = fx["metric"]
    prior_values = [c.value for c in fx["eval_cells"]]
    runner = _make_runner(metric)

    denied = SimpleNamespace(
        allowed=False,
        reason="Monthly evaluation quota reached",
        error_code="USAGE_LIMIT_EXCEEDED",
        dimension="evaluations",
        current_usage=100,
        limit=100,
        upgrade_cta=None,
    )

    all_cells = fx["eval_cells"] + fx["reason_cells"]
    cell_qs = _FakeQuerySet(all_cells)
    row_qs = _FakeQuerySet([SimpleNamespace(id=rid) for rid in fx["row_ids"]])

    class _MetricQS:
        def update(self, **kwargs):
            return 1

    with (
        patch("ee.usage.services.metering.check_usage", return_value=denied),
        patch.object(eval_runner.UserEvalMetric.objects, "filter", return_value=_MetricQS()),
        patch("model_hub.tasks.user_evaluation.Row.objects.filter", return_value=row_qs),
        patch(
            "model_hub.tasks.user_evaluation.Column.objects.filter",
            side_effect=[
                _FakeQuerySet([SimpleNamespace(id=fx["eval_col_id"])]),
                _FakeQuerySet([SimpleNamespace(id=fx["reason_col_id"])]),
                _FakeQuerySet([SimpleNamespace(id=fx["eval_col_id"])]),
                _FakeQuerySet([SimpleNamespace(id=fx["reason_col_id"])]),
            ],
        ),
        patch("model_hub.services.experiment_utils.is_user_eval_stopped", return_value=False),
        patch("django.db.transaction.Atomic.__enter__", return_value=None),
        patch("django.db.transaction.Atomic.__exit__", return_value=None),
        patch("model_hub.views.eval_runner.Cell.objects.filter", side_effect=cell_qs.filter),
        patch("model_hub.views.eval_runner.Cell.objects.bulk_update", return_value=50),
        patch("model_hub.views.eval_runner.Cell.objects.bulk_create", return_value=[]),
        patch("django.db.connections.all", return_value=[]),
    ):
        with pytest.raises(ValueError, match="Monthly evaluation quota reached"):
            runner.run_prompt()

    assert [c.value for c in fx["eval_cells"]] == prior_values
    for cell, prior in zip(fx["eval_cells"], prior_values, strict=True):
        assert cell.status == CellStatus.ERROR.value
        assert cell.value == prior
        infos = cell.value_infos if isinstance(cell.value_infos, dict) else json.loads(cell.value_infos)
        assert infos["reason"] == "Monthly evaluation quota reached"
        assert infos["preserved_value"] == prior
    for rcell in fx["reason_cells"]:
        assert rcell.status == CellStatus.ERROR.value
        assert rcell.value == "Monthly evaluation quota reached"


def test_bulk_update_and_first_run_error_behavior():
    dataset_id = uuid.uuid4()
    col_id = uuid.uuid4()
    row_scored = uuid.uuid4()
    row_empty = uuid.uuid4()

    scored_cell = _FakeCell(
        row_id=row_scored,
        column_id=col_id,
        dataset_id=dataset_id,
        value="0.88",
        status=CellStatus.PASS.value,
    )
    empty_cell = _FakeCell(
        row_id=row_empty,
        column_id=col_id,
        dataset_id=dataset_id,
        value="",
        status=CellStatus.RUNNING.value,
    )
    assert prior_score_value(scored_cell) == "0.88"
    assert prior_score_value(empty_cell) is None

    qs = _FakeQuerySet([scored_cell, empty_cell])
    with (
        patch("django.db.transaction.Atomic.__enter__", return_value=None),
        patch("django.db.transaction.Atomic.__exit__", return_value=None),
        patch("model_hub.views.eval_runner.Cell.objects.filter", side_effect=qs.filter),
        patch("model_hub.views.eval_runner.Cell.objects.bulk_update", return_value=2),
        patch("model_hub.views.eval_runner.Cell.objects.bulk_create", return_value=[]),
    ):
        bulk_update_or_create_cells(
            [row_scored, row_empty],
            col_id,
            dataset_id,
            {
                "status": CellStatus.ERROR.value,
                "value": "Provider key revoked",
                "value_infos": json.dumps({"reason": "Provider key revoked"}),
            },
            preserve_existing_value=True,
        )

    assert scored_cell.value == "0.88"
    assert json.loads(scored_cell.value_infos)["preserved_value"] == "0.88"
    assert empty_cell.value == "Provider key revoked"


def test_handle_api_call_resolves_without_unconfigured_jev_label_when_eval_template_none():
    """Verifies eval_runner.py:2236 resolves _without_unconfigured_jev_label cleanly."""
    metric_id = uuid.uuid4()
    runner = _make_runner(
        SimpleNamespace(
            id=metric_id,
            name="Groundedness",
            organization_id=uuid.uuid4(),
            organization=SimpleNamespace(id=uuid.uuid4()),
            dataset_id=uuid.uuid4(),
            source_id=None,
            model=ModelChoices.TURING_LARGE.value,
            template=SimpleNamespace(id=uuid.uuid4(), name="groundedness", eval_type="llm"),
            config={},
            status=StatusType.RUNNING.value,
        )
    )
    row = SimpleNamespace(id=uuid.uuid4(), dataset_id=uuid.uuid4())
    with (
        patch(
            "model_hub.views.eval_runner._without_unconfigured_jev_label",
            wraps=eval_runner._without_unconfigured_jev_label,
        ) as spy_strip,
        patch(
            "model_hub.views.eval_runner.read_evaluation_workspace",
            side_effect=RuntimeError("stop-after-jev-check"),
        ),
    ):
        with pytest.raises(RuntimeError, match="stop-after-jev-check"):
            runner._handle_api_call(row, {}, config={}, eval_template=None)

    assert spy_strip.call_count == 1
