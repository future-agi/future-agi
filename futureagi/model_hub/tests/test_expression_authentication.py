"""Expression previews traverse real credential and workspace authentication."""

import pytest

from accounts.tests import workspace_write_support
from accounts.tests.workspace_write_support import credential_headers, request_view
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tests.test_dataset_splits import _org_member
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _tenant
from model_hub.tests.test_expression_columns import body, path
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

scope_no_egress = workspace_write_support.scope_no_egress


@pytest.fixture(params=["session", "key"])
def authenticated_scopes(db, settings, request, scope_no_egress):
    # Local cache only; credentials are real database rows, not decoded-user mocks.
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    a, b = _tenant("views-a"), _tenant("views-b")
    viewer = _org_member(
        a["org"],
        a["workspace"],
        Level.WORKSPACE_VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
        "expression-reader",
    )
    assert viewer.can_access_workspace(a["workspace"]) is True
    assert viewer.can_write_to_workspace(a["workspace"]) is False
    headers = {}
    for role, user in (("owner", a["user"]), ("viewer", viewer)):
        headers[role] = {
            **credential_headers(user, a["org"], request.param),
            "HTTP_X_ORGANIZATION_ID": str(a["org"].id),
            "HTTP_X_WORKSPACE_ID": str(a["workspace"].id),
        }
    try:
        yield a, b, headers
    finally:
        clear_workspace_context()


def snapshot(tenant):
    dataset = tenant["dataset"]
    return {
        "dataset": Dataset.no_workspace_objects.filter(pk=dataset.pk).values().get(),
        **{
            model.__name__: list(
                model.no_workspace_objects.filter(dataset=dataset)
                .order_by("pk")
                .values()
            )
            for model in (Column, Row, Cell)
        },
    }


def send(tenant, headers, **extra):
    # Resolves the real URL and calls its view without force_authenticate or
    # workspace injection. Both authenticate() and _set_workspace_context() run.
    return request_view(path(tenant), headers, body(**extra))


def preview_response(tenant, output="15"):
    return {
        "status": True,
        "result": {
            "data_type": "integer",
            "preview_results": [
                {
                    "row_id": str(row.id),
                    "row_number": index + 1,
                    "output": output,
                    "status": "pass",
                    "error": None,
                }
                for index, row in enumerate(tenant["rows"])
            ],
        },
    }


def assert_write_denied(response):
    assert response.status_code == 403, response.data
    assert response.data["detail"] == "Write access denied to this workspace"


@pytest.mark.django_db
@pytest.mark.parametrize("dry_run", [True, "true"])
def test_authenticated_viewer_previews_without_persistence(
    authenticated_scopes, dry_run
):
    a, _, headers = authenticated_scopes
    before = snapshot(a)
    response = send(a, headers["viewer"], dry_run=dry_run)
    assert response.status_code == 200, response.data
    assert response.data == preview_response(a)
    assert snapshot(a) == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"dry_run": False},
        {"dry_run": "false"},
        {"dry_run": None},
        {"dry_run": "invalid"},
        {"dry_run": True, "unexpected": True},
    ],
)
def test_authenticated_viewer_cannot_create_expression_columns(
    authenticated_scopes, extra
):
    a, _, headers = authenticated_scopes
    before = snapshot(a)
    assert_write_denied(send(a, headers["viewer"], **extra))
    assert snapshot(a) == before


@pytest.mark.django_db
def test_authenticated_viewer_can_preview_edits_but_only_writer_can_rerun(
    authenticated_scopes,
):
    a, _, headers = authenticated_scopes
    created = send(a, headers["owner"])
    assert created.status_code == 200, created.data
    column_id = created.data["result"]["column_id"]
    assert created.data == {
        "status": True,
        "result": {
            "message": "Column added successfully",
            "column_id": column_id,
            "cells": 2,
            "data_type": "integer",
        },
    }
    edit = {"column_id": column_id, "expr": "len(question) + 1", "scope": "all"}
    before = snapshot(a)
    preview = send(a, headers["viewer"], **edit, dry_run=True)
    assert preview.status_code == 200, preview.data
    assert preview.data == preview_response(a, "16")
    for extra in ({}, {"dry_run": False}, {"dry_run": "false"}):
        assert_write_denied(send(a, headers["viewer"], **edit, **extra))
    assert snapshot(a) == before
    rerun = send(a, headers["owner"], **edit)
    assert rerun.status_code == 200, rerun.data
    assert rerun.data == {
        "status": True,
        "result": {
            "message": "Re-running 2 rows",
            "column_id": column_id,
            "cells": 2,
            "data_type": "integer",
            "name": "Length",
            "scope": "all",
            "rows": 2,
        },
    }
    assert list(
        Cell.no_workspace_objects.filter(column_id=column_id)
        .order_by("row__order")
        .values_list("value", flat=True)
    ) == ["16", "16"]


@pytest.mark.django_db
def test_authenticated_preview_cannot_read_another_tenant(authenticated_scopes):
    a, b, headers = authenticated_scopes
    before = snapshot(a), snapshot(b)
    response = send(b, headers["viewer"], dry_run=True)
    assert response.status_code == 404, response.data
    assert response.data == {"status": False, "result": "Dataset not found"}
    assert (snapshot(a), snapshot(b)) == before


@pytest.mark.django_db
def test_preview_marker_does_not_exempt_neighboring_writes(authenticated_scopes):
    a, _, headers = authenticated_scopes
    before = snapshot(a)
    response = request_view(
        f"/model-hub/develops/{a['dataset'].id}/update_cell_value/",
        headers["viewer"],
        {
            "row_id": str(a["rows"][0].id),
            "column_id": str(a["column"].id),
            "new_value": "must not persist",
            "dry_run": True,
        },
    )
    assert_write_denied(response)
    assert snapshot(a) == before


@pytest.mark.django_db
def test_preview_still_requires_access_to_selected_workspace(authenticated_scopes):
    a, b, headers = authenticated_scopes
    before = snapshot(a), snapshot(b)
    response = send(
        a,
        {
            **headers["viewer"],
            "HTTP_X_WORKSPACE_ID": str(b["workspace"].id),
        },
        dry_run=True,
    )
    assert response.status_code == 403, response.data
    assert (snapshot(a), snapshot(b)) == before


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["preview", "create", "rerun"])
def test_authenticated_expansion_refuses_before_allocation_and_rolls_back(
    authenticated_scopes,
    monkeypatch,
    action,
):
    import tracemalloc

    from model_hub.tests.test_expression_budget import MIB, guard_concatenations

    a, _, headers = authenticated_scopes
    extra = {}
    if action == "rerun":
        created = send(a, headers["owner"])
        assert created.status_code == 200, created.data
        extra["column_id"] = created.data["result"]["column_id"]
    Cell.no_workspace_objects.filter(pk=a["cells"][1].pk).update(value="x" * MIB)
    before = snapshot(a)
    sizes = guard_concatenations(monkeypatch)
    expr = " + ".join(["question"] * 181)
    assert len(expr) == 1988
    actor = "viewer" if action == "preview" else "owner"
    tracemalloc.start()
    try:
        response = send(
            a, headers[actor], expr=expr, dry_run=action == "preview", **extra
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert response.status_code == 400, response.data
    assert response.data == {
        "status": False,
        "result": "Expression output exceeds 1 MiB.",
    }
    assert sizes and max(sizes) == 15 * 181
    assert peak < 64 * MIB
    assert snapshot(a) == before
