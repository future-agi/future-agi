"""Prove the activity panel's columns-only read on the existing backend.

Activity success, cursor paging, empty history and organization/workspace/row
refusal already live in test_row_activity.py. These tests cover the exact
column_config_only request made by RowActivityTab, including its early return.
Require migrated PostgreSQL, just like the neighboring activity acceptance tests.
"""

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Dataset
from model_hub.models.row_activity import RowActivity
from model_hub.serializers.develop_dataset_contracts import (
    DatasetTableResponseSerializer,
)
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _client, _tenant
from tfc.middleware.workspace_context import clear_workspace_context


@pytest.fixture
def activity_tenants(db):
    a = _tenant("claim-activity-a")
    b = _tenant("claim-activity-b")
    clients = {"a": _client(a), "b": _client(b)}
    yield a, b, clients
    for client in clients.values():
        client.stop_workspace_injection()
    clear_workspace_context()


def _columns(client, tenant):
    return client.get(
        f"/model-hub/develops/{tenant['dataset'].id}/get-dataset-table/",
        {"column_config_only": "true"},
    )


def test_activity_column_read_returns_only_the_owners_column_config(activity_tenants):
    a, b, clients = activity_tenants
    activity_before = RowActivity.objects.count()
    for key, tenant in (("a", a), ("b", b)):
        response = _columns(clients[key], tenant)
        assert response.status_code == 200, response.content
        body = response.json()
        serializer = DatasetTableResponseSerializer(data=body)
        assert serializer.is_valid(), serializer.errors
        assert body["status"] is True
        assert set(body["result"]) == {"column_config"}
        assert [
            (column["id"], column["name"], column["data_type"])
            for column in body["result"]["column_config"]
        ] == [(str(tenant["column"].id), "question", "text")]
    assert RowActivity.objects.count() == activity_before


@pytest.mark.parametrize("hidden_by", ["organization", "workspace"])
def test_activity_column_read_refuses_another_scope(activity_tenants, hidden_by):
    a, b, clients = activity_tenants
    assert _columns(clients["a"], a).status_code == 200
    assert _columns(clients["b"], b).status_code == 200
    reader = clients["b"]
    if hidden_by == "workspace":
        sibling = Workspace.objects.create(
            name="Claim activity sibling",
            organization=a["org"],
            is_default=False,
            is_active=True,
            created_by=a["user"],
        )
        Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
            workspace=sibling
        )
        reader = clients["a"]
    response = _columns(reader, a)
    assert response.status_code == 404, response.content
    body = response.json()
    assert body["status"] is False
    assert body["code"] == "not_found"
    # The legacy error envelope repeats the message in result; no data leaks.
    assert body["result"] == "The specified dataset does not exist or has been deleted."
    assert str(a["column"].id).encode() not in response.content
