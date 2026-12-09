"""Pickers never offer a quick test's hidden host or its run.

Try on one row runs on a hidden host experiment; like every experiment list,
the dataset-name picker and the remote-evaluator run picker leave it out.
"""

import uuid

import pytest

from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.services.remote_eval_runs import options

QUICK = {"kind": "quick_test"}


@pytest.fixture
def dataset(organization, workspace, user):
    return Dataset.no_workspace_objects.create(
        name="Picked rows",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )


@pytest.mark.django_db
def test_the_dataset_name_picker_leaves_out_quick_test_variants(
    auth_client, dataset, user
):
    visible = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Visible experiment"
    )
    # The picker lists the variant tables linked through experiments_datasets.
    visible.experiments_datasets.add(
        ExperimentDatasetTable.no_workspace_objects.create(
            experiment=visible, name="Visible variant"
        )
    )
    host = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Quick test 1a2b", run_metadata=QUICK
    )
    host.experiments_datasets.add(
        ExperimentDatasetTable.no_workspace_objects.create(
            experiment=host, name="Quick variant"
        )
    )
    response = auth_client.get(
        "/model-hub/develops/get-datasets-names/", {"include_experiments": "true"}
    )
    assert response.status_code == 200, response.content
    names = [entry["name"] for entry in response.json()["result"]["datasets"]]
    assert "Visible variant" in names
    assert "Quick variant" not in names


@pytest.mark.django_db
def test_remote_evaluator_run_options_leave_out_quick_tests(
    organization, workspace, dataset, user
):
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    host = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Quick test 1a2b", run_metadata=QUICK
    )
    runs = {
        "visible": ExperimentRun.no_workspace_objects.create(
            dataset_version=version, status="completed"
        ),
        "quick": ExperimentRun.no_workspace_objects.create(
            dataset_version=version,
            experiment=host,
            status="completed",
            metadata=QUICK,
        ),
    }
    for run in runs.values():
        ExperimentRunItem.no_workspace_objects.create(
            run=run, example_id=uuid.uuid4(), status="completed", output="answer"
        )
    offered = [
        entry["run_id"]
        for group in options(organization.id, workspace.id)
        for entry in group["runs"]
    ]
    assert offered == [str(runs["visible"].id)]
