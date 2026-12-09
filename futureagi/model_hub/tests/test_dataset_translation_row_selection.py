"""Replay the real grid builder's Show them requests against stored rows."""

import json
import uuid
from pathlib import Path

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Cell, Dataset, Row
from model_hub.services.bounded_dataset_read import DATASET_ROW_ADJACENCY_MAX_ROWS
from model_hub.tests.dataset_translation_support import url
from model_hub.tests.test_dataset_failed_filters import read_row, read_table
from tfc.middleware.workspace_context import clear_workspace_context

pytest_plugins = ["model_hub.tests.dataset_translation_support"]
pytestmark = pytest.mark.django_db
CONTRACT = json.loads(
    (Path(__file__).parent / "fixtures" / "translation_row_selection.json").read_text()
)


def selection_filter(ids):
    return {
        "column_id": "system:row_ids",
        "filter_config": {
            "filter_type": "categorical",
            "filter_op": "in",
            "filter_value": ids,
        },
    }


@pytest.fixture
def selection(actors):
    a, b, client, other, provider = actors
    Row.no_workspace_objects.filter(dataset=a["dataset"]).update(deleted=True)
    rows = []
    for index, record in enumerate(CONTRACT["rows"]):
        row = Row.no_workspace_objects.create(
            id=record["id"],
            dataset=a["dataset"],
            order=index,
        )
        Cell.no_workspace_objects.create(
            dataset=a["dataset"],
            row=row,
            column=a["column"],
            value=record["text"],
        )
        rows.append(row)
    return a, b, client, other, provider, rows


def test_show_them_grid_request_displays_only_translation_summary_rows(selection):
    a, _, client, _, provider, rows = selection
    summary = client.get(url(a["dataset"]))
    assert summary.status_code == 200, summary.content
    result = summary.json()["result"]
    assert result["dataset_language"] == "en"
    assert result["other_language_rows"] == CONTRACT["other_language_rows"]
    ids = result["other_language_rows"]["row_ids"]
    # The frontend test derives these exact params using the real view store
    # and getDatasetQueryOptions, not a mocked setRowIds success.
    params = CONTRACT["table_params"]
    assert json.loads(params["filters"]) == CONTRACT["row_request"]["filters"]
    root = f"/model-hub/develops/{a['dataset'].id}"
    table = client.get(f"{root}/get-dataset-table/", params)
    assert table.status_code == 200, table.content
    assert [row["row_id"] for row in table.json()["result"]["table"]] == ids
    assert table.json()["result"]["metadata"]["total_rows"] == 2
    detail = client.post(
        f"{root}/get-row-data/",
        CONTRACT["row_request"],
        format="json",
    )
    assert detail.status_code == 200, detail.content
    assert detail.json()["result"]["current"]["row_id"] == ids[0]
    assert detail.json()["result"]["next"]["row_id"] == ids[1:]
    excluded = read_row(
        client,
        a["dataset"].id,
        rows[1].id,
        CONTRACT["row_request"]["filters"],
    )
    assert excluded.status_code == 404
    provider.assert_not_called()


def test_row_selection_preserves_pagination_sort_and_other_filters(selection):
    a, _, client, _, _, rows = selection
    root = f"/model-hub/develops/{a['dataset'].id}"
    ids = CONTRACT["other_language_rows"]["row_ids"]
    filters = [selection_filter([ids[0], ids[1], ids[0]])]
    sort = [{"column_id": "system:order", "type": "descending"}]
    for page, expected in enumerate(reversed(ids)):
        table = client.get(
            f"{root}/get-dataset-table/",
            {
                "filters": json.dumps(filters),
                "sort": json.dumps(sort),
                "page_size": 1,
                "current_page_index": page,
            },
        )
        assert table.status_code == 200, table.content
        result = table.json()["result"]
        assert [row["row_id"] for row in result["table"]] == [expected]
        assert result["metadata"]["total_rows"] == 2
        assert result["metadata"]["has_more"] is (page == 0)
    detail = read_row(client, a["dataset"].id, rows[2].id, filters, sort)
    assert detail.status_code == 200, detail.content
    assert detail.json()["result"]["next"]["row_id"] == [ids[0]]
    filters.append(
        {
            "column_id": str(a["column"].id),
            "filter_config": {
                "filter_type": "text",
                "filter_op": "contains",
                "filter_value": "listo",
            },
        }
    )
    table = read_table(client, a["dataset"].id, filters)
    assert table.status_code == 200, table.content
    assert [row["row_id"] for row in table.json()["result"]["table"]] == [ids[1]]
    detail = read_row(client, a["dataset"].id, rows[2].id, filters)
    assert detail.status_code == 200, detail.content
    assert detail.json()["result"]["next"]["row_id"] == []
    assert read_row(client, a["dataset"].id, rows[0].id, filters).status_code == 404


