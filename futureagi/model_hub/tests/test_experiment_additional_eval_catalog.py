"""Regression tests for evaluations added after an experiment's run finished."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.choices import CellStatus, SourceChoices
from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.evaluator_comparison_identity import (
    _comparison,
    comparison_keys,
)
from model_hub.services.experiment_additional_eval_catalog import (
    append_metric_to_recorded_runs,
    backfill_metric_scores,
)
from model_hub.services.experiment_run_writes import (
    RunWriteError,
    _digest,
    record_run_item_result,
    sealed_result,
)
from model_hub.services.native_eval_score_sync import sync_native_eval_score_ref
from model_hub.tests.recorded_experiments import (
    make_code_eval,
    make_dataset,
    make_experiment,
    run_code_evals_locally,
)
from model_hub.tests.test_experiment_classic_fallback import (
    START,
    START_CELLS,
    _work,
)


def test_append_metric_to_recorded_run_updates_immutable_evaluator_census(
    monkeypatch,
):
    module = "model_hub.services.experiment_additional_eval_catalog"
    monkeypatch.setattr(f"{module}._without_key_clash", lambda run, added: added)
    monkeypatch.setattr(f"{module}.backfill_metric_scores", MagicMock())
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


@pytest.fixture
def finished(organization, workspace, user, prompt_version, monkeypatch, settings):
    """An experiment whose run finished before anything scored it."""
    run_code_evals_locally(monkeypatch, settings)
    dataset = make_dataset(organization, workspace, user)
    world = make_experiment(dataset, user, prompt_version, name="finished")
    run = world.record_run(["a1", "wrong"])
    return world, run, make_code_eval(organization, workspace)


@contextmanager
def scoring_admitted():
    """The queue accepts one scoring of the stored outputs, and no whole run."""
    with patch(START) as whole, patch(START_CELLS, return_value="wf-added") as start:
        yield start
    whole.assert_not_called()
    start.assert_called_once()


def add_eval(client, world, template, **body):
    """Add and score an evaluation; returns it and the start of its recorded run."""
    with scoring_admitted() as start:
        response = client.post(
            f"/model-hub/experiments/{world.experiment.id}/add-eval/",
            {
                "name": "added_later",
                "template_id": str(template.id),
                "config": {
                    "mapping": {
                        "output": "output",
                        "expected": world.dataset.column_order[1],
                    }
                },
                "run": True,
                **body,
            },
            format="json",
        )
        assert response.status_code == 200, response.data
    metric = UserEvalMetric.no_workspace_objects.get(
        id=response.data["result"]["eval_id"]
    )
    return metric, start


def added_run(start):
    """The run that was recorded for the added evaluation's scores."""
    (context,) = start.call_args.kwargs["native_runs"].values()
    run = ExperimentRun.no_workspace_objects.get(id=context["run_id"])
    assert run.metadata["native_identity"]["execution_mode"] == "eval_only"
    return run


def score(world, start):
    """Score the stored outputs as the worker does; returns the finished run.

    Needs ``run_code_evals_locally``, which also keeps the test's connection open.
    """
    _work(world.experiment, start)
    run = added_run(start)
    assert run.status == ExperimentRun.Status.COMPLETED
    return run


def item_scores(run):
    return {
        item.output: {ref["metric_id"]: ref.get("value") for ref in item.score_refs}
        for item in ExperimentRunItem.no_workspace_objects.filter(run=run)
    }


