"""Adding rows with an id that is already taken is a clean refusal."""

import uuid

import pytest

from model_hub.models.develop_dataset import Cell, Row
from model_hub.tests.test_dataset_schema import _client
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _tenant
from model_hub.views import develop_dataset as views
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db


@pytest.fixture
def two_tenants(db, monkeypatch, urlconf_loaded_without_workspace_context):
    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", None)
    mine = _tenant("existing-id-mine")
    other = _tenant("existing-id-other")
    try:
        yield mine, other, _client(mine)
    finally:
        clear_workspace_context()


def _post(client, tenant, rows):
    return client.post(
        f"/model-hub/develops/{tenant['dataset'].id}/add_rows/",
        {"rows": rows},
        format="json",
    )


def _row(row_id, value):
    return {"id": str(row_id), "cells": [{"column_name": "question", "value": value}]}


def _cell_values(row):
    return list(
        Cell.no_workspace_objects.filter(row=row).values_list("value", flat=True)
    )


def test_adding_an_existing_row_id_is_a_conflict(two_tenants):
    mine, _other, client = two_tenants
    existing = mine["rows"][0]
    before = _cell_values(existing)

    response = _post(client, mine, [_row(existing.id, "overwritten")])

    assert response.status_code == 409, response.content
    assert str(existing.id) in response.content.decode()
    assert _cell_values(existing) == before
    assert Row.no_workspace_objects.filter(dataset=mine["dataset"]).count() == 2


def test_an_id_from_another_dataset_is_refused_without_writing(two_tenants):
    mine, other, client = two_tenants
    foreign = other["rows"][0]
    before = _cell_values(foreign)

    response = _post(client, mine, [_row(foreign.id, "overwritten")])

    assert response.status_code == 400, response.content
    body = response.content.decode()
    assert str(other["dataset"].id) not in body
    assert other["dataset"].name not in body
    assert _cell_values(foreign) == before
    foreign.refresh_from_db()
    assert foreign.dataset_id == other["dataset"].id
    assert Row.no_workspace_objects.filter(dataset=mine["dataset"]).count() == 2


def test_a_conflict_writes_none_of_the_batch(two_tenants):
    mine, _other, client = two_tenants
    fresh = uuid.uuid4()
    existing = mine["rows"][1]

    response = _post(client, mine, [_row(fresh, "new one"), _row(existing.id, "clash")])

    assert response.status_code == 409, response.content
    assert not Row.no_workspace_objects.filter(id=fresh).exists()
    assert not Cell.no_workspace_objects.filter(row_id=fresh).exists()
    assert Row.no_workspace_objects.filter(dataset=mine["dataset"]).count() == 2


def _upsert(client, tenant, rows, **extra):
    return client.post(
        f"/model-hub/develops/{tenant['dataset'].id}/add_rows/",
        {"rows": rows, "mode": "upsert", **extra},
        format="json",
    )


def _result(response):
    return response.json()


def test_upsert_updates_an_existing_row_and_counts_it(two_tenants):
    mine, _other, client = two_tenants
    existing = mine["rows"][0]
    untouched = mine["rows"][1]
    before = _cell_values(untouched)

    response = _upsert(client, mine, [_row(existing.id, "rewritten")])

    assert response.status_code == 200, response.content
    assert _result(response)["updated"] == 1
    assert _result(response)["created"] == 0
    assert _cell_values(existing) == ["rewritten"]
    assert _cell_values(untouched) == before
    assert Row.no_workspace_objects.filter(dataset=mine["dataset"]).count() == 2


def test_upsert_creates_a_row_for_a_new_id(two_tenants):
    mine, _other, client = two_tenants
    fresh = uuid.uuid4()
    existing = mine["rows"][0]

    response = _upsert(
        client, mine, [_row(fresh, "brand new"), _row(existing.id, "again")]
    )

    assert response.status_code == 200, response.content
    assert _result(response)["created"] == 1
    assert _result(response)["updated"] == 1
    created = Row.no_workspace_objects.get(id=fresh)
    assert created.dataset_id == mine["dataset"].id
    assert _cell_values(created) == ["brand new"]
    assert _cell_values(existing) == ["again"]


def test_upsert_edit_is_recorded_like_a_manual_edit(two_tenants):
    mine, _other, client = two_tenants
    existing = mine["rows"][0]
    manual = client.post(
        f"/model-hub/develops/{mine['dataset'].id}/update_cell_value/",
        {
            "row_id": str(mine["rows"][1].id),
            "column_id": str(mine["cells"][1].column_id),
            "new_value": "by hand",
        },
        format="json",
    )
    assert manual.status_code == 200, manual.content
    stamp = mine["cells"][0].updated_at

    response = _upsert(client, mine, [_row(existing.id, "by upsert")])

    assert response.status_code == 200, response.content
    cell = Cell.no_workspace_objects.get(row=existing)
    assert cell.value == "by upsert"
    assert cell.updated_at > stamp


def test_insert_is_the_default_mode(two_tenants):
    mine, _other, client = two_tenants
    existing = mine["rows"][0]
    before = _cell_values(existing)

    default = _post(client, mine, [_row(existing.id, "x")])
    explicit = client.post(
        f"/model-hub/develops/{mine['dataset'].id}/add_rows/",
        {"rows": [_row(existing.id, "x")], "mode": "insert"},
        format="json",
    )

    assert default.status_code == 409, default.content
    assert explicit.status_code == 409, explicit.content
    assert _cell_values(existing) == before


def test_upsert_with_an_id_of_another_dataset_writes_nothing(two_tenants):
    mine, other, client = two_tenants
    foreign = other["rows"][0]
    before = _cell_values(foreign)
    fresh = uuid.uuid4()

    response = _upsert(client, mine, [_row(fresh, "ok"), _row(foreign.id, "steal")])

    assert response.status_code == 400, response.content
    assert str(other["dataset"].id) not in response.content.decode()
    assert _cell_values(foreign) == before
    foreign.refresh_from_db()
    assert foreign.dataset_id == other["dataset"].id
    assert not Row.no_workspace_objects.filter(id=fresh).exists()


def test_an_unknown_mode_is_refused(two_tenants):
    mine, _other, client = two_tenants
    response = _upsert(client, mine, [_row(uuid.uuid4(), "x")], **{"mode": "merge"})
    assert response.status_code == 400, response.content