def test_selection_intersects_authorized_live_rows_without_disclosing_foreign_ids(
    selection,
):
    a, b, client, other, _, rows = selection
    clear_workspace_context()
    workspace = Workspace.objects.create(
        name="Selection sibling",
        organization=a["org"],
        created_by=a["user"],
    )
    sibling = Dataset.no_workspace_objects.create(
        name="Selection sibling",
        organization=a["org"],
        workspace=workspace,
    )
    sibling_row = Row.no_workspace_objects.create(dataset=sibling, order=0)
    same_workspace = Dataset.no_workspace_objects.create(
        name="Other dataset",
        organization=a["org"],
        workspace=a["workspace"],
    )
    same_workspace_row = Row.no_workspace_objects.create(
        dataset=same_workspace,
        order=0,
    )
    Row.no_workspace_objects.filter(pk=rows[2].pk).update(deleted=True)
    hidden = [
        str(b["rows"][0].id),
        str(sibling_row.id),
        str(same_workspace_row.id),
        str(rows[2].id),
        str(uuid.uuid4()),
    ]
    for ids, expected in [
        (hidden, []),
        ([str(rows[0].id), *hidden], [str(rows[0].id)]),
    ]:
        filters = [selection_filter(ids)]
        response = read_table(client, a["dataset"].id, filters)
        assert response.status_code == 200, response.content
        assert [row["row_id"] for row in response.json()["result"]["table"]] == expected
        assert response.json()["result"]["metadata"]["total_rows"] == len(expected)
        detail = read_row(client, a["dataset"].id, rows[0].id, filters)
        assert detail.status_code == (200 if expected else 404), detail.content
        if expected:
            assert detail.json()["result"]["current"]["row_id"] == expected[0]
            assert detail.json()["result"]["next"]["row_id"] == []
        for row_id in hidden:
            assert read_row(client, a["dataset"].id, row_id, filters).status_code == 404
    # Positive control for the other organization, then a cross-dataset attempt.
    filters = [selection_filter([str(b["rows"][0].id), str(rows[0].id)])]
    response = read_table(other, b["dataset"].id, filters)
    assert response.status_code == 200, response.content
    assert [row["row_id"] for row in response.json()["result"]["table"]] == [
        str(b["rows"][0].id),
    ]
    assert read_row(other, a["dataset"].id, rows[0].id, filters).status_code == 404
    assert read_table(other, a["dataset"].id, filters).status_code == 404


@pytest.mark.parametrize(
    "patch",
    [
        {"filter_value": ["not-a-uuid"]},
        {"filter_value": [True]},
        {"filter_value": [None]},
        {"filter_type": "text"},
        {"filter_op": "not_in"},
    ],
)
def test_malformed_row_selection_is_refused_by_both_readers(selection, patch):
    a, _, client, _, _, rows = selection
    item = selection_filter([str(rows[0].id)])
    item["filter_config"].update(patch)
    for response in [
        read_table(client, a["dataset"].id, [item]),
        read_row(client, a["dataset"].id, rows[0].id, [item]),
    ]:
        assert response.status_code == 400, response.content
        assert "Invalid row-ID filter." in response.content.decode()


@pytest.mark.parametrize("value", [[], "not-a-list", None])
def test_invalid_row_selection_shape_never_returns_all_rows(selection, value):
    a, _, client, _, _, rows = selection
    filters = [selection_filter(value)]
    assert read_table(client, a["dataset"].id, filters).status_code == 400
    assert read_row(client, a["dataset"].id, rows[0].id, filters).status_code == 400


def test_row_selection_is_not_a_sort_column(selection):
    a, _, client, _, _, rows = selection
    sort = [{"column_id": "system:row_ids", "type": "ascending"}]
    response = client.get(
        f"/model-hub/develops/{a['dataset'].id}/get-dataset-table/",
        {"sort": json.dumps(sort)},
    )
    assert response.status_code == 400
    assert read_row(client, a["dataset"].id, rows[0].id, [], sort).status_code == 400


