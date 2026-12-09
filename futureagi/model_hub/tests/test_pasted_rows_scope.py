"""Persistent paste uses existing scoped table, column and row endpoints."""

import pytest

from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tests.test_dataset_list_tenancy import tenants as tenants_fixture

pytestmark = pytest.mark.django_db
tenants = tenants_fixture


@pytest.mark.parametrize("owner,other", [("a", "b"), ("b", "a")])
def test_paste_endpoints_preserve_scope_and_exact_values(tenants, owner, other):
    a, b, clients = tenants
    target = {"a": a, "b": b}[owner]
    dataset = target["dataset"]
    base = f"/model-hub/develops/{dataset.id}"
    value = '00123, first\nsaid "yes"'
    rows = {"rows": [{"cells": [{"column_name": "question", "value": value}]}]}
    column = {"new_column_name": "pasted_sku", "column_type": "text"}
    models = (Dataset, Column, Row, Cell)

    def snapshot():
        return {
            model: list(model._base_manager.order_by("pk").values()) for model in models
        }

    before = snapshot()
    response = clients[other].get(
        f"{base}/get-dataset-table/", {"column_config_only": "true"}
    )
    assert response.status_code == 404, response.data
    assert target["cells"][0].value not in response.content.decode()
    for suffix, payload in [("add_static_column", column), ("add_rows", rows)]:
        response = clients[other].post(f"{base}/{suffix}/", payload, format="json")
        assert response.status_code == 404, response.data
        assert snapshot() == before

    response = clients[owner].post(f"{base}/add_static_column/", column, format="json")
    assert response.status_code == 200, response.data
    assert (
        Column.no_workspace_objects.filter(
            dataset=dataset, name="pasted_sku", deleted=False
        ).count()
        == 1
    )
    rows["rows"][0]["cells"].append({"column_name": "pasted_sku", "value": "00123"})
    response = clients[owner].post(f"{base}/add_rows/", rows, format="json")
    assert response.status_code == 200, response.data
    saved = Row.no_workspace_objects.filter(dataset=dataset).exclude(
        pk__in=[row.pk for row in target["rows"]]
    )
    assert saved.count() == 1
    assert dict(
        Cell.no_workspace_objects.filter(dataset=dataset, row=saved.get()).values_list(
            "column__name", "value"
        )
    ) == {"question": value, "pasted_sku": "00123"}
    response = clients[owner].get(
        f"{base}/get-dataset-table/", {"column_config_only": "true"}
    )
    assert response.status_code == 200, response.data
    assert {item["name"] for item in response.data["result"]["column_config"]} == {
        "question",
        "pasted_sku",
    }
