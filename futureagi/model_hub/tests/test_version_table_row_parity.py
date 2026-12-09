"""Composition proof: run with the parallel historical-table endpoint installed."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import json

import pytest

from model_hub.tests.test_dataset_version_api import version_api_dataset  # noqa: F401
from model_hub.tests.test_row_data_versioned import (  # noqa: F401
    filtered_snapshot,
    read,
    saved_rows,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.mark.parametrize(
    "key",
    [
        "system:row_ids",
        "system:source_kind",
        "system:source_project",
        "system:splits",
    ],
)
def test_historical_table_and_row_use_identical_filtered_order(
    auth_client,
    filtered_snapshot,
    key,
):
    dataset, column, rows, version, split_id = filtered_snapshot
    values = {
        "system:row_ids": [str(rows[0].id), str(rows[2].id)],
        "system:source_kind": ["file"],
        "system:source_project": ["one"],
        "system:splits": ["__none__"],
    }[key]
    filters = [
        {
            "column_id": key,
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "in",
                "filter_value": values,
            },
        }
    ]
    sort = [{"column_id": "system:order", "type": "descending"}]
    response = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/versions/{version.id}/table/",
        {
            "filters": json.dumps(filters),
            "sort": json.dumps(sort),
            "page_size": 50,
            "current_page_index": 0,
        },
    )
    assert response.status_code == 200, response.content
    table = response.json()["result"]["table"]
    indices = [2, 1, 0] if key == "system:source_kind" else [2, 0]
    expected = [str(rows[i].id) for i in indices]
    assert [r["row_id"] for r in table] == expected
    for position, i in enumerate(indices):
        response = read(
            auth_client, dataset, rows[i], version, filters=filters, sort=sort
        )
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        assert result["position"] == {"index": position, "total": len(expected)}
        assert result["prev"] == {"row_id": expected[:position][::-1]}
        assert result["next"] == {"row_id": expected[position + 1 :]}
        assert (
            result["current"][str(column.id)]["cell_value"]
            == (table[position][str(column.id)]["cell_value"])
        )
        assert (
            result["current"]["row_meta"]["change"]
            == (table[position]["row_meta"]["change"])
        )


@pytest.mark.parametrize(
    "compare,change",
    [
        ("since", "modified"),
        ("in", "modified"),
        ("in", "deleted"),
    ],
)
def test_historical_table_and_row_share_full_comparison_markers(
    auth_client,
    saved_rows,
    compare,
    change,
):
    dataset, column, rows, save = saved_rows
    first = save(rows[:2])
    second = save(rows[:1], changed="changed")
    save(rows[:2], changed="changed")
    version = first if compare == "since" else second
    chosen = rows[1] if change == "deleted" else rows[0]
    query = {"compare": compare, "change": change}
    table_response = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/versions/{version.id}/table/",
        query,
    )
    row_response = read(auth_client, dataset, chosen, version, **query)
    assert table_response.status_code == row_response.status_code == 200
    table = table_response.json()["result"]["table"]
    assert [r["row_id"] for r in table] == [str(chosen.id)]
    assert (
        row_response.json()["result"]["current"]["row_meta"]["change"]
        == (table[0]["row_meta"]["change"])
    )


@pytest.mark.parametrize("branched", [False, True])
def test_historical_comparison_uses_previous_number_not_lineage(
    auth_client,
    saved_rows,
    branched,
):
    dataset, column, rows, save = saved_rows
    first = save(rows[:1], changed="first")
    save(rows[:1], changed="second")
    version = save(
        rows[:1],
        changed="third",
        parent=first if branched else None,
    )
    query = {"compare": "in", "change": "modified"}
    table_response = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/versions/{version.id}/table/",
        query,
    )
    row_response = read(auth_client, dataset, rows[0], version, **query)
    assert table_response.status_code == 200, table_response.content
    assert row_response.status_code == 200, row_response.content
    table = table_response.json()["result"]["table"]
    current = row_response.json()["result"]["current"]
    assert [row["row_id"] for row in table] == [str(rows[0].id)]
    marker = {
        "kind": "modified",
        "against": 2,
        "changed_column_ids": [str(column.id)],
        "previous_values": {str(column.id): "second"},
    }
    assert table[0]["row_meta"]["change"] == marker
    assert current["row_meta"]["change"] == marker
    assert table[0][str(column.id)]["cell_value"] == "third"
    assert current[str(column.id)]["cell_value"] == "third"