def test_an_eval_added_after_the_run_is_scored_shown_and_ranked(auth_client, finished):
    world, run, template = finished
    metric, start = add_eval(auth_client, world, template)
    added = score(world, start)

    key = str(metric.id)
    assert item_scores(added) == {"a1": {key: 0.9}, "wrong": {key: 0.2}}
    # The scores are a run of their own; the finished run stays as it was sealed.
    run.refresh_from_db()
    assert run.evaluator_versions == []
    assert item_scores(run) == {"a1": {}, "wrong": {}}

    grid = auth_client.get(
        f"/model-hub/datasets/{world.dataset.id}/results/?runs={added.id}"
    )
    assert grid.status_code == 200, grid.data
    cells = [
        row["results"][str(added.id)]["scores"][key]
        for row in grid.data["result"]["rows"]
    ]
    assert {cell["status"] for cell in cells} == {"assessed"}
    assert sorted(cell["value"] for cell in cells) == [0.2, 0.9]

    runs = auth_client.get(
        f"/model-hub/datasets/{world.dataset.id}/runs/?include=metrics"
    )
    assert runs.status_code == 200, runs.data
    listed = {entry["run_id"]: entry for entry in runs.data["result"]["results"]}
    assert set(listed) == {str(run.id), str(added.id)}
    assert listed[str(added.id)]["metrics"][key] == {
        "value": pytest.approx(0.55),
        "n": 2,
        "rule": "assessed_trial_mean",
    }

    board = auth_client.post(
        "/model-hub/leaderboards/",
        {
            "name": "added_later",
            "dataset_ids": [str(world.dataset.id)],
            "columns": [{"key": key}],
        },
        format="json",
    )
    assert board.status_code == 200, board.data
    board = board.data["result"]
    (ranked,) = board["rows"]
    assert (ranked["run_id"], ranked["rank"]) == (str(added.id), 1)
    assert ranked["values"][key] == pytest.approx(0.55)
    # Only the run that made the outputs, which has no scores, is not ranked.
    assert [row["run_id"] for row in board["unranked"]] == [str(run.id)]
    assert board["left_out"] == {
        "no_value": 1,
        "not_finished": 0,
        "failed": 0,
        "stopped": 0,
    }


def test_add_user_eval_with_an_experiment_reaches_its_runs_too(auth_client, finished):
    world, run, template = finished
    with scoring_admitted() as start:
        response = auth_client.post(
            f"/model-hub/develops/{world.dataset.id}/add_user_eval/",
            {
                "name": "added_on_the_dataset_route",
                "template_id": str(template.id),
                "experiment_id": str(world.experiment.id),
                "config": {
                    "mapping": {
                        "output": "output",
                        "expected": str(world.columns["expected"].id),
                    }
                },
                "run": True,
            },
            format="json",
        )
        assert response.status_code == 200, response.data
    metric = UserEvalMetric.no_workspace_objects.get(name="added_on_the_dataset_route")
    added = score(world, start)

    key = str(metric.id)
    assert item_scores(added) == {"a1": {key: 0.9}, "wrong": {key: 0.2}}
    assert item_scores(run) == {"a1": {}, "wrong": {}}


def write_score_cells(world, metric, values):
    column = Column.no_workspace_objects.create(
        dataset=world.snapshot,
        name=f"{metric.name}-{world.output.name}",
        data_type="float",
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id=f"{world.variant.id}-{world.output.id}-sourceid-{metric.id}",
    )
    for cell in Cell.no_workspace_objects.filter(column=world.output):
        Cell.no_workspace_objects.create(
            dataset=world.snapshot,
            column=column,
            row_id=cell.row_id,
            value=str(values[cell.value]),
            value_infos='{"reason": "stored"}',
            status=CellStatus.PASS.value,
        )


def test_an_already_scored_eval_is_copied_when_it_joins_the_run(finished):
    world, run, template = finished
    metric = world.attach_eval(template)
    write_score_cells(world, metric, {"a1": 0.75, "wrong": 0.25})

    assert append_metric_to_recorded_runs(world.experiment, metric) == 1

    key = str(metric.id)
    assert item_scores(run) == {"a1": {key: 0.75}, "wrong": {key: 0.25}}
    # Again changes nothing: the scores are there.
    assert append_metric_to_recorded_runs(world.experiment, metric) == 0
    assert backfill_metric_scores(world.experiment, metric) == 0


