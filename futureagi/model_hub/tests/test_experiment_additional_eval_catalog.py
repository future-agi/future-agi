"""Regression tests for post-run evaluator catalog updates."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from model_hub.services.experiment_additional_eval_catalog import (
    append_metric_to_recorded_runs,
)


def test_append_metric_to_recorded_run_updates_immutable_evaluator_census(
    monkeypatch,
):
    metric = SimpleNamespace(id="metric-2")
    snapshot = SimpleNamespace(id="snapshot-1")
    run = SimpleNamespace(
        evaluator_versions=[{"metric_id": "metric-1"}],
        native_binding=SimpleNamespace(snapshot=snapshot),
        save=MagicMock(),
    )
    queryset = MagicMock()
    queryset.select_related.return_value.filter.return_value = [run]
    manager = MagicMock()
    manager.select_for_update.return_value = queryset

    monkeypatch.setattr(
        "model_hub.services.experiment_additional_eval_catalog.ExperimentRun.no_workspace_objects",
        manager,
    )
    monkeypatch.setattr(
        "model_hub.services.native_run_binding.native_evaluator_pins",
        lambda metrics, dataset, snapshot, workspace: [
            {"metric_id": str(metrics[0].id), "evaluator_version_id": "version-2"}
        ],
    )

    experiment = SimpleNamespace(dataset=SimpleNamespace(workspace="workspace-1"))
    updated = append_metric_to_recorded_runs(experiment, metric)

    assert updated == 1
    assert run.evaluator_versions[-1]["metric_id"] == "metric-2"
    run.save.assert_called_once_with(update_fields=["evaluator_versions", "updated_at"])
