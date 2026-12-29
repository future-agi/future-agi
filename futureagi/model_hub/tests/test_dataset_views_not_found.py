"""Missing datasets and datasets outside the selected workspace return 404."""

import csv
import io
import uuid
from unittest.mock import Mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views import develop_dataset as views
from tfc.middleware.workspace_context import workspace_context

pytestmark = pytest.mark.django_db

# Exercise these specific view classes: some public routes now use different
# implementations with the same class name.
VIEWS = (
    views.AddEmptyColumnsView,
    views.AddStaticColumnView,
    views.AddMultipleStaticColumnsView,
    views.DeleteRowView,
    views.AddEmptyRowsView,
    views.UpdateColumnNameView,
    views.EditDatasetBehaviorView,
    views.UpdateRowView,
    views.ExtractJsonColumnView,
    views.DownloadComparisonDatasetView,
    views.GetJsonColumnSchemaView,
)
NESTED_LOOKUPS = (
    views.UpdateColumnNameView,
    views.ExtractJsonColumnView,
    views.DownloadComparisonDatasetView,
)


@pytest.fixture
def make_cell():
    def create(workspace):
        dataset = Dataset.no_workspace_objects.create(
            name=workspace.name,
            organization=workspace.organization,
            workspace=workspace,
            user=workspace.created_by,
            column_order=[],
            column_config={},
        )
        column = Column.objects.create(
            dataset=dataset,
            name="payload",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        dataset.column_order = [str(column.pk)]
        dataset.save(update_fields=["column_order"])
        row = Row.objects.create(dataset=dataset, order=0)
        return Cell.objects.create(
            dataset=dataset, row=row, column=column, value='{"key":"value"}'
        )

    return create


@pytest.fixture
def other_workspace(user):
    return Workspace.objects.create(
        organization=user.organization, created_by=user, name="Other", is_default=False
    )


@pytest.fixture
def foreign_workspace():
    org = Organization.objects.create(name="Second organization")
    owner = User.objects.create_user(
        organization=org, name="Second owner", email="second-owner@example.test"
    )
    return Workspace.no_workspace_objects.create(
        organization=org, created_by=owner, name="Second workspace", is_default=True
    )


@pytest.fixture
def extract_task(monkeypatch):
    task = Mock()
    monkeypatch.setattr(views.extract_json_async, "delay", task)
    return task


def _call(view, user, workspace, dataset_id, cell, *, column_id=None, compare_id=None):
    column_id = str(column_id or cell.column_id)
    compare_id = str(compare_id or cell.dataset_id)
    static = {"new_column_name": "static", "column_type": "text"}
    row = {
        "id": str(cell.row_id),
        "cells": [{"column_name": "payload", "value": "new"}],
    }
    method, payload = {
        views.AddEmptyColumnsView: ("post", {"num_cols": 1}),
        views.AddStaticColumnView: ("post", static),
        views.AddMultipleStaticColumnsView: ("post", {"columns": [static]}),
        views.DeleteRowView: ("delete", {"row_ids": [str(cell.row_id)]}),
        views.AddEmptyRowsView: ("post", {"num_rows": 1}),
        views.UpdateColumnNameView: ("put", {"new_column_name": "renamed"}),
        views.EditDatasetBehaviorView: ("put", {"dataset_name": "renamed"}),
        views.UpdateRowView: ("put", {"rows": [row]}),
        views.ExtractJsonColumnView: (
            "post",
            {"column_id": column_id, "json_key": "key", "new_column_name": "derived"},
        ),
        views.DownloadComparisonDatasetView: (
            "post",
            {
                "dataset_ids": [compare_id],
                "base_column_name": "input",
                "common_column_names": ["payload"],
                "dataset_info": {"first": {str(cell.dataset_id): str(cell.row_id)}},
            },
        ),
        views.GetJsonColumnSchemaView: ("get", {}),
    }[view]
    kwargs = {"dataset_id": dataset_id}
    if view is views.UpdateColumnNameView:
        kwargs["column_id"] = column_id
    request = getattr(APIRequestFactory(), method)("/", payload, format="json")
    request.organization = user.organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    with workspace_context(workspace, organization=user.organization, user=user):
        return view.as_view()(request, **kwargs)


def _assert_not_found(call, extract_task):
    # Counts alone would miss renames, cell edits, metadata caching and soft deletes.
    with CaptureQueriesContext(connection) as queries:
        response = call()
    assert response.status_code == 404, response.data
    writes = [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert writes == []
    extract_task.assert_not_called()


@pytest.mark.parametrize("view", VIEWS)
@pytest.mark.parametrize("target", ["unknown", "other_workspace", "other_org"])
def test_dataset_not_found(
    view,
    target,
    user,
    workspace,
    other_workspace,
    foreign_workspace,
    make_cell,
    extract_task,
):
    cell = make_cell(
        {
            "unknown": workspace,
            "other_workspace": other_workspace,
            "other_org": foreign_workspace,
        }[target]
    )
    dataset_id = uuid.uuid4() if target == "unknown" else cell.dataset_id
    _assert_not_found(
        lambda: _call(view, user, workspace, dataset_id, cell), extract_task
    )


@pytest.mark.parametrize("view", NESTED_LOOKUPS)
@pytest.mark.parametrize("target", ["unknown", "other_workspace"])
def test_nested_lookup_not_found(
    view, target, user, workspace, other_workspace, make_cell, extract_task
):
    cell = make_cell(workspace)
    other = make_cell(other_workspace)
    _assert_not_found(
        lambda: _call(
            view,
            user,
            workspace,
            cell.dataset_id,
            cell,
            column_id=other.column_id if target == "other_workspace" else uuid.uuid4(),
            compare_id=other.dataset_id
            if target == "other_workspace"
            else uuid.uuid4(),
        ),
        extract_task,
    )


@pytest.mark.parametrize("view", VIEWS)
def test_dataset_in_workspace(
    view, user, workspace, make_cell, extract_task, monkeypatch
):
    cell = make_cell(workspace)
    dataset = cell.dataset
    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", None)
    response = _call(view, user, workspace, dataset.pk, cell)
    assert response.status_code == 200, getattr(response, "data", None)

    if view in (
        views.AddEmptyColumnsView,
        views.AddStaticColumnView,
        views.AddMultipleStaticColumnsView,
    ):
        expected_name = "Column1" if view is views.AddEmptyColumnsView else "static"
        added = Column.objects.get(dataset=dataset, name=expected_name)
        dataset.refresh_from_db()
        assert dataset.column_order == [str(cell.column_id), str(added.pk)]
        assert Cell.objects.filter(dataset=dataset, row=cell.row, column=added).exists()
    elif view is views.DeleteRowView:
        cell.refresh_from_db()
        cell.row.refresh_from_db()
        assert cell.deleted and cell.row.deleted
    elif view is views.AddEmptyRowsView:
        added = Row.objects.get(dataset=dataset, order=1)
        assert Cell.objects.filter(
            dataset=dataset, row=added, column=cell.column
        ).exists()
    elif view is views.UpdateColumnNameView:
        cell.column.refresh_from_db()
        assert cell.column.name == "renamed"
    elif view is views.EditDatasetBehaviorView:
        dataset.refresh_from_db()
        assert dataset.name == "renamed"
    elif view is views.UpdateRowView:
        cell.refresh_from_db()
        assert cell.value == "new"
    elif view is views.ExtractJsonColumnView:
        added = Column.objects.get(dataset=dataset, name="derived")
        assert response.data["result"]["new_column_id"] == str(added.pk)
        extract_task.assert_called_once_with(
            str(cell.column_id), "key", 5, dataset.pk, added.pk
        )
    elif view is views.DownloadComparisonDatasetView:
        assert response["Content-Type"] == "text/csv"
        with response.file_to_stream:
            csv_text = b"".join(response.streaming_content).decode()
        assert list(csv.reader(io.StringIO(csv_text))) == [
            ["input", f"payload-{dataset.name}"],
            ["first", cell.value],
        ]
    elif view is views.GetJsonColumnSchemaView:
        assert response.data["result"][str(cell.column_id)]["name"] == "payload"
