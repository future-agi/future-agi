"""GET /model-hub/develops/get-datasets-names/ list item fields.

The dataset pickers and the dataset kind reader (task suites, conversation
datasets, the task-suite environment) read ``kind`` and ``environment`` from
this list, and released SDKs read the camelCase ``datasetId`` / ``modelType``
keys. Quick-test host experiments stay out of the experiment entries, and no
other organization's dataset is ever listed.
"""

import pytest

from accounts.models import Organization
from model_hub.models.choices import DatasetSourceChoices, StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable

URL = "/model-hub/develops/get-datasets-names/"


def _dataset(organization, workspace, name, **extra):
    return Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
        **extra,
    )


def _experiment(dataset, name, run_name, **extra):
    experiment = ExperimentsTable.no_workspace_objects.create(
        name=name,
        dataset=dataset,
        status=StatusType.COMPLETED.value,
        prompt_config=[],
        **extra,
    )
    run = ExperimentDatasetTable.no_workspace_objects.create(
        name=run_name, status=StatusType.COMPLETED.value, experiment=experiment
    )
    experiment.experiments_datasets.add(run)
    return experiment, run


def _items(response):
    assert response.status_code == 200, response.content
    return {item["name"]: item for item in response.json()["result"]["datasets"]}


@pytest.mark.django_db
def test_names_list_carries_kind_environment_and_sdk_aliases(
    auth_client, organization, workspace
):
    suite = _dataset(
        organization,
        workspace,
        "Agent tasks",
        metadata={"kind": "task_suite"},
        dataset_config={"environment": {"image": "python:3.12-slim"}},
    )
    plain = _dataset(organization, workspace, "Support tickets")
    excluded = _dataset(organization, workspace, "Excluded tickets")

    items = _items(auth_client.get(URL, {"excluded_dataset": str(excluded.id)}))

    assert set(items) == {"Agent tasks", "Support tickets"}
    task = items["Agent tasks"]
    assert task["dataset_id"] == str(suite.id)
    assert task["kind"] == "task_suite"
    assert task["environment"] == {"image": "python:3.12-slim"}
    assert task["row_count"] == 0
    assert task["datasetId"] == task["dataset_id"]
    assert task["modelType"] == task["model_type"] == suite.model_type
    rows = items["Support tickets"]
    assert rows["dataset_id"] == str(plain.id)
    assert rows["kind"] == "rows"
    assert rows["environment"] is None


@pytest.mark.django_db
def test_names_list_reads_malformed_stored_extras_as_defaults(
    auth_client, organization, workspace
):
    _dataset(
        organization,
        workspace,
        "Odd metadata",
        metadata=["not", "an", "object"],
        dataset_config={"environment": "python:3.12-slim"},
    )
    _dataset(
        organization,
        workspace,
        "Blank kind",
        metadata={"kind": ""},
        dataset_config=None,
    )

    items = _items(auth_client.get(URL))

    for name in ("Odd metadata", "Blank kind"):
        assert items[name]["kind"] == "rows"
        assert items[name]["environment"] is None


@pytest.mark.django_db
def test_names_list_hides_quick_test_hosts_from_experiment_entries(
    auth_client, organization, workspace
):
    dataset = _dataset(organization, workspace, "Support tickets")
    _, kept = _experiment(dataset, "Prompt v2", "prompt-v2-gpt-4o")
    _experiment(
        dataset,
        "Quick test host",
        "quick-test-run",
        run_metadata={"kind": "quick_test"},
    )

    items = _items(auth_client.get(URL, {"include_experiments": "true"}))

    assert "quick-test-run" not in items
    entry = items["prompt-v2-gpt-4o"]
    assert entry["dataset_id"] == str(kept.id)
    assert entry["datasetId"] == str(kept.id)
    assert "modelType" not in entry


@pytest.mark.django_db
def test_names_list_never_lists_another_organizations_datasets(
    auth_client, organization, workspace
):
    _dataset(organization, workspace, "Own tasks", metadata={"kind": "task_suite"})
    other_org = Organization.objects.create(name="Other Names Organization")
    foreign = _dataset(
        other_org,
        None,
        "Foreign tasks",
        metadata={"kind": "task_suite"},
        dataset_config={"environment": {"image": "foreign:latest"}},
    )
    _experiment(foreign, "Foreign experiment", "foreign-run")

    listed = _items(auth_client.get(URL, {"include_experiments": "true"}))
    searched = _items(auth_client.get(URL, {"search_text": "Foreign"}))

    assert set(listed) == {"Own tasks"}
    assert searched == {}
    assert str(foreign.id) not in {item["dataset_id"] for item in listed.values()}
