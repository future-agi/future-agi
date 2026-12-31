"""The dataset list's Updated time follows cell edits and added or deleted rows."""

import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services import dataset_updated_time
from model_hub.services.dataset_updated_time import mark_dataset_updated

CREATED = datetime(2026, 12, 24, 11, 0, 5, tzinfo=UTC)
EDITED = datetime(2026, 12, 24, 12, 0, 20, tzinfo=UTC)


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(at=EDITED)
    monkeypatch.setattr(
        dataset_updated_time, "timezone", SimpleNamespace(now=lambda: state.at)
    )
    return state


def _dataset(organization, workspace, name):
    dataset = Dataset.objects.create(
        name=name, organization=organization, workspace=workspace
    )
    column = Column.objects.create(
        dataset=dataset,
        name="question",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    cell = Cell.objects.create(dataset=dataset, row=row, column=column, value="one")
    Dataset.objects.filter(pk=dataset.pk).update(created_at=CREATED, updated_at=CREATED)
    return SimpleNamespace(
        id=dataset.pk,
        column=column,
        row=row,
        cell=cell,
        url=f"/model-hub/develops/{dataset.pk}",
    )


@pytest.fixture
def table(organization, workspace):
    return _dataset(organization, workspace, "Edited rows")


@pytest.fixture
def other(organization, workspace):
    return _dataset(organization, workspace, "Other rows")


def _updated(table):
    return Dataset.objects.values_list("updated_at", flat=True).get(pk=table.id)


def _edit(client, table, value="two"):
    response = client.post(
        f"{table.url}/update_cell_value/",
        {
            "row_id": str(table.row.id),
            "column_id": str(table.column.id),
            "new_value": value,
        },
        format="json",
    )
    assert response.status_code == 200, response.content


def _change(kind, client, table, other):
    row = {"cells": [{"column_name": "question", "value": "added"}]}
    rows_url = f"/model-hub/datasets/{table.id}"
    if kind == "delete_row":
        return client.delete(
            f"{table.url}/delete_row/", {"row_ids": [str(table.row.id)]}, format="json"
        )
    if kind == "file":
        return client.post(
            "/model-hub/develops/add_rows_from_file/",
            {
                "dataset_id": str(table.id),
                "file": SimpleUploadedFile(
                    "rows.csv", b"question\nadded\n", content_type="text/csv"
                ),
            },
            format="multipart",
        )
    url, body = {
        "add_empty_rows": (f"{table.url}/add_empty_rows/", {"num_rows": 1}),
        "add_rows": (f"{table.url}/add_rows/", {"rows": [row]}),
        "existing": (
            f"{table.url}/add_rows_from_existing_dataset/",
            {
                "source_dataset_id": str(other.id),
                "column_mapping": {str(other.column.id): str(table.column.id)},
            },
        ),
        "duplicate": (
            f"{rows_url}/duplicate-rows/",
            {"row_ids": [str(table.row.id)], "num_copies": 1},
        ),
        "merge": (
            f"/model-hub/datasets/{other.id}/merge/",
            {"target_dataset_id": str(table.id), "row_ids": [str(other.row.id)]},
        ),
    }[kind]
    return client.post(url, body, format="json")


@pytest.mark.django_db
def test_the_list_shows_when_a_cell_was_edited(auth_client, table, clock):
    _edit(auth_client, table)

    listed = auth_client.get("/model-hub/develops/get-datasets/").json()["result"]
    item = next(d for d in listed["datasets"] if d["id"] == str(table.id))
    assert item["created_at"] == "2026-12-24 11:00"
    assert datetime.fromisoformat(item["updated_at"]) == EDITED


@pytest.mark.django_db
def test_an_old_cell_without_a_dataset_link_counts_too(auth_client, table, clock):
    Cell.objects.filter(pk=table.cell.pk).update(dataset=None)

    _edit(auth_client, table)

    assert _updated(table) == EDITED


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kind",
    [
        "delete_row",
        "add_empty_rows",
        "add_rows",
        "file",
        "existing",
        "duplicate",
        "merge",
    ],
)
def test_a_change_of_rows_moves_the_time(auth_client, table, other, clock, kind):
    response = _change(kind, auth_client, table, other)

    assert response.status_code == 200, response.content
    assert _updated(table) == EDITED
    assert _updated(other) == CREATED


@pytest.mark.django_db
def test_a_refused_delete_leaves_the_time(auth_client, table, clock):
    response = auth_client.delete(
        f"{table.url}/delete_row/",
        {"row_ids": [str(table.row.id)], "confirmed_count": 7},
        format="json",
    )

    assert response.status_code == 409, response.content
    assert _updated(table) == CREATED


@pytest.mark.django_db
def test_a_mass_edit_writes_the_dataset_once_a_minute(
    auth_client, table, clock, django_assert_num_queries
):
    _edit(auth_client, table)
    clock.at = EDITED + timedelta(seconds=30)
    _edit(auth_client, table, "three")
    # The rest of the edits in this minute look the dataset up and write nothing.
    with django_assert_num_queries(1):
        mark_dataset_updated(table.id)
    assert _updated(table) == EDITED

    clock.at = EDITED + timedelta(seconds=60)
    _edit(auth_client, table, "four")
    assert _updated(table) == clock.at


@pytest.mark.django_db(transaction=True)
def test_an_edit_does_not_wait_for_whoever_holds_the_dataset(table, clock):
    held, finished = threading.Event(), threading.Event()

    def other_writer():
        try:
            with transaction.atomic():
                Dataset.no_workspace_objects.select_for_update().get(pk=table.id)
                held.set()
                finished.wait(20)
        finally:
            connection.close()

    thread = threading.Thread(target=other_writer)
    thread.start()
    try:
        assert held.wait(10)
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '2s'")
            mark_dataset_updated(table.id)
        assert _updated(table) == CREATED
    finally:
        finished.set()
        thread.join()

    mark_dataset_updated(table.id)
    assert _updated(table) == EDITED
