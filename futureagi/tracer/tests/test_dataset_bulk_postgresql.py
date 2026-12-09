"""PostgreSQL regression for nullable-workspace locks in Observe bulk imports.

Only the external span reader and dataset quota check are stubbed. Dataset,
column, row, cell and receipt writes run through the real import transactions.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tracer.models.dataset_import import DatasetImportReceipt
from tracer.services.dataset_bulk import import_spans_bulk

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def require_postgresql():
    if connection.vendor != "postgresql":
        pytest.skip("Nullable outer-join row locks require PostgreSQL")


@pytest.fixture
def bulk_reader(observe_project, organization):
    reader = MagicMock()
    reader.__enter__.return_value = reader

    def list_by_ids(ids, *, project_id, org_id):
        assert project_id == str(observe_project.id)
        assert org_id in (None, str(organization.id))
        return [
            SimpleNamespace(id=sid, project_id=observe_project.id, trace_id="trace-a")
            for sid in ids
        ]

    def export_fields_by_ids(ids, fields, *, project_id, org_id):
        assert project_id == str(observe_project.id)
        assert org_id == str(organization.id)
        assert fields == {"input"}
        return {sid: {"id": sid, "input": f"input-{sid}"} for sid in ids}

    reader.list_by_ids.side_effect = list_by_ids
    reader.export_fields_by_ids.side_effect = export_fields_by_ids
    with (
        patch("tracer.views.dataset.get_reader", return_value=reader),
        patch("tracer.services.dataset_bulk.get_reader", return_value=reader),
        patch("tracer.services.clickhouse.v2.get_reader", return_value=reader),
        patch(
            "tracer.views.dataset.check_if_dataset_creation_is_allowed",
            return_value=(True, {}),
        ),
    ):
        yield reader


def make_destination(organization, workspace, user, *, legacy):
    dataset = Dataset.no_workspace_objects.create(
        name="PostgreSQL bulk destination",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    if legacy:
        # Bypass automatic workspace assignment to represent pre-workspace data.
        Dataset.no_workspace_objects.filter(pk=dataset.pk).update(workspace=None)
        dataset.refresh_from_db()
        assert dataset.workspace_id is None
    column = Column.no_workspace_objects.create(
        dataset=dataset, name="input", data_type="text", source=SourceChoices.OTHERS.value
    )
    return dataset, column


def assert_imported(dataset):
    assert Row.no_workspace_objects.filter(dataset=dataset).count() == 1
    assert list(
        Cell.no_workspace_objects.filter(dataset=dataset).values_list("value", flat=True)
    ) == ["input-a"]
    receipt = DatasetImportReceipt.objects.get(dataset=dataset)
    assert receipt.span_id == "a"
    assert receipt.row_id == Row.no_workspace_objects.get(dataset=dataset).id


def assert_dataset_only_locks(queries, count):
    locks = [
        query["sql"] for query in queries
        if "FOR UPDATE" in query["sql"] and "LEFT OUTER JOIN" in query["sql"]
    ]
    assert len(locks) == count
    for sql in locks:
        assert f'FOR UPDATE OF "{Dataset._meta.db_table}"' in sql


@pytest.mark.parametrize("legacy", [False, True], ids=["default", "legacy-null"])
def test_service_import_locks_only_dataset(
    organization, workspace, user, observe_project, bulk_reader, legacy
):
    assert workspace.is_default
    dataset, column = make_destination(organization, workspace, user, legacy=legacy)
    with CaptureQueriesContext(connection) as queries:
        result = import_spans_bulk(
            dataset_id=dataset.id,
            project_id=observe_project.id,
            organization=organization,
            workspace=workspace,
            span_ids=["a"],
            column_span_mapping=[{
                "column_id": str(column.id), "column_name": "input", "span_field": "input",
            }],
        )
    assert result == {"added": 1, "skipped": 0, "rows_created": 1}
    assert_imported(dataset)
    assert_dataset_only_locks(queries, 1)


@pytest.mark.parametrize("destination", ["existing", "new", "legacy-null"])
def test_default_workspace_bulk_import(
    organization, workspace, user, observe_project, bulk_reader, auth_client, destination
):
    assert workspace.is_default
    payload = {
        "project": str(observe_project.id),
        "bulk_sync": True,
        "span_ids": ["a"],
        "mapping_config": [{"col_name": "input", "span_field": "input", "data_type": "text"}],
    }
    if destination == "new":
        payload["new_dataset_name"] = "New PostgreSQL bulk destination"
        endpoint = "/tracer/dataset/add_to_new_dataset/"
    else:
        dataset, _ = make_destination(
            organization, workspace, user, legacy=destination == "legacy-null"
        )
        payload["dataset_id"] = str(dataset.id)
        endpoint = "/tracer/dataset/add_to_existing_dataset/"
    with CaptureQueriesContext(connection) as queries:
        response = auth_client.post(endpoint, payload, format="json")
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["status"] == "completed"
    assert (result["added"], result["skipped"], result["rows_created"]) == (1, 0, 1)
    dataset = Dataset.no_workspace_objects.get(pk=result["dataset_id"])
    assert dataset.organization_id == organization.id
    assert dataset.workspace_id == (None if destination == "legacy-null" else workspace.id)
    assert_imported(dataset)
    assert_dataset_only_locks(queries, 1 if destination == "new" else 2)

    if destination == "new":
        # A lost response means the caller does not know the destination ID.
        # A replay must work even after the original sources have aged out.
        with patch("tracer.views.dataset.get_reader", side_effect=AssertionError("unexpected read")):
            replay = auth_client.post(endpoint, payload, format="json")
        assert replay.status_code == 200, replay.data
        assert replay.data["result"] == result
        assert_imported(dataset)
        different = auth_client.post(endpoint, {**payload, "span_ids": ["b"]}, format="json")
        assert different.status_code == 400, different.data
        assert_imported(dataset)

    # Retry against the destination must neither append rows nor duplicate receipts.
    retry = {
        key: value for key, value in {**payload, "dataset_id": str(dataset.id)}.items()
        if key != "new_dataset_name"
    }
    response = auth_client.post(
        "/tracer/dataset/add_to_existing_dataset/", retry, format="json"
    )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert (result["added"], result["skipped"], result["rows_created"]) == (0, 1, 0)
    assert_imported(dataset)
