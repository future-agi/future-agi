"""Adding traces whose IDs are all unknown says so."""

import uuid

import pytest
from rest_framework import status

from model_hub.models.choices import DatasetSourceChoices, ModelTypes
from model_hub.models.develop_dataset import Dataset


@pytest.mark.e2e
@pytest.mark.django_db
@pytest.mark.parametrize("ids", ["trace_ids", "span_ids"])
@pytest.mark.parametrize("target", ["new", "existing"])
def test_unknown_ids_are_named_as_the_reason(
    auth_client, organization, workspace, target, ids
):
    column = {"col_name": "input", "span_field": "input", "data_type": "text"}
    payload = {ids: [str(uuid.uuid4())], "bulk_sync": True}
    name = f"Unknown {uuid.uuid4().hex[:8]}"
    if target == "new":
        payload |= {"new_dataset_name": name, "mapping_config": [column]}
    else:
        dataset = Dataset.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            source=DatasetSourceChoices.BUILD.value,
        )
        payload |= {"dataset_id": str(dataset.id), "new_mapping_config": [column]}

    response = auth_client.post(
        f"/tracer/dataset/add_to_{target}_dataset/", payload, format="json"
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    assert "None of these traces, spans or sessions was found" in str(response.json())
    assert "cannot be null" not in str(response.json())
