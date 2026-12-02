"""update_cell_value/ only edits a cell whose row and column belong to the
dataset named in the URL."""

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row


def _make_text_dataset(name, organization, workspace, value):
    dataset = Dataset.objects.create(
        name=name, organization=organization, workspace=workspace
    )
    column = Column.objects.create(
        name="answer",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=1)
    cell = Cell.objects.create(dataset=dataset, row=row, column=column, value=value)
    return dataset, row, column, cell


@pytest.fixture
def two_datasets(organization, workspace):
    first = _make_text_dataset("Dataset A", organization, workspace, "a-original")
    second = _make_text_dataset("Dataset B", organization, workspace, "b-original")
    return first, second


@pytest.fixture
def other_org_dataset(user):
    other_org = Organization.objects.create(name="Second organization")
    other_workspace = Workspace.no_workspace_objects.create(
        name="Second organization workspace",
        organization=other_org,
        created_by=user,
        is_default=True,
        is_active=True,
    )
    return _make_text_dataset(
        "Dataset in second organization", other_org, other_workspace, "c-original"
    )


def _edit(auth_client, dataset, row, column, new_value="corrected"):
    return auth_client.post(
        f"/model-hub/develops/{dataset.id}/update_cell_value/",
        {
            "row_id": str(row.id),
            "column_id": str(column.id),
            "new_value": new_value,
        },
        format="json",
    )


def _value(cell):
    cell.refresh_from_db()
    return cell.value


def test_matching_ids_update_only_the_addressed_cell(auth_client, two_datasets):
    (ds_a, row_a, col_a, cell_a), (_ds_b, _row_b, _col_b, cell_b) = two_datasets

    response = _edit(auth_client, ds_a, row_a, col_a)

    assert response.status_code == status.HTTP_200_OK
    assert _value(cell_a) == "corrected"
    assert _value(cell_b) == "b-original"


def test_cell_ids_from_another_dataset_are_rejected(auth_client, two_datasets):
    (ds_a, _row_a, _col_a, cell_a), (_ds_b, row_b, col_b, cell_b) = two_datasets

    response = _edit(auth_client, ds_a, row_b, col_b)

    assert response.status_code in (
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_404_NOT_FOUND,
    )
    assert _value(cell_a) == "a-original"
    assert _value(cell_b) == "b-original"


def test_row_and_column_from_different_datasets_are_rejected(auth_client, two_datasets):
    (ds_a, row_a, _col_a, cell_a), (_ds_b, _row_b, col_b, cell_b) = two_datasets

    response = _edit(auth_client, ds_a, row_a, col_b)

    assert response.status_code in (
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_404_NOT_FOUND,
    )
    assert _value(cell_a) == "a-original"
    assert _value(cell_b) == "b-original"


def test_cell_ids_from_another_organization_are_rejected(
    auth_client, two_datasets, other_org_dataset
):
    (ds_a, _row_a, _col_a, cell_a), _second = two_datasets
    _ds_c, row_c, col_c, cell_c = other_org_dataset

    response = _edit(auth_client, ds_a, row_c, col_c)

    assert response.status_code in (
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_404_NOT_FOUND,
    )
    assert _value(cell_a) == "a-original"
    assert _value(cell_c) == "c-original"


def test_dataset_in_another_organization_is_not_found(auth_client, other_org_dataset):
    ds_c, row_c, col_c, cell_c = other_org_dataset

    response = _edit(auth_client, ds_c, row_c, col_c)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert _value(cell_c) == "c-original"
