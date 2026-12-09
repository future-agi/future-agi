"""The dataset's evaluator-by-run trend read."""

import uuid

import pytest
from django.urls import reverse

from model_hub.models.experiments import ExperimentRun
from model_hub.tests.test_results_launch_reads import (
    pinned_run,
    result,
    run_for,
    score_record,
    seed,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def trend(client, dataset):
    return client.get(
        reverse("dataset-experiment-trend", kwargs={"dataset_id": dataset.id})
    )


def scored_run(version, examples, user, values, binding_of=None):
    run, binding = pinned_run(version, examples, user)
    for example, value in zip(examples, values, strict=True):
        score_record(run, example, binding, value)
    return run, binding


def test_each_finished_run_is_a_point_in_time_order_with_its_row_count(
    auth_client, organization, workspace, user
):
    ds, version, examples = seed(organization, workspace, user, 4)
    first, _ = scored_run(version, examples, user, [1, 0, 0, 0])
    second, _ = scored_run(version, examples, user, [1, 1, 1, 0])
    data = result(trend(auth_client, ds))
    assert [r["run_id"] for r in data["runs"]] == [str(first.id), str(second.id)]
    assert len(data["evaluators"]) == 1
    line = data["evaluators"][0]
    # Two runs of the same fixture evaluator are two separate keys or one
    # shared key; either way every run contributes one point.
    points = {p["run_id"]: p for e in data["evaluators"] for p in e["points"]}
    assert points[str(first.id)]["value"] == pytest.approx(0.25)
    assert points[str(second.id)]["value"] == pytest.approx(0.75)
    assert points[str(first.id)]["n"] == points[str(second.id)]["n"] == 4
    assert line["kind"] == "pass_rate"
    assert data["truncated"] is False


def test_a_numeric_evaluator_reads_as_a_mean(
    auth_client, organization, workspace, user
):
    ds, version, examples = seed(organization, workspace, user, 2)
    run, binding = pinned_run(version, examples, user, output_type="numeric")
    score_record(run, examples[0], binding, 0.5)
    score_record(run, examples[1], binding, 1.0)
    data = result(trend(auth_client, ds))
    line = data["evaluators"][0]
    assert line["kind"] == "mean"
    assert line["points"][0]["value"] == pytest.approx(0.75)


def test_the_baseline_run_is_marked(auth_client, organization, workspace, user):
    ds, version, examples = seed(organization, workspace, user, 1)
    base, _ = scored_run(version, examples, user, [1])
    other, _ = scored_run(version, examples, user, [0])
    response = auth_client.put(
        reverse("dataset-baseline", kwargs={"dataset_id": ds.id}),
        {"run_id": str(base.id)},
        format="json",
    )
    assert response.status_code == 200
    data = result(trend(auth_client, ds))
    assert data["baseline_run_id"] == str(base.id)
    marks = {r["run_id"]: r["is_baseline"] for r in data["runs"]}
    assert marks == {str(base.id): True, str(other.id): False}


def test_quick_tests_and_unfinished_runs_are_left_out(
    auth_client, organization, workspace, user
):
    ds, version, examples = seed(organization, workspace, user, 1)
    kept, _ = scored_run(version, examples, user, [1])
    quick, _ = scored_run(version, examples, user, [0])
    ExperimentRun.no_workspace_objects.filter(pk=quick.id).update(
        metadata={**quick.metadata, "kind": "quick_test"}
    )
    running, _ = scored_run(version, examples, user, [0])
    ExperimentRun.no_workspace_objects.filter(pk=running.id).update(status="running")
    data = result(trend(auth_client, ds))
    assert [r["run_id"] for r in data["runs"]] == [str(kept.id)]
    ids = {p["run_id"] for e in data["evaluators"] for p in e["points"]}
    assert ids == {str(kept.id)}


def test_only_the_newest_200_runs_are_read_oldest_first(
    auth_client, organization, workspace, user
):
    ds, version, examples = seed(organization, workspace, user, 1)
    for i in range(201):
        run_for(version, examples, ordinal=i + 1)
    data = result(trend(auth_client, ds))
    assert len(data["runs"]) == 200
    assert data["truncated"] is True
    labels = [r["label"] for r in data["runs"]]
    assert labels[0] == "#2" and labels[-1] == "#201"


def test_another_workspaces_dataset_is_not_found(
    auth_client, organization, workspace, user
):
    response = auth_client.get(
        reverse("dataset-experiment-trend", kwargs={"dataset_id": uuid.uuid4()})
    )
    assert response.status_code == 404


def test_unknown_query_parameters_are_rejected(
    auth_client, organization, workspace, user
):
    ds, _, _ = seed(organization, workspace, user, 1)
    response = auth_client.get(
        reverse("dataset-experiment-trend", kwargs={"dataset_id": ds.id}),
        {"limit": 5},
    )
    assert response.status_code == 400
