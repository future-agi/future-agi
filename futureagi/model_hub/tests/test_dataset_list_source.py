"""The dataset list says where each dataset came from."""

import pytest

from model_hub.models.develop_dataset import Dataset

pytestmark = pytest.mark.django_db

DATASETS = "/model-hub/develops/get-datasets/"


def _dataset(organization, workspace, user, name, source) -> Dataset:
    return Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
        source=source,
    )


def test_the_list_says_where_each_dataset_came_from(
    auth_client, organization, workspace, user
):
    _dataset(organization, workspace, user, "Hand-written cases", "build")
    _dataset(organization, workspace, user, "Observe sessions", "observe")

    response = auth_client.get(DATASETS)

    assert response.status_code == 200, response.content
    datasets = response.json()["result"]["datasets"]
    assert {
        row["name"]: row["source"]
        for row in datasets
        if row["name"] in ("Hand-written cases", "Observe sessions")
    } == {"Hand-written cases": "build", "Observe sessions": "observe"}
    assert all("updated_at" in row for row in datasets)
