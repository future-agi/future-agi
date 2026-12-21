"""A synthetic dataset's table reports its generation progress and status."""

import uuid

import pytest
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.integration,
    pytest.mark.api,
]


@pytest.fixture
def table_client(organization, workspace, user, settings):
    settings.DEBUG = False
    key = OrgApiKey.objects.create(
        name="Synthetic dataset key",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
        api_key=uuid.uuid4().hex,
        secret_key=uuid.uuid4().hex,
    )
    client = APIClient(raise_request_exception=False)
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.mark.parametrize(
    ("progress", "expected_status"),
    [(40.0, "running"), (100.0, "completed")],
    ids=["running", "completed"],
)
def test_synthetic_dataset_table_reports_generation_progress(
    table_client, organization, workspace, mocker, progress, expected_status
):
    dataset = Dataset.objects.create(
        name="Synthetic generated dataset",
        organization=organization,
        workspace=workspace,
        synthetic_dataset_config={"num_rows": 10},
    )
    column = Column.objects.create(
        dataset=dataset,
        name="payload",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=column, row=row, value="generated")
    manager = mocker.patch(
        "model_hub.views.develop_dataset.SyntheticTaskManager"
    ).return_value
    manager.get_task_info.return_value = {"status": "running"}
    manager.get_progress.return_value = progress
    manager.operation_regenerate_key.return_value = False

    response = table_client.get(f"/model-hub/develops/{dataset.id}/get-dataset-table/")

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["synthetic_dataset"] is True
    assert result["synthetic_dataset_percentage"] == progress
    assert result["synthetic_dataset_status"] == expected_status
    assert result["synthetic_dataset_error"] is None
    manager.get_progress.assert_called_once_with(
        dataset_id=str(dataset.id), request_uuid=None
    )