def test_a_later_score_keeps_the_receipt_and_the_sealed_scores(
    organization, workspace, user, prompt_version
):
    dataset = make_dataset(organization, workspace, user)
    world = make_experiment(dataset, user, prompt_version)
    template = make_code_eval(organization, workspace)
    sealed = world.attach_eval(template, name="Sealed")
    run = world.record_run(["a1", "a2"], scores=[0.4, 0.6])
    later = world.attach_eval(template, name="Later")
    append_metric_to_recorded_runs(world.experiment, later)
    item = ExperimentRunItem.no_workspace_objects.get(run=run, output="a1")
    receipt = item.metadata["_futureagi_run_write"]["result_receipt"]
    row_id = Cell.no_workspace_objects.get(column=world.output, value="a1").row_id

    def sync(metric, value):
        return sync_native_eval_score_ref(
            source_configs={
                "experiment_id": str(world.experiment.id),
                "dataset_id": str(world.variant.id),
                "input": str(world.output.id),
            },
            user_eval_metric_id=metric.id,
            row_id=row_id,
            value=value,
            response={"reason": "judged"},
            status=CellStatus.PASS.value,
        )

    assert sync(later, "0.9") is True
    assert sync(later, "0.7") is True  # A re-run of the later eval replaces its own.
    assert sync(sealed, "0.1") is False  # The run's own score never changes.

    item.refresh_from_db()
    assert {ref["metric_id"]: ref["value"] for ref in item.score_refs} == {
        str(sealed.id): 0.4,
        str(later.id): 0.7,
    }
    assert item.metadata["_futureagi_run_write"]["result_receipt"] == receipt
    assert _digest(sealed_result(item)) == receipt["payload_hash"]
    # The worker's own retry is still the same receipt, another result is not.
    replay = {
        "item_id": item.id,
        "status": "completed",
        "receipt_key": receipt["receipt_key"],
        "organization_id": organization.id,
        "output": "a1",
        "score_refs": [item.score_refs[0]],
    }
    assert record_run_item_result(**replay).id == item.id
    with pytest.raises(RunWriteError):
        record_run_item_result(**{**replay, "output": "changed"})


def test_only_the_run_that_produced_the_scored_output_gets_the_score(finished):
    world, first, template = finished
    second = world.record_run(["a1", "right"])
    metric = world.attach_eval(template)
    # The column now holds the second run's outputs; the scores are of those.
    write_score_cells(world, metric, {"a1": 0.9, "right": 0.3})

    assert append_metric_to_recorded_runs(world.experiment, metric) == 2

    key = str(metric.id)
    assert item_scores(second) == {"a1": {key: 0.9}, "right": {key: 0.3}}
    assert item_scores(first) == {"a1": {key: 0.9}, "wrong": {}}


def test_a_twin_of_a_pinned_eval_keeps_the_runs_readable(
    auth_client, organization, workspace, user, prompt_version
):
    dataset = make_dataset(organization, workspace, user)
    world = make_experiment(dataset, user, prompt_version)
    template = make_code_eval(organization, workspace)
    world.attach_eval(template)
    run = world.record_run(["a1", "a2"], scores=[1, 1])
    twin = world.attach_eval(template)

    append_metric_to_recorded_runs(world.experiment, twin)

    response = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/results/?runs={run.id}"
    )
    assert response.status_code == 200, response.data
    run.refresh_from_db()
    assert len({pin["comparison"]["metric_id"] for pin in run.evaluator_versions}) == 2


