"""GET /model-hub/datasets/{dataset_id}/rows/{row_id}/activity/ reads the
recorded row history, newest first, inside the caller's dataset scope only."""

from datetime import timedelta

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Dataset
from model_hub.models.row_activity import RowActivity
from model_hub.serializers.row_activity import (
    RowActivityQuerySerializer,
    RowActivityResponseSerializer,
)
from model_hub.tests.dataset_collab_tenants import make_client, make_tenant
from model_hub.views.row_activity import RowActivityView
from tfc.middleware.workspace_context import clear_workspace_context


@pytest.fixture
def tenants(db):
    a, b = make_tenant("activity-a"), make_tenant("activity-b")
    clients = {"a": make_client(a), "b": make_client(b)}
    # Start from an empty history so each test controls the recorded events.
    RowActivity.objects.filter(row__dataset__in=[a["dataset"], b["dataset"]]).delete()
    yield a, b, clients
    for client in clients.values():
        client.stop_workspace_injection()
    clear_workspace_context()


def _url(tenant, row=None):
    return (
        f"/model-hub/datasets/{tenant['dataset'].id}/rows/"
        f"{(row or tenant['rows'][0]).id}/activity/"
    )


def _record(tenant, row=None, *, minutes=0, **fields):
    row = row or tenant["rows"][0]
    values = {
        "subject": "cell",
        "action": "edit",
        "actor_id": str(tenant["user"].pk),
        "actor": tenant["user"].name,
        "cell_id": tenant["cells"][0].id,
        "column_id": tenant["column"].id,
        "column_name": tenant["column"].name,
        "before_value": "before",
        "after_value": "after",
    }
    values.update(fields)
    return RowActivity.objects.create(
        row=row, at=timezone.now() - timedelta(minutes=minutes), **values
    )


def test_cell_edit_is_read_back_with_actor_cell_and_diff(tenants):
    a, _, clients = tenants
    event = _record(a)
    response = clients["a"].get(_url(a))
    assert response.status_code == 200, response.content
    body = response.json()
    assert RowActivityResponseSerializer(data=body).is_valid()
    assert body["status"] is True
    assert body["result"]["has_more"] is False
    assert body["result"]["next_cursor"] is None
    [item] = body["result"]["events"]
    assert item["id"] == str(event.pk)
    assert item["type"] == "edit"
    assert item["subject"] == "cell"
    assert item["actor"] == a["user"].name
    assert item["actor_id"] == str(a["user"].pk)
    assert item["column"] == "question"
    assert item["column_id"] == str(a["column"].id)
    assert item["cell_id"] == str(a["cells"][0].id)
    assert item["before"] == "before"
    assert item["after"] == "after"
    assert item["text"] == f"{a['user'].name} changed question"
    assert item["source"] is None


def test_row_events_and_import_origin_are_labelled(tenants):
    a, _, clients = tenants
    _record(
        a,
        subject="row",
        action="create",
        origin="import",
        minutes=2,
        cell_id=None,
        column_id=None,
        column_name="",
        before_value=None,
        after_value=None,
    )
    _record(
        a,
        subject="row",
        action="delete",
        minutes=1,
        cell_id=None,
        column_id=None,
        column_name="",
        before_value=None,
        after_value=None,
    )
    _record(
        a,
        subject="row",
        action="restore",
        cell_id=None,
        column_id=None,
        column_name="",
        before_value=None,
        after_value=None,
    )
    events = clients["a"].get(_url(a)).json()["result"]["events"]
    assert [e["type"] for e in events] == ["restored", "deleted", "created"]
    assert events[2]["source"] == {"type": "upload"}
    assert events[0]["text"] == f"{a['user'].name} restored this row"


def test_activity_is_refused_across_organizations_workspaces_and_rows(tenants):
    a, b, clients = tenants
    _record(a)
    # Another organization cannot read the row, even with its exact ids.
    response = clients["b"].get(_url(a))
    assert response.status_code == 404
    assert a["user"].name not in str(response.content)
    # A row id from another tenant under the caller's own dataset is refused.
    assert clients["a"].get(_url(a, b["rows"][0])).status_code == 404
    # A dataset moved to another workspace of the same organization is hidden.
    other = Workspace.objects.create(
        name="Other activity workspace",
        organization=a["org"],
        is_default=False,
        is_active=True,
        created_by=a["user"],
    )
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(workspace=other)
    refused = clients["a"].get(_url(a))
    assert refused.status_code == 404
    assert refused.json()["status"] is False


def test_unauthenticated_read_is_refused(tenants):
    a, _, _ = tenants
    assert APIClient().get(_url(a)).status_code in (401, 403)


def test_cursor_pages_do_not_overlap_when_new_events_arrive(tenants):
    a, _, clients = tenants
    for minutes in (5, 4, 3, 2, 1):
        _record(a, minutes=minutes)
    expected = list(
        RowActivity.objects.filter(row=a["rows"][0]).values_list("id", flat=True)
    )
    first = clients["a"].get(_url(a), {"page_size": 2}).json()["result"]
    assert first["has_more"] is True
    _record(a, after_value="arrived later")
    seen = [int(e["id"]) for e in first["events"]]
    cursor = first["next_cursor"]
    while cursor:
        response = clients["a"].get(_url(a), {"page_size": 2, "cursor": cursor})
        assert response.status_code == 200, response.content
        page = response.json()["result"]
        seen.extend(int(e["id"]) for e in page["events"])
        assert page["has_more"] == (page["next_cursor"] is not None)
        cursor = page["next_cursor"]
    assert seen == expected


@pytest.mark.parametrize(
    "params",
    [
        {"page_size": 0},
        {"page_size": 101},
        {"page_size": "bad"},
        {"cursor": "not-a-cursor"},
        {"unexpected": "field"},
    ],
)
def test_invalid_query_is_a_typed_400(tenants, params):
    a, _, clients = tenants
    response = clients["a"].get(_url(a), params)
    assert response.status_code == 400, response.content
    assert response.json()["status"] is False


def test_cursor_is_bound_to_its_row(tenants):
    a, _, clients = tenants
    _record(a, minutes=1)
    _record(a)
    cursor = clients["a"].get(_url(a), {"page_size": 1}).json()["result"]["next_cursor"]
    assert cursor
    response = clients["a"].get(_url(a, a["rows"][1]), {"cursor": cursor})
    assert response.status_code == 400


def test_rows_without_history_return_an_empty_page(tenants):
    a, _, clients = tenants
    response = clients["a"].get(_url(a))
    assert response.status_code == 200
    assert response.json()["result"] == {
        "events": [],
        "has_more": False,
        "next_cursor": None,
    }


def test_route_is_read_only_and_documented(tenants):
    a, _, clients = tenants
    assert resolve(_url(a)).func.view_class is RowActivityView
    schema = RowActivityView.get._swagger_auto_schema
    assert schema["query_serializer"] is RowActivityQuerySerializer
    assert schema["responses"][200] is RowActivityResponseSerializer
    count = RowActivity.objects.count()
    assert clients["a"].post(_url(a), {}, format="json").status_code == 405
    assert RowActivity.objects.count() == count
