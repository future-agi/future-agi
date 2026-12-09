"""A dataset optimisation row or eval that was refused unsent is stored as nothing.

An eval refused before anything was sent (its input too large to grade) has
no score. Stored as a row or an evaluation score it would read as a real 0,
so it gets no record: the trial's metadata notes a row with nothing graded,
the row's own metadata keeps an eval refused on a graded row, and the trial
listing returns both beside its table. A real 0 is still stored.
"""

import pytest
from rest_framework import status

from model_hub.models.dataset_optimization_trial import DatasetOptimizationTrial
from model_hub.models.dataset_optimization_trial_item import (
    DatasetOptimizationItemEvaluation,
    DatasetOptimizationTrialItem,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.utils.dataset_optimization import store_single_trial

REFUSAL = "far too long to grade"


@pytest.fixture
def auth_client(user, workspace, monkeypatch):
    from conftest import WorkspaceAwareAPIClient

    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **kw: None)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    yield client
    client.stop_workspace_injection()


@pytest.fixture
def run(db, organization, workspace):
    dataset = Dataset.objects.create(
        name="Not measured rows", organization=organization, workspace=workspace
    )
    column = Column.objects.create(
        name="Prompt output", dataset=dataset, data_type="text", source="OTHERS"
    )
    return OptimizeDataset.objects.create(
        name="Not measured rows",
        column=column,
        optimizer_algorithm=OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH,
        optimizer_config={"num_variations": 1},
        status=OptimizeDataset.StatusType.RUNNING,
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version="1.0",
    )


@pytest.fixture
def metrics(run, organization, workspace):
    """Three eval metrics, in the order the evaluator scores them."""
    made = []
    for name in ("first", "middle", "last"):
        template = EvalTemplate.objects.create(
            name=f"{name}-eval",
            organization=organization,
            workspace=workspace,
            criteria="Evaluate {{output}}",
            model="gpt-4o-mini",
        )
        made.append(
            UserEvalMetric.no_workspace_objects.create(
                name=f"{name} metric",
                organization=organization,
                workspace=workspace,
                template=template,
                dataset=run.column.dataset,
                config={"mapping": {"output": "output"}},
            )
        )
    return made


def _graded(*scores, refused_at=()):
    """A graded row: the direct evaluator's shape, refused evals in place."""
    individual = [
        (None, f"Not measured: eval {i} ({REFUSAL})")
        if i in refused_at
        else (score, f"scored {score}")
        for i, score in enumerate(scores)
    ]
    measured = [score for score, _ in individual if score is not None]
    metadata = {"input": {"q": "a"}, "output": "o", "individual_scores": individual}
    if refused_at:
        metadata["not_measured"] = [
            {"eval": f"eval {i}", "reason": REFUSAL, "position": i} for i in refused_at
        ]
    return {
        "score": sum(measured) / len(measured),
        "reason": "graded",
        "metadata": metadata,
        "measured": True,
    }


def _not_measured(evals=3):
    entries = [
        {"eval": f"eval {i}", "reason": REFUSAL, "position": i} for i in range(evals)
    ]
    return {
        "score": 0.0,
        "reason": f"Not measured: {REFUSAL}",
        "metadata": {
            "input": {"q": "too long"},
            "individual_scores": [(None, "Not measured") for _ in entries],
            "not_measured": entries,
        },
        "measured": False,
    }


def _store(run, metrics, rows, trial_number=1):
    return store_single_trial(
        optimization_run=run,
        trial_data={
            "prompt": "Answer",
            "average_score": 0.0,
            "individual_results": rows,
        },
        trial_number=trial_number,
        stepper_state={},
        user_eval_metrics=metrics,
    )


def _items(trial):
    return {item.row_id: item for item in trial.trial_items.all()}


