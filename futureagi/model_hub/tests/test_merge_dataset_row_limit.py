from unittest.mock import patch

import pytest
from rest_framework import status

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices


class _StubResourceCallLog:
    def __init__(self, initial_status="created"):
        self.status = initial_status
        self.saved_statuses = []

    def save(self):
        self.saved_statuses.append(self.status)


def _create_dataset(organization, workspace, name):
    dataset = Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
    )
    col = Column.objects.create(
        name="input",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.column_config = {str(col.id): {"is_visible": True}}
    dataset.save()
    return dataset, col


def _add_row(dataset, column, value, order=0):
    row = Row.objects.create(dataset=dataset, order=order)
    Cell.objects.create(dataset=dataset, column=column, row=row, value=value)
    return row


@pytest.mark.django_db
def test_merge_dataset_enforces_row_limit_before_mutating_target(
    auth_client, organization, workspace
):
    source, src_col = _create_dataset(organization, workspace, "Merge Source")
    extra_col = Column.objects.create(
        name="extra_from_source",
        dataset=source,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    source.column_order = [str(src_col.id), str(extra_col.id)]
    source.save()
    _add_row(source, src_col, "r1", order=0)
    _add_row(source, src_col, "r2", order=1)

    target, tgt_col = _create_dataset(organization, workspace, "Merge Target")
    _add_row(target, tgt_col, "existing", order=0)

    limit_log = _StubResourceCallLog(
        initial_status=APICallStatusChoices.RESOURCE_LIMIT.value
    )
    with patch(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        return_value=limit_log,
    ) as mock_log:
        response = auth_client.post(
            f"/model-hub/datasets/{source.id}/merge/",
            {"target_dataset_id": str(target.id), "selected_all_rows": True},
            format="json",
        )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    mock_log.assert_called_once()
    call_kwargs = mock_log.call_args.kwargs
    assert call_kwargs["api_call_type"] == APICallTypeChoices.ROW_ADD.value
    assert call_kwargs["config"] == {"total_rows": 3}
    assert Row.objects.filter(dataset=target, deleted=False).count() == 1
    assert not Column.objects.filter(
        dataset=target, name="extra_from_source", deleted=False
    ).exists()


@pytest.mark.django_db
def test_merge_dataset_records_row_add_usage_on_success(
    auth_client, organization, workspace
):
    source, src_col = _create_dataset(organization, workspace, "Merge Source OK")
    _add_row(source, src_col, "hello", order=0)
    _add_row(source, src_col, "world", order=1)

    target, tgt_col = _create_dataset(organization, workspace, "Merge Target OK")
    _add_row(target, tgt_col, "existing", order=0)

    ok_log = _StubResourceCallLog()
    with patch(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        return_value=ok_log,
    ) as mock_log:
        response = auth_client.post(
            f"/model-hub/datasets/{source.id}/merge/",
            {"target_dataset_id": str(target.id), "selected_all_rows": True},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK
    mock_log.assert_called_once()
    assert (
        mock_log.call_args.kwargs["api_call_type"] == APICallTypeChoices.ROW_ADD.value
    )
    assert mock_log.call_args.kwargs["config"] == {"total_rows": 3}
    assert ok_log.status == APICallStatusChoices.SUCCESS.value
    assert Row.objects.filter(dataset=target, deleted=False).count() == 3


@pytest.mark.django_db
def test_merge_dataset_rejects_same_source_and_target(
    auth_client, organization, workspace
):
    dataset, col = _create_dataset(organization, workspace, "Self Merge")
    _add_row(dataset, col, "row1", order=0)

    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/merge/",
        {"target_dataset_id": str(dataset.id), "selected_all_rows": True},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == 1
