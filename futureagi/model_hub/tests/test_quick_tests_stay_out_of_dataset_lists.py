"""The dataset list and its derived datasets never show a quick test's variant.

Try on one row runs on a hidden host experiment, which adds a variant table of
its own; like every experiment list, these leave it out.
"""

import pytest

from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable


@pytest.fixture
def dataset(organization, workspace, user):
    return Dataset.no_workspace_objects.create(
        name="Listed rows",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )


@pytest.fixture
def variants(dataset, user):
    visible = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Visible experiment"
    )
    ExperimentDatasetTable.no_workspace_objects.create(
        experiment=visible, name="Visible variant"
    )
    host = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset,
        user=user,
        name="Quick test 1a2b",
        run_metadata={"kind": "quick_test"},
    )
    ExperimentDatasetTable.no_workspace_objects.create(
        experiment=host, name="Quick variant"
    )


@pytest.mark.django_db
def test_derived_datasets_leave_out_quick_test_variants(auth_client, dataset, variants):
    response = auth_client.get(
        f"/model-hub/develops/get-derived-datasets/{dataset.id}/"
    )
    assert response.status_code == 200, response.content
    assert [entry["name"] for entry in response.json()["result"]] == ["Visible variant"]


@pytest.mark.django_db
def test_the_dataset_list_counts_only_visible_variants(auth_client, dataset, variants):
    response = auth_client.get(
        "/model-hub/develops/get-datasets/", {"search_text": "Listed rows"}
    )
    assert response.status_code == 200, response.content
    listed = {entry["id"]: entry for entry in response.json()["result"]["datasets"]}
    assert listed[str(dataset.id)]["derived_datasets"] == 1