@pytest.mark.parametrize("count", CONTRACT["boundary_counts"])
def test_language_selection_replays_grid_requests_across_value_boundary(
    selection,
    count,
):
    a, _, client, _, provider, _ = selection
    Row.no_workspace_objects.filter(dataset=a["dataset"]).update(deleted=True)
    ids = CONTRACT["boundary_row_ids"][:count]
    matching = Row.no_workspace_objects.bulk_create(
        [
            Row(id=row_id, dataset=a["dataset"], order=index)
            for index, row_id in enumerate(ids)
        ]
    )
    majority = Row.no_workspace_objects.bulk_create(
        [
            Row(dataset=a["dataset"], order=count + index)
            for index in range(CONTRACT["majority_rows"])
        ]
    )
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(dataset=a["dataset"], row=row, column=a["column"], value=text)
            for rows, text in [
                (matching, "Hola, mi pedido no está aquí."),
                (majority, "Hello, where is my order?"),
            ]
            for row in rows
        ]
    )
    summary = client.get(url(a["dataset"]))
    assert summary.status_code == 200, summary.content
    assert summary.json()["result"]["dataset_language"] == "en"
    assert summary.json()["result"]["other_language_rows"] == {
        "count": count,
        "row_ids": ids,
    }
    # Vitest obtains these params by clicking Show them with this exact summary,
    # then using getDatasetQueryOptions and fetchRowInView, not hand-built ids.
    params = CONTRACT["table_params"]
    assert json.loads(params["filters"]) == [
        {
            "column_id": "system:language",
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "in",
                "filter_value": ["__other__"],
            },
        }
    ]
    root = f"/model-hub/develops/{a['dataset'].id}"
    found = []
    for page in range(4):
        response = client.get(
            f"{root}/get-dataset-table/",
            {
                **params,
                "current_page_index": page,
            },
        )
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        actual = [row["row_id"] for row in result["table"]]
        assert actual == ids[page * 30 : (page + 1) * 30]
        assert result["metadata"]["total_rows"] == count
        assert result["metadata"]["has_more"] is ((page + 1) * 30 < count)
        found.extend(actual)
    assert found == ids
    # Follow bounded next windows to the end; never mistake one window for
    # the entire navigation set. The final read must have no next row.
    navigated = [ids[0]]
    index = 0
    while True:
        response = client.post(
            f"{root}/get-row-data/",
            {
                **CONTRACT["row_request"],
                "row_id": ids[index],
            },
            format="json",
        )
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        expected = ids[index + 1 : index + 1 + DATASET_ROW_ADJACENCY_MAX_ROWS]
        assert result["current"]["row_id"] == ids[index]
        assert result["next"]["row_id"] == expected
        if not expected:
            break
        navigated.extend(expected)
        index += len(expected)
    assert navigated == ids
    assert (
        read_row(
            client,
            a["dataset"].id,
            majority[0].id,
            CONTRACT["row_request"]["filters"],
        ).status_code
        == 404
    )
    # The shared limit is still 64: the fix must not widen explicit ID lists.
    explicit = [selection_filter(ids)]
    expected_status = 200 if count == 64 else 400
    assert read_table(client, a["dataset"].id, explicit).status_code == expected_status
    assert (
        read_row(
            client,
            a["dataset"].id,
            ids[0],
            explicit,
        ).status_code
        == expected_status
    )
    provider.assert_not_called()


@pytest.mark.parametrize("language_first", [False, True])
def test_language_predicate_uses_dataset_majority_before_other_filters(
    selection,
    language_first,
):
    a, _, client, _, provider, rows = selection
    language = CONTRACT["row_request"]["filters"][0]
    narrowed = {
        "column_id": str(a["column"].id),
        "filter_config": {
            "filter_type": "text",
            "filter_op": "contains",
            "filter_value": "Hola",
        },
    }
    filters = [language, narrowed] if language_first else [narrowed, language]
    sort = [{"column_id": "system:order", "type": "descending"}]
    expected = [str(rows[2].id), str(rows[0].id)]
    root = f"/model-hub/develops/{a['dataset'].id}"
    for page, row_id in enumerate(expected):
        response = client.get(
            f"{root}/get-dataset-table/",
            {
                "filters": json.dumps(filters),
                "sort": json.dumps(sort),
                "page_size": 1,
                "current_page_index": page,
            },
        )
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        assert [row["row_id"] for row in result["table"]] == [row_id]
        assert result["metadata"]["total_rows"] == 2
        assert result["metadata"]["has_more"] is (page == 0)
    detail = read_row(client, a["dataset"].id, expected[0], filters, sort)
    assert detail.status_code == 200, detail.content
    assert detail.json()["result"]["next"]["row_id"] == expected[1:]
    provider.assert_not_called()


