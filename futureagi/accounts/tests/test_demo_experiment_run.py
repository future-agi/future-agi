"""The onboarding demo experiment is ranked by runs catalogues and leaderboards."""

from unittest.mock import patch

import pytest

from accounts.demo_experiment_run import demo_run_id, seed_demo_experiment_run
from accounts.models import Organization
from accounts.user_onboard import upload_demo_dataset
from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Cell, Dataset
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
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


def _built_in_versions():
    return EvalTemplateVersion.all_objects.filter(
        eval_template__eval_id__in=list(DEMO_EVAL_IDS)
    )


def _seed(organization, user):
    with patch("accounts.user_onboard.create_image_dataset"):
        upload_demo_dataset(str(organization.id), str(user.id))
    dataset = Dataset.no_workspace_objects.get(
        organization=organization, name="Demo-dataset", deleted=False
    )
    experiment = ExperimentsTable.no_workspace_objects.get(
        dataset=dataset, name="Response Generation"
    )
    return dataset, experiment


@pytest.fixture
def demo(organization, user, workspace):
    _system_templates()
    return _seed(organization, user)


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
    run = ExperimentRun.no_workspace_objects.get(pk=demo_run_id(experiment))
    assert run.experiment_id is None
    assert run.status == "completed"
    assert run.dataset_version.dataset_id == dataset.id
    assert run.evaluator_versions == []
    items = ExperimentRunItem.no_workspace_objects.filter(run=run)
    assert items.count() == 50
    from model_hub.services.dataset_version_table import _snapshot

    rows, columns, _splits, _config = _snapshot(run.dataset_version)
    assert len(rows) == 50
    assert len(columns) >= 1
    item = items.filter(status="completed").exclude(cost=None).first()
    assert item is not None
    assert item.cost is not None and item.cost > 0
    assert item.latency_ms is not None and item.latency_ms > 0
    assert item.token_usage is not None and item.token_usage["total_tokens"] > 0
    assert item.score_refs == []
    # The legacy rows that drive the Experiments tab are untouched, and hold the
    # scores of both built-in evaluators for every row.
    assert experiment.experiments_datasets.count() == 1
    assert experiment.user_eval_template_ids.count() == 2
    scores = Cell.no_workspace_objects.filter(
        dataset=dataset,
        column__source=SourceChoices.EXPERIMENT_EVALUATION.value,
        deleted=False,
    ).exclude(column__name__endswith="-reason")
    assert scores.exclude(value__isnull=True).exclude(value="").count() == 100


@pytest.mark.django_db
def test_seed_saves_no_version_on_the_built_in_evaluators(demo):
    """Every organization shares them: a saved version would change them for all."""
    _, experiment = demo
    owners = experiment.user_eval_template_ids.values_list("template__owner", flat=True)
    assert set(owners) == {"system"}
    assert not _built_in_versions().exists()


@pytest.mark.django_db
def test_a_version_of_another_organization_does_not_cost_the_demo_its_run(
    organization, user, workspace
):
    _system_templates()
    other = Organization.objects.create(name="Other organization")
    for eval_id in DEMO_EVAL_IDS:
        EvalTemplateVersion.objects.create(
            eval_template=EvalTemplate.no_workspace_objects.get(eval_id=eval_id),
            version_number=1,
            is_default=True,
            organization=other,
        )

    _, experiment = _seed(organization, user)

    run = ExperimentRun.no_workspace_objects.get(pk=demo_run_id(experiment))
    assert run.status == "completed"
    assert run.evaluator_versions == []
    assert _built_in_versions().count() == len(DEMO_EVAL_IDS)


@pytest.mark.django_db
def test_the_demo_experiment_page_keeps_its_scores(demo, auth_client):
    """An experiment without a run opens in the original view, read from /rows/."""
    _, experiment = demo
    url = f"/model-hub/experiments/v2/{experiment.id}/"
    response = auth_client.get(url)
    assert response.status_code == 200, response.content
    detail = response.json()["result"]
    assert detail["runs"] == []
    assert detail["runs_total"] == 0
    assert detail["runs_has_more"] is False

    response = auth_client.get(
        f"{url}rows/", {"current_page_index": 0, "page_size": 10}
    )
    assert response.status_code == 200, response.content
    grid = response.json()["result"]
    columns = {column["name"]: column for column in grid["column_config"]}
    assert len(grid["table"]) == 10
    for name in ("Answer Similarity", "Groundedness"):
        column = columns[f"{name}-Experiment-prompt1-o1-mini"]
        assert column["origin_type"] == "evaluation"
        assert all(row[column["id"]]["cell_value"] for row in grid["table"])


# The view of an experiment with a run shows only the evaluators the run pins.
@pytest.mark.django_db
@pytest.mark.parametrize(("own", "joins"), [(1, False), (2, True)])
def test_the_run_joins_the_experiment_only_with_every_evaluator(
    own, joins, organization, user, workspace
):
    _system_templates()
    with patch("accounts.user_onboard._seed_demo_run"):
        _, experiment = _seed(organization, user)
    template_ids = list(
        experiment.user_eval_template_ids.values_list("template_id", flat=True)
    )
    EvalTemplate.no_workspace_objects.filter(pk__in=template_ids[:own]).update(
        owner="user", organization=organization, workspace=None
    )

    run = seed_demo_experiment_run(experiment, user)

    assert run.status == "completed"
    assert len(run.evaluator_versions) == own
    assert run.experiment_id == (experiment.id if joins else None)
    assert not _built_in_versions().filter(eval_template__owner="system").exists()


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
    dataset, experiment = demo
    again = seed_demo_experiment_run(experiment, user)
    assert again.id == demo_run_id(experiment)
    runs = ExperimentRun.all_objects.filter(dataset_version__dataset=dataset)
    assert runs.count() == 1
    assert ExperimentRunItem.all_objects.filter(run=again).count() == 50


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
