"""A cell edit applies only to the dataset named in the URL."""

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.utils.error_codes import get_error_message


def _make_cell(workspace, name):
    dataset = Dataset.objects.create(
        name=name, organization=workspace.organization, workspace=workspace
    )
    row = Row.objects.create(dataset=dataset, order=1)
    column = Column.objects.create(
        dataset=dataset,
        name="answer",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    return Cell.objects.create(dataset=dataset, row=row, column=column, value=name)


@pytest.fixture
def cell(workspace):
    return _make_cell(workspace, "Alder")


@pytest.fixture
def other_cell(workspace):
    return _make_cell(workspace, "Birch")


@pytest.fixture(params=("other_workspace", "other_organization"))
def outside_cell(request, user, organization):
    if request.param == "other_organization":
        organization = Organization.objects.create(name="Juniper")
    workspace = Workspace.objects.create(
        name="Grove", organization=organization, created_by=user
    )
    return _make_cell(workspace, "Cedar")


def _edit(client, dataset_id, row_id, column_id):
    return client.post(
        f"/model-hub/develops/{dataset_id}/update_cell_value/",
        {"row_id": str(row_id), "column_id": str(column_id), "new_value": "Edited"},
        format="json",
    )


def _assert_not_found(response, message_key, *cells):
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.data["message"] == get_error_message(message_key)
    for cell in cells:
        original = cell.value
        cell.refresh_from_db()
        assert cell.value == original


def test_dataset_must_be_visible(auth_client, outside_cell):
    response = _edit(
        auth_client,
        outside_cell.dataset_id,
        outside_cell.row_id,
        outside_cell.column_id,
    )

    _assert_not_found(response, "DATASET_NOT_FOUND", outside_cell)


@pytest.mark.parametrize("missing", ("absent", "deleted"))
def test_dataset_must_exist(auth_client, cell, missing):
    dataset_id = cell.dataset_id
    if missing == "deleted":
        cell.dataset.delete()
    else:
        dataset_id = "00000000-0000-4000-8000-000000000001"

    response = _edit(auth_client, dataset_id, cell.row_id, cell.column_id)

    _assert_not_found(response, "DATASET_NOT_FOUND", cell)


def test_outside_cell_is_not_in_visible_dataset(auth_client, cell, outside_cell):
    response = _edit(
        auth_client, cell.dataset_id, outside_cell.row_id, outside_cell.column_id
    )

    _assert_not_found(response, "CELL_NOT_FOUND", cell, outside_cell)


@pytest.mark.parametrize("mixed_pair", (False, True), ids=("other_cell", "mixed_pair"))
def test_cell_must_match_within_dataset(auth_client, cell, other_cell, mixed_pair):
    row_id = cell.row_id if mixed_pair else other_cell.row_id
    response = _edit(auth_client, cell.dataset_id, row_id, other_cell.column_id)

    _assert_not_found(response, "CELL_NOT_FOUND", cell, other_cell)


@pytest.mark.parametrize("link", ("row", "column", "cell"))
def test_recorded_dataset_links_must_agree(auth_client, cell, other_cell, link):
    dataset_id = cell.dataset_id
    record = {"row": cell.row, "column": cell.column, "cell": cell}[link]
    record.dataset = other_cell.dataset
    record.save(update_fields=["dataset"])

    response = _edit(auth_client, dataset_id, cell.row_id, cell.column_id)

    _assert_not_found(response, "CELL_NOT_FOUND", cell, other_cell)


def test_deleted_column_is_not_found(auth_client, cell):
    cell.column.delete()

    response = _edit(auth_client, cell.dataset_id, cell.row_id, cell.column_id)

    _assert_not_found(response, "CELL_NOT_FOUND", cell)


@pytest.mark.parametrize("cell_link", (False, True))
@pytest.mark.parametrize("column_link", (False, True))
def test_row_dataset_allows_optional_links(
    auth_client, cell, other_cell, cell_link, column_link
):
    dataset_id = cell.dataset_id
    if not cell_link:
        cell.dataset = None
        cell.save(update_fields=["dataset"])
    if not column_link:
        cell.column.dataset = None
        cell.column.save(update_fields=["dataset"])

    response = _edit(auth_client, other_cell.dataset_id, cell.row_id, cell.column_id)
    _assert_not_found(response, "CELL_NOT_FOUND", cell, other_cell)

    response = _edit(auth_client, dataset_id, cell.row_id, cell.column_id)

    assert response.status_code == status.HTTP_200_OK
    cell.refresh_from_db()
    other_cell.refresh_from_db()
    assert cell.value == "Edited"
    assert other_cell.value == "Birch"


def test_explicit_cell_precedes_newer_cell_without_dataset(auth_client, cell):
    newer = Cell.objects.create(row=cell.row, column=cell.column, value="Maple")

    response = _edit(auth_client, cell.dataset_id, cell.row_id, cell.column_id)

    assert response.status_code == status.HTTP_200_OK
    cell.refresh_from_db()
    newer.refresh_from_db()
    assert cell.value == "Edited"
    assert newer.value == "Maple"


@pytest.mark.parametrize("cell_link", (True, False), ids=("explicit", "null"))
def test_multiple_cells_with_same_dataset_link_are_not_edited(
    auth_client, cell, cell_link
):
    dataset_id = cell.dataset_id
    if not cell_link:
        cell.dataset = None
        cell.save(update_fields=["dataset"])
    duplicate = Cell.objects.create(
        dataset_id=cell.dataset_id, row=cell.row, column=cell.column, value="Maple"
    )

    response = _edit(auth_client, dataset_id, cell.row_id, cell.column_id)

    _assert_not_found(response, "CELL_NOT_FOUND", cell, duplicate)
