"""The onboarding demo experiment is ranked by runs catalogues and leaderboards."""

from unittest.mock import patch

import pytest

from accounts.demo_experiment_run import demo_run_id, seed_demo_experiment_run
from accounts.user_onboard import upload_demo_dataset
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)

DEMO_EVAL_IDS = {57: "answer_similarity", 47: "groundedness", 66: "factual_accuracy"}


def _system_templates():
    for eval_id, name in DEMO_EVAL_IDS.items():
        if not EvalTemplate.no_workspace_objects.filter(eval_id=eval_id).exists():
            EvalTemplate.no_workspace_objects.create(
                name=name,
                eval_id=eval_id,
                owner="system",
                organization=None,
                workspace=None,
                config={},
            )


@pytest.fixture
def demo(organization, user, workspace):
    _system_templates()
    with patch("accounts.user_onboard.create_image_dataset"):
        upload_demo_dataset(str(organization.id), str(user.id))
    dataset = Dataset.no_workspace_objects.get(
        organization=organization, name="Demo-dataset", deleted=False
    )
    experiment = ExperimentsTable.no_workspace_objects.get(
        dataset=dataset, name="Response Generation"
    )
    return dataset, experiment


def _board(auth_client, dataset_id, key="ops:cost"):
    response = auth_client.post(
        "/model-hub/leaderboards/",
        {
            "name": "Cost board",
            "dataset_ids": [str(dataset_id)],
            "columns": [{"key": key}],
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    body = response.json()
    return body.get("result", body)


@pytest.mark.django_db
def test_seed_records_a_completed_run_for_the_demo_experiment(demo):
    dataset, experiment = demo
    run = ExperimentRun.no_workspace_objects.get(experiment=experiment)
    assert run.id == demo_run_id(experiment)
    assert run.status == "completed"
    assert run.dataset_version.dataset_id == dataset.id
    assert len(run.evaluator_versions) == 2
    items = ExperimentRunItem.no_workspace_objects.filter(run=run)
    assert items.count() == 50
    item = items.filter(status="completed").exclude(cost=None).first()
    assert item is not None
    assert item.cost is not None and item.cost > 0
    assert item.latency_ms is not None and item.latency_ms > 0
    assert isinstance(item.token_usage, dict) and item.token_usage["total_tokens"] > 0
    assert {ref["status"] for ref in item.score_refs} == {"assessed"}
    # The legacy rows that drive the Experiments tab are untouched.
    assert experiment.experiments_datasets.count() == 1


@pytest.mark.django_db
def test_runs_endpoint_returns_the_seeded_run(demo, auth_client):
    dataset, experiment = demo
    response = auth_client.get(f"/model-hub/datasets/{dataset.id}/runs/")
    assert response.status_code == 200, response.content
    body = response.json()
    body = body.get("result", body)
    ids = [run["run_id"] for run in body["results"]]
    assert str(demo_run_id(experiment)) in ids


@pytest.mark.django_db
def test_cost_leaderboard_ranks_the_demo_run(demo, auth_client):
    dataset, experiment = demo
    board = _board(auth_client, dataset.id)
    assert len(board["rows"]) >= 1
    assert board["rows"][0]["rank"] == 1
    assert board["rows"][0]["run_id"] == str(demo_run_id(experiment))
    assert board["rows"][0]["values"]["ops:cost"] > 0
    assert board["empty_reason"] is None


@pytest.mark.django_db
def test_seeding_twice_keeps_one_run(demo, user):
    _, experiment = demo
    again = seed_demo_experiment_run(experiment, user)
    assert again.id == demo_run_id(experiment)
    assert ExperimentRun.all_objects.filter(experiment=experiment).count() == 1
    assert ExperimentRunItem.all_objects.filter(run=again).count() == 50


@pytest.mark.django_db
def test_failed_run_seed_keeps_demo_dataset(organization, user, workspace):
    _system_templates()
    with (
        patch("accounts.user_onboard.create_image_dataset"),
        patch(
            "accounts.demo_experiment_run.seed_demo_experiment_run",
            side_effect=RuntimeError("boom"),
        ),
    ):
        upload_demo_dataset(str(organization.id), str(user.id))
    dataset = Dataset.no_workspace_objects.get(
        organization=organization, name="Demo-dataset", deleted=False
    )
    experiment = ExperimentsTable.no_workspace_objects.get(
        dataset=dataset, name="Response Generation"
    )
    assert ExperimentRun.all_objects.filter(experiment=experiment).count() == 0


@pytest.mark.django_db
def test_legacy_only_dataset_explains_the_empty_board(
    auth_client, organization, user, workspace
):
    dataset = Dataset.no_workspace_objects.create(
        name="Old experiments",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Pre-runs experiment"
    )
    board = _board(auth_client, dataset.id)
    assert board["rows"] == [] and board["unranked"] == []
    assert board["empty_reason"] == "legacy_only"


@pytest.mark.django_db
def test_dataset_without_experiments_reports_no_runs(
    auth_client, organization, user, workspace
):
    dataset = Dataset.no_workspace_objects.create(
        name="Fresh dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    board = _board(auth_client, dataset.id)
    assert board["empty_reason"] == "no_runs"


def test_runs_that_match_nothing_report_filter_mismatch():
    from model_hub.services.leaderboards import empty_reason

    runs = [{"run_id": "r1", "status": "running"}]
    assert empty_reason([{"id": "d"}], runs, [], []) == "filter_mismatch"
    assert empty_reason([{"id": "d"}], runs, [{"run_id": "r1"}], []) is None