def test_live_language_view_recomputes_after_source_change_and_deletion(selection):
    a, _, client, _, provider, rows = selection
    filters = CONTRACT["row_request"]["filters"]
    Cell.no_workspace_objects.filter(row=rows[0]).update(value="Hello, my order.")
    Row.no_workspace_objects.filter(pk=rows[2].pk).update(deleted=True)
    # A stale summary's previous IDs cannot keep vanished matches visible.
    response = read_table(client, a["dataset"].id, filters)
    assert response.status_code == 200, response.content
    assert response.json()["result"]["table"] == []
    assert response.json()["result"]["metadata"]["total_rows"] == 0
    assert read_row(client, a["dataset"].id, rows[0].id, filters).status_code == 404
    assert read_row(client, a["dataset"].id, rows[2].id, filters).status_code == 404
    Cell.no_workspace_objects.filter(row=rows[4]).update(value="注文です")
    response = read_table(client, a["dataset"].id, filters)
    assert response.status_code == 200, response.content
    assert [row["row_id"] for row in response.json()["result"]["table"]] == [
        str(rows[4].id),
    ]
    detail = read_row(client, a["dataset"].id, rows[4].id, filters)
    assert detail.status_code == 200, detail.content
    assert detail.json()["result"]["next"]["row_id"] == []
    provider.assert_not_called()


def test_language_predicate_does_not_scan_or_return_another_tenant(selection):
    a, b, client, other, provider, rows = selection
    clear_workspace_context()
    workspace = Workspace.objects.create(
        name="Language sibling",
        organization=a["org"],
        created_by=a["user"],
    )
    datasets = [
        b["dataset"],
        Dataset.no_workspace_objects.create(
            name="Language sibling",
            organization=a["org"],
            workspace=workspace,
        ),
        Dataset.no_workspace_objects.create(
            name="Other language dataset",
            organization=a["org"],
            workspace=a["workspace"],
        ),
    ]
    from model_hub.models.develop_dataset import Column

    foreign_ids = []
    for dataset in datasets:
        column = Column.no_workspace_objects.create(
            dataset=dataset,
            name="question",
            source="OTHERS",
            data_type="text",
        )
        Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
            column_config={str(column.id): {"role": "input"}},
        )
        foreign = Row.no_workspace_objects.bulk_create(
            [Row(dataset=dataset, order=index + 10) for index in range(10)]
        )
        Cell.no_workspace_objects.bulk_create(
            [
                Cell(dataset=dataset, row=row, column=column, value="注文です")
                for row in foreign
            ]
        )
        foreign_ids.append(foreign[0].id)
    filters = CONTRACT["row_request"]["filters"]
    response = read_table(client, a["dataset"].id, filters)
    assert response.status_code == 200, response.content
    assert [row["row_id"] for row in response.json()["result"]["table"]] == (
        CONTRACT["other_language_rows"]["row_ids"]
    )
    for row_id in foreign_ids:
        assert read_row(client, a["dataset"].id, row_id, filters).status_code == 404
    for dataset in datasets[:2]:
        assert read_table(client, dataset.id, filters).status_code == 404
        assert read_row(client, dataset.id, rows[0].id, filters).status_code == 404
    assert read_table(other, a["dataset"].id, filters).status_code == 404
    assert read_row(other, a["dataset"].id, rows[0].id, filters).status_code == 404
    provider.assert_not_called()


@pytest.mark.parametrize(
    "patch",
    [
        {"filter_value": ["en"]},
        {"filter_value": ["__other__", "en"]},
        {"filter_value": [True]},
        {"filter_value": [None]},
        {"filter_type": "text"},
        {"filter_op": "not_in"},
    ],
)
def test_language_filter_rejects_unsupported_predicates(selection, patch):
    a, _, client, _, _, rows = selection
    filters = json.loads(json.dumps(CONTRACT["row_request"]["filters"]))
    filters[0]["filter_config"].update(patch)
    for response in [
        read_table(client, a["dataset"].id, filters),
        read_row(client, a["dataset"].id, rows[0].id, filters),
    ]:
        assert response.status_code == 400, response.content
        assert "Invalid language filter." in response.content.decode()


@pytest.mark.parametrize("value", [[], "__other__", None])
def test_language_filter_invalid_shape_never_returns_all_rows(selection, value):
    a, _, client, _, _, rows = selection
    filters = json.loads(json.dumps(CONTRACT["row_request"]["filters"]))
    filters[0]["filter_config"]["filter_value"] = value
    assert read_table(client, a["dataset"].id, filters).status_code == 400
    assert read_row(client, a["dataset"].id, rows[0].id, filters).status_code == 400


def test_language_predicate_is_not_a_sort_column(selection):
    a, _, client, _, _, rows = selection
    sort = [{"column_id": "system:language", "type": "ascending"}]
    response = client.get(
        f"/model-hub/develops/{a['dataset'].id}/get-dataset-table/",
        {"sort": json.dumps(sort)},
    )
    assert response.status_code == 400
    assert read_row(client, a["dataset"].id, rows[0].id, [], sort).status_code == 400