@pytest.mark.django_db
def test_a_row_not_measured_gets_no_item_and_a_real_zero_is_still_stored(run, metrics):
    trial = _store(
        run, metrics, {"row-1": _graded(0.0, 0.0, 0.0), "row-2": _not_measured()}
    )

    items = _items(trial)
    assert set(items) == {"row-1"}
    assert items["row-1"].score == 0.0
    assert sorted(
        DatasetOptimizationItemEvaluation.objects.filter(
            trial_item=items["row-1"]
        ).values_list("score", flat=True)
    ) == [0.0, 0.0, 0.0]
    trial.refresh_from_db()
    assert trial.metadata["not_measured_rows"] == {
        "row-2": _not_measured()["metadata"]["not_measured"]
    }
    assert (trial.metadata["rows_run"], trial.metadata["rows_measured"]) == (2, 1)


@pytest.mark.django_db
def test_an_eval_refused_between_two_is_stored_against_neither(run, metrics):
    trial = _store(run, metrics, {"row-1": _graded(0.0, 0.5, 1.0, refused_at=(1,))})

    stored = {
        evaluation.eval_metric_id: evaluation.score
        for evaluation in DatasetOptimizationItemEvaluation.objects.filter(
            trial_item__trial=trial
        )
    }
    # The last eval's score stays with the last metric, not the middle one.
    assert stored == {metrics[0].id: 0.0, metrics[2].id: 1.0}
    item = _items(trial)["row-1"]
    assert item.metadata["not_measured"] == [
        {"eval": "eval 1", "reason": REFUSAL, "position": 1}
    ]


@pytest.mark.django_db
def test_a_score_of_none_without_a_mark_is_stored_as_before(run, metrics):
    row = _graded(1.0, 1.0)
    row["metadata"]["individual_scores"] = [(1.0, "scored"), (None, "no mark")]

    trial = _store(run, metrics, {"row-1": row})

    scores = DatasetOptimizationItemEvaluation.objects.filter(
        trial_item__trial=trial
    ).order_by("eval_metric__name")
    assert {e.eval_metric_id: e.score for e in scores} == {
        metrics[0].id: 1.0,
        metrics[1].id: 0.0,
    }


@pytest.mark.django_db
def test_two_stores_of_one_trial_keep_each_row_not_measured(run, metrics):
    _store(run, metrics, {"row-1": _graded(1.0, 1.0, 1.0), "row-2": _not_measured()})
    trial = _store(run, metrics, {"row-3": _not_measured()})

    trial.refresh_from_db()
    assert set(trial.metadata["not_measured_rows"]) == {"row-2", "row-3"}
    assert (trial.metadata["rows_run"], trial.metadata["rows_measured"]) == (3, 1)
    assert DatasetOptimizationTrial.objects.filter(optimization_run=run).count() == 1


@pytest.mark.django_db
def test_a_row_noted_then_graded_shows_its_item_and_no_note(run, metrics):
    _store(run, metrics, {"row-1": _not_measured()})
    trial = _store(run, metrics, {"row-1": _graded(1.0, 1.0, 1.0)})

    trial.refresh_from_db()
    assert set(_items(trial)) == {"row-1"}
    assert "not_measured_rows" not in trial.metadata
    assert (trial.metadata["rows_run"], trial.metadata["rows_measured"]) == (1, 1)


@pytest.mark.django_db
def test_the_listing_returns_what_was_not_measured_beside_an_unchanged_table(
    auth_client, run, metrics
):
    trial = _store(
        run,
        metrics,
        {"row-1": _graded(0.0, 0.5, 1.0, refused_at=(1,)), "row-2": _not_measured(1)},
    )
    item = DatasetOptimizationTrialItem.objects.get(trial=trial, row_id="row-1")

    response = auth_client.get(
        f"/model-hub/dataset-optimization/{run.id}/trial/{trial.id}/scenarios/"
    )

    assert response.status_code == status.HTTP_200_OK
    result = response.data["result"]
    assert [row["id"] for row in result["table"]] == [str(item.id)]
    assert set(result["table"][0]) == {
        "id",
        "input_text",
        "output_text",
        str(metrics[0].id),
        str(metrics[2].id),
    }
    assert result["not_measured"] == [
        {"id": str(item.id), "row_id": "row-1", "eval": "eval 1", "reason": REFUSAL},
        {"row_id": "row-2", "eval": "eval 0", "reason": REFUSAL},
    ]
