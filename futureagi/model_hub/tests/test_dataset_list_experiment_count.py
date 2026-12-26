"""The dataset list counts the experiments people can see on each dataset.

The delete window names this number, because deleting a dataset deletes its
experiments with it. A quick test runs on a hidden host experiment that is in
no experiment list, so the number leaves it out. The list also sorts by its
Updated column.
"""

import json
from datetime import timedelta

import pytest
from django.utils import timezone

from model_hub.models.choices import DatasetSourceChoices, StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable

pytestmark = pytest.mark.django_db

DATASETS = "/model-hub/develops/get-datasets/"
DELETE = "/model-hub/develops/delete_dataset/"


def _dataset(organization, workspace, user, name) -> Dataset:
    return Dataset.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
        source=DatasetSourceChoices.BUILD.value,
    )


def _experiment(dataset, name, **extra) -> ExperimentsTable:
    return ExperimentsTable.no_workspace_objects.create(
        name=name,
        dataset=dataset,
        status=StatusType.COMPLETED.value,
        prompt_config=[],
        **extra,
    )


def _counts(client) -> dict[str, int]:
    response = client.get(DATASETS)
    assert response.status_code == 200, response.content
    return {
        row["name"]: row["number_of_experiments"]
        for row in response.json()["result"]["datasets"]
    }


def test_quick_tests_are_not_counted_as_experiments(
    auth_client, organization, workspace, user
):
    used = _dataset(organization, workspace, user, "Used by an experiment")
    tried = _dataset(organization, workspace, user, "Only tried on one row")
    _experiment(used, "Prompt v2")
    _experiment(used, "Other metadata", run_metadata={"source": "sdk"})
    _experiment(used, "Try on one row", run_metadata={"kind": "quick_test"})
    _experiment(tried, "Try on one row", run_metadata={"kind": "quick_test"})

    counts = _counts(auth_client)

    assert counts["Used by an experiment"] == 2
    assert counts["Only tried on one row"] == 0


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        ("ascending", ["Oldest change", "Middle change", "Newest change"]),
        ("descending", ["Newest change", "Middle change", "Oldest change"]),
    ],
)
def test_the_list_sorts_by_the_last_change(
    auth_client, organization, workspace, user, order, expected
):
    # Created in another order than they changed in, so neither the creation
    # time nor the name gives the expected order.
    now = timezone.now()
    for name, days_ago in (
        ("Middle change", 2),
        ("Newest change", 1),
        ("Oldest change", 3),
    ):
        dataset = _dataset(organization, workspace, user, name)
        Dataset.no_workspace_objects.filter(id=dataset.id).update(
            updated_at=now - timedelta(days=days_ago)
        )

    response = auth_client.get(
        DATASETS, {"sort": json.dumps([{"column_id": "updated_at", "type": order}])}
    )

    assert response.status_code == 200, response.content
    names = [row["name"] for row in response.json()["result"]["datasets"]]
    assert [name for name in names if name.endswith(" change")] == expected


def test_a_dataset_is_deleted_together_with_its_experiments(
    auth_client, organization, workspace, user
):
    dataset = _dataset(organization, workspace, user, "Used by an experiment")
    experiment = _experiment(dataset, "Prompt v2")
    quick_test = _experiment(
        dataset, "Try on one row", run_metadata={"kind": "quick_test"}
    )

    response = auth_client.delete(
        DELETE, {"dataset_ids": [str(dataset.id)]}, format="json"
    )

    assert response.status_code == 200, response.content
    assert Dataset.all_objects.get(id=dataset.id).deleted is True
    for host in (experiment, quick_test):
        assert ExperimentsTable.all_objects.get(id=host.id).deleted is True
    assert "Used by an experiment" not in _counts(auth_client)
