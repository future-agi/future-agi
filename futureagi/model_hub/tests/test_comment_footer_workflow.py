"""Comment mutations and the real grid readers must agree with footer counts.

Compose with COLLAB-FILTERS' live predicates; these tests do not replace them.
"""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import json

import pytest

from model_hub.tests.test_dataset_collab_comments import change, post, url
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import tenants  # noqa: F401

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def footer_filter(value):
    # Exact serialization from dataGridView.collabViewFilter after a footer click.
    return [
        {
            "column_id": "system:open_comments",
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "in",
                "filter_value": [value],
            },
        }
    ]


def grid_rows(client, dataset_id, value, expected):
    filters = footer_filter(value)
    response = client.get(
        f"/model-hub/develops/{dataset_id}/get-dataset-table/",
        {"filters": json.dumps(filters), "page_size": 10, "current_page_index": 0},
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    ids = [str(row.id) for row in expected]
    assert [row["row_id"] for row in result["table"]] == ids
    assert result["metadata"]["total_rows"] == len(ids)
    if expected:
        navigation = client.post(
            f"/model-hub/develops/{dataset_id}/get-row-data/",
            {"row_id": ids[0], "filters": filters, "sort": []},
            format="json",
        )
        assert navigation.status_code == 200, navigation.content
        assert navigation.json()["result"]["current"]["row_id"] == ids[0]
        assert navigation.json()["result"]["next"]["row_id"] == ids[1:]


def test_live_footer_views_follow_posts_resolution_and_deletion(tenants):
    a, _b, clients = tenants
    client, dataset, rows = clients["a"], a["dataset"], a["rows"]
    root = post(client, rows[0])
    post(client, rows[1])
    reply = post(
        client,
        rows[0],
        parent_id=root["id"],
        body=f"Please review @[Reviewer](user:{a['user'].id})",
    )
    summary = client.get(url(rows[0], summary=True)).json()["result"]
    assert (summary["total_open"], summary["open_rows"], summary["mentions_of_me"]) == (
        2,
        2,
        1,
    )
    assert summary["row_ids"] == [str(row.id) for row in rows]
    assert summary["mention_row_ids"] == [str(rows[0].id)]
    grid_rows(client, dataset.id, "open", rows)
    grid_rows(client, dataset.id, "mentions_me", [rows[0]])

    change(client, rows[0], root, resolved=True)
    summary = client.get(url(rows[0], summary=True)).json()["result"]
    assert (summary["total_open"], summary["open_rows"], summary["mentions_of_me"]) == (
        1,
        1,
        1,
    )
    assert summary["row_ids"] == [str(rows[1].id)]
    # Mentions include live replies in resolved threads, not only open roots.
    assert summary["mention_row_ids"] == [str(rows[0].id)]
    grid_rows(client, dataset.id, "open", [rows[1]])
    grid_rows(client, dataset.id, "mentions_me", [rows[0]])

    assert client.delete(url(rows[0], reply)).status_code == 200
    summary = client.get(url(rows[0], summary=True)).json()["result"]
    assert summary["mentions_of_me"] == 0
    assert summary["mention_row_ids"] == []
    grid_rows(client, dataset.id, "mentions_me", [])
    change(client, rows[0], root, resolved=False)
    grid_rows(client, dataset.id, "open", rows)
    assert client.delete(url(rows[0], root)).status_code == 200
    grid_rows(client, dataset.id, "open", [rows[1]])


@pytest.mark.parametrize("value", ["open", "mentions_me"])
def test_live_footer_views_do_not_include_another_tenants_comments(tenants, value):
    a, b, clients = tenants
    post(
        clients["b"],
        b["rows"][0],
        body=f"Review @[Reviewer](user:{b['user'].id})",
    )
    # Even a matching comment in a different organization must not contribute.
    grid_rows(clients["a"], a["dataset"].id, value, [])
    summary = clients["a"].get(url(a["rows"][0], summary=True)).json()["result"]
    assert summary == {
        "rows": [],
        "row_ids": [],
        "total_open": 0,
        "open_rows": 0,
        "mentions_of_me": 0,
        "mention_row_ids": [],
    }
    grid_rows(clients["b"], b["dataset"].id, value, [b["rows"][0]])
    response = clients["a"].get(url(b["rows"][0], summary=True))
    assert response.status_code == 404
    assert response.json() == {"status": False, "result": "Dataset not found"}
