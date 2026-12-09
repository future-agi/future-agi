"""Released SDKs read camelCase keys from the dataset name and create responses."""

from unittest.mock import patch

import pytest

from model_hub.models.develop_dataset import Dataset

pytestmark = pytest.mark.django_db

NAME = "Legacy SDK names"


@pytest.fixture
def dataset(user, workspace):
    return Dataset.objects.create(
        name=NAME,
        organization=user.organization,
        workspace=workspace,
        user=user,
    )


def _names(auth_client):
    response = auth_client.get(
        "/model-hub/develops/get-datasets-names/", {"search_text": NAME}
    )
    assert response.status_code == 200, response.data
    return response.data["result"]["datasets"]


def _create(auth_client, name):
    with (
        patch(
            "model_hub.views.datasets.create.empty_dataset."
            "log_and_deduct_cost_for_resource_request",
            None,
        ),
        patch(
            "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
            None,
        ),
    ):
        response = auth_client.post(
            "/model-hub/develops/create-empty-dataset/",
            {"new_dataset_name": name, "model_type": "GenerativeLLM"},
            format="json",
        )
    assert response.status_code == 200, response.data
    return response.data["result"]


def test_names_items_carry_camel_case_twins(auth_client, dataset):
    datasets = _names(auth_client)
    assert datasets
    for item in datasets:
        assert item["datasetId"] == item["dataset_id"]
        assert item["modelType"] == item["model_type"]


def test_create_empty_result_carries_camel_case_twins(auth_client):
    result = _create(auth_client, "Legacy SDK created")
    assert result["datasetId"] == result["dataset_id"]
    assert result["datasetName"] == result["dataset_name"]
    assert result["datasetModelType"] == result["dataset_model_type"]


def test_sdk_plain_dict_reads_do_not_raise(auth_client, dataset):
    datasets = _names(auth_client)
    assert datasets[0]["datasetId"] == str(dataset.id)
    assert datasets[0]["modelType"] == dataset.model_type
    result = _create(auth_client, "Legacy SDK parsed")
    assert result["datasetId"]