@pytest.fixture
def later_on_three(
    auth_client, organization, workspace, user, prompt_version, monkeypatch, settings
):
    """Three finished experiments, two on one dataset, that then get one eval.

    Gives the runs that made the outputs and the runs that hold their scores.
    """
    run_code_evals_locally(monkeypatch, settings)
    template = make_code_eval(organization, workspace)
    shared = make_dataset(organization, workspace, user)
    other = make_dataset(organization, workspace, user)
    worlds = [
        make_experiment(dataset, user, prompt_version, name=name)
        for dataset, name in ((shared, "a"), (shared, "b"), (other, "c"))
    ]
    unscored = [
        world.record_run(outputs)
        for world, outputs in zip(
            worlds, (["a1", "a2"], ["a1", "wrong"], ["no", "wrong"]), strict=True
        )
    ]
    added = [add_eval(auth_client, world, template) for world in worlds]
    runs = [
        score(world, start) for world, (_, start) in zip(worlds, added, strict=True)
    ]
    return worlds, unscored, runs, [metric for metric, _ in added]


def test_an_eval_added_to_finished_experiments_keeps_one_valid_key(later_on_three):
    _, _, runs, metrics = later_on_three
    # Every experiment maps the evaluation to its own copy of the column.
    assert len({m.config["mapping"]["expected"] for m in metrics}) == 3
    key = str(metrics[0].id)

    saved = [_comparison(run.evaluator_versions[-1]) for run in runs]

    assert None not in saved
    assert [comparison["metric_id"] for comparison in saved] == [key] * 3
    assert saved[0]["identity"] == saved[1]["identity"] == saved[2]["identity"]
    assert [comparison_keys(run) for run in runs] == [
        {str(metric.id): key} for metric in metrics
    ]


def test_an_eval_added_to_finished_experiments_is_ranked_and_compared_as_one(
    auth_client, later_on_three
):
    worlds, unscored, runs, metrics = later_on_three
    key = str(metrics[0].id)
    datasets = [str(worlds[0].dataset.id), str(worlds[2].dataset.id)]
    pair = ",".join(str(run.id) for run in runs[:2])

    # "Rank by" offers the evaluation once on each dataset, under one key.
    for dataset_id, scored in zip(datasets, (runs[:2], runs[2:]), strict=True):
        catalog = auth_client.get(
            f"/model-hub/datasets/{dataset_id}/runs/?include=metrics"
        ).data["result"]
        (column,) = catalog["metric_defs"]
        assert column["key"] == key
        assert sorted(column["runs"]) == sorted(str(run.id) for run in scored)

    board = auth_client.post(
        "/model-hub/leaderboards/",
        {"name": "later", "dataset_ids": datasets, "columns": [{"key": key}]},
        format="json",
    )
    assert board.status_code == 200, board.data
    board = board.data["result"]
    assert [
        (row["run_id"], row["rank"], row["values"][key]) for row in board["rows"]
    ] == [
        (str(run.id), rank, pytest.approx(value))
        for run, rank, value in zip(runs, (1, 2, 3), (0.9, 0.55, 0.2), strict=True)
    ]
    # Only the runs that made the outputs, which have no scores, are not ranked.
    assert {row["run_id"] for row in board["unranked"]} == {
        str(run.id) for run in unscored
    }
    assert board["left_out"] == {
        "no_value": 3,
        "not_finished": 0,
        "failed": 0,
        "stopped": 0,
    }

    analysis = auth_client.get(
        f"/model-hub/datasets/{datasets[0]}/results/analysis/?runs={pair}"
    )
    assert analysis.status_code == 200, analysis.data
    analysis = analysis.data["result"]
    assert analysis["unshared_evaluators"] == []
    (metric,) = analysis["metrics"]
    assert metric["key"] == key
    assert [value["value"] for value in metric["per_run"]] == [
        pytest.approx(0.9),
        pytest.approx(0.55),
    ]

    # The strict grid needs equal evaluators, so a refused seal made it a 409.
    grid = auth_client.get(f"/model-hub/datasets/{datasets[0]}/results/?runs={pair}")
    assert grid.status_code == 200, grid.data
    assert sorted(
        tuple(row["results"][str(run.id)]["scores"][key]["value"] for run in runs[:2])
        for row in grid.data["result"]["rows"]
    ) == [(0.9, 0.2), (0.9, 0.9)]
