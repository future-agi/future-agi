# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import copy
import json

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.native_experiment_runs import NativeExperimentSnapshot
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.tests.test_dataset_version_api import version_api_dataset  # noqa: F401
from model_hub.tests.test_dataset_version_save import _save, _url
from model_hub.tests.test_dataset_version_table import (
    read_table,
    saved_table,  # noqa: F401
    table_url,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def native_copy(dataset, user):
    experiment = ExperimentsTable.objects.create(
        dataset=dataset,
        name="Saved experiment",
        user=user,
    )
    copied, columns, rows = create_dataset_snapshot(dataset, experiment)
    version = NativeExperimentSnapshot.objects.get(
        experiment=experiment
    ).dataset_version
    return version, copied, columns, rows


def assert_no_mutable_table_reads(queries):
    for query in queries.captured_queries:
        for table in (
            "model_hub_cell",
            "model_hub_row",
            "model_hub_column",
            "model_hub_datasetsplit",
            "model_hub_datasetsplitmembership",
        ):
            assert f'FROM "{table}"' not in query["sql"]
            assert f'JOIN "{table}"' not in query["sql"]


@pytest.mark.parametrize("legacy", [False, True])
def test_native_producer_to_table_keeps_saved_identity_and_values(
    auth_client, saved_table, user, legacy
):
    dataset, _old, rows, column, _ = saved_table
    dataset.column_config = {str(column.id): {"role": "input", "is_visible": True}}
    dataset.save(update_fields=["column_config"])
    Row.objects.filter(dataset=dataset).update(metadata={"status": "needs_review"})
    version, copied, columns, _ = native_copy(dataset, user)
    assert version.metadata["capture"] == "native-snapshot-v1"
    assert version.metadata["columns"] == {
        str(column.id): str(columns[column.id].id),
    }
    assert version.items.first().metadata == {"status": "needs_review"}
    if legacy:
        # The exact pre-upgrade shape: only immutable column IDs and bindings.
        metadata = copy.deepcopy(version.metadata)
        metadata.pop("table_schema")
        DatasetVersion.objects.filter(pk=version.pk).update(metadata=metadata)
    with CaptureQueriesContext(connection) as queries:
        before = read_table(auth_client, dataset, version)
    assert_no_mutable_table_reads(queries)
    assert [row["row_id"] for row in before["table"]] == [str(r.id) for r in rows]
    assert [row[str(column.id)]["cell_value"] for row in before["table"]] == [
        "Alpha",
        "Beta",
    ]
    assert before["table"][0]["version_item_id"] == str(
        version.items.get(legacy_row=rows[0]).id
    )
    assert before["table"][0]["row_meta"]["status"] == "needs_review"
    schema = before["column_config"][0]
    assert schema["name"] == (str(column.id) if legacy else "Question")
    assert schema["role"] == (None if legacy else "input")
    assert schema["data_type"] == "text"
    # Even the copied Row/Column tables can change; neither is a historical source.
    Cell.objects.filter(dataset_id__in=[dataset.id, copied.id]).update(value="live")
    Column.objects.filter(dataset_id__in=[dataset.id, copied.id]).update(
        name="Live name",
        data_type="json",
        deleted=True,
    )
    Row.objects.filter(dataset_id__in=[dataset.id, copied.id]).update(
        order=99,
        metadata={"status": "archived"},
        deleted=True,
    )
    Dataset.objects.filter(pk=dataset.pk).update(column_config={})
    DatasetVersionItem.objects.filter(dataset_version=version).update(legacy_row=None)
    with CaptureQueriesContext(connection) as queries:
        assert read_table(auth_client, dataset, version) == before
    assert_no_mutable_table_reads(queries)


@pytest.mark.parametrize("legacy", [False, True])
def test_mixed_history_compares_row_snapshot_to_later_native_copy(
    auth_client, saved_table, user, legacy
):
    dataset, old, rows, column, _ = saved_table
    Cell.objects.filter(row=rows[0], column=column).update(value="Copied answer")
    native, _copied, _columns, _rows = native_copy(dataset, user)
    if legacy:
        metadata = copy.deepcopy(native.metadata)
        metadata.pop("table_schema")
        DatasetVersion.objects.filter(pk=native.pk).update(metadata=metadata)
    with CaptureQueriesContext(connection) as queries:
        result = read_table(auth_client, dataset, old, change="modified")
    assert_no_mutable_table_reads(queries)
    # The first row also had a saved split, not present in the native capture.
    assert [row["row_id"] for row in result["table"]] == [str(rows[0].id)]
    assert result["table"][0][str(column.id)]["cell_value"] == "Alpha"
    assert result["table"][0]["row_meta"]["change"] == {
        "kind": "modified",
        "against": 2,
        "changed_column_ids": [str(column.id)],
        "latest_values": {str(column.id): "Copied answer"},
    }
    assert result["metadata"]["as_of"]["latest_number"] == 2
    assert read_table(auth_client, dataset, native)["metadata"]["total_rows"] == 2


def test_native_copy_captures_split_membership_and_preserves_schema_on_reuse(
    auth_client, saved_table, user
):
    dataset, _old, rows, column, _ = saved_table
    split = DatasetSplit.objects.create(dataset=dataset, name="Frozen", color="blue")
    DatasetSplitMembership.objects.create(split=split, row=rows[0])
    version, _copied, _columns, _rows = native_copy(dataset, user)
    metadata = copy.deepcopy(version.metadata)
    DatasetSplitMembership.objects.filter(split=split).delete()
    DatasetSplit.objects.filter(pk=split.pk).update(name="Live name")
    Column.objects.filter(pk=column.pk).update(name="Live column")
    other = ExperimentsTable.objects.create(dataset=dataset, name="Reuse", user=user)
    create_dataset_snapshot(dataset, other, rows_from_version=version)
    version.refresh_from_db()
    assert version.metadata == metadata
    result = read_table(
        auth_client,
        dataset,
        version,
        filters=json.dumps(
            [
                {
                    "column_id": "system:splits",
                    "filter_config": {
                        "filter_type": "categorical",
                        "filter_op": "in",
                        "filter_value": [str(split.id)],
                    },
                }
            ]
        ),
    )
    assert [row["row_id"] for row in result["table"]] == [str(rows[0].id)]
    assert result["column_config"][0]["name"] == "Question"
    assert result["metadata"]["splits"] == [
        {"id": str(split.id), "name": "Frozen", "color": "blue"},
    ]


def set_saved_values(version, column, values, data_type):
    metadata = copy.deepcopy(version.metadata)
    metadata["columns"][0]["data_type"] = data_type
    DatasetVersion.objects.filter(pk=version.pk).update(metadata=metadata)
    items = list(version.items.order_by("metadata__order"))
    for item, value in zip(items, values, strict=True):
        DatasetVersionItem.objects.filter(pk=item.pk).update(
            input={"values": {str(column.id): value}},
        )


@pytest.mark.parametrize(
    "path,kind,op,wanted,expected",
    [
        ("customer.tier", "text", "equals", "enterprise", [0]),
        ('customer["tier"]', "text", "equals", "enterprise", [0]),
        ("customer.score", "number", "equals", "12.0", [0]),
        ("items[*].name", "array", "contains", ["beta"], [0]),
        ("items[*].name", "array", "not_contains", ["beta"], [1]),
        ("customer.absent", "text", "equals", "enterprise", []),
        ("customer.absent", "text", "is_null", None, [0, 1]),
        ("customer.absent", "text", "not_equals", "enterprise", []),
    ],
)
@pytest.mark.parametrize("encoded", [False, True])
def test_saved_nested_predicates_use_frozen_json_leaves(
    auth_client, saved_table, path, kind, op, wanted, expected, encoded
):
    dataset, version, rows, column, _ = saved_table
    values = [
        {
            "customer": {"tier": "enterprise", "score": 12},
            "items": [{"name": "alpha"}, {"name": "beta"}],
        },
        {"customer": {"tier": "basic", "score": "12"}, "items": [{"name": "gamma"}]},
    ]
    set_saved_values(
        version, column, [json.dumps(v) for v in values] if encoded else values, "json"
    )
    Column.objects.filter(pk=column.pk).update(data_type="text", deleted=True)
    Cell.objects.filter(dataset=dataset).update(value='{"customer":{"tier":"live"}}')
    with CaptureQueriesContext(connection) as queries:
        result = read_table(
            auth_client,
            dataset,
            version,
            filters=json.dumps(
                [
                    {
                        "column_id": f"{column.id}::{path}",
                        "filter_config": {
                            "filter_type": kind,
                            "filter_op": op,
                            "filter_value": wanted,
                        },
                    }
                ]
            ),
        )
    assert_no_mutable_table_reads(queries)
    assert [row["row_id"] for row in result["table"]] == [
        str(rows[i].id) for i in expected
    ]
    assert result["metadata"]["total_rows"] == len(expected)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "customer..tier",
        "items[-1]",
        "items[01]",
        'items[?(@.name=="x")]',
        "customer::tier",
        "a" * 513,
        ".".join(["a"] * 33),
        'customer["bad\\q"]',
    ],
)
def test_saved_nested_predicates_refuse_malformed_paths(auth_client, saved_table, path):
    dataset, version, _rows, column, _ = saved_table
    set_saved_values(version, column, [{}, {}], "json")
    response = auth_client.get(
        table_url(dataset, version),
        {
            "filters": json.dumps(
                [
                    {
                        "column_id": f"{column.id}::{path}",
                        "filter_config": {
                            "filter_type": "text",
                            "filter_op": "equals",
                            "filter_value": "x",
                        },
                    }
                ]
            )
        },
    )
    assert response.status_code == 400
    assert response.data["status"] is False
    assert "Malformed nested dataset path." in str(response.data["details"])


@pytest.mark.parametrize("target", ["unknown", "text"])
def test_saved_nested_predicates_validate_the_frozen_base_column(
    auth_client, saved_table, target
):
    dataset, version, _rows, column, _ = saved_table
    base_id = (
        "00000000-0000-4000-8000-000000000000" if target == "unknown" else column.id
    )
    response = auth_client.get(
        table_url(dataset, version),
        {
            "filters": json.dumps(
                [
                    {
                        "column_id": f"{base_id}::customer.tier",
                        "filter_config": {
                            "filter_type": "text",
                            "filter_op": "equals",
                            "filter_value": "x",
                        },
                    }
                ]
            )
        },
    )
    assert response.status_code == 400
    expected = (
        "Unknown or inaccessible dataset column."
        if target == "unknown"
        else "Nested dataset paths require a JSON or array column."
    )
    assert expected in str(response.data["details"])


@pytest.mark.parametrize(
    "direction,indices",
    [
        ("ascending", [1, 0]),
        ("descending", [0, 1]),
    ],
)
def test_saved_datetime_sort_orders_instants_before_paginating(
    auth_client, saved_table, direction, indices
):
    dataset, version, rows, column, _ = saved_table
    set_saved_values(
        version,
        column,
        [
            "2026-01-01T00:30:00Z",
            "2026-01-01T01:00:00+02:00",
        ],
        "datetime",
    )
    sort = json.dumps([{"column_id": str(column.id), "type": direction}])
    result = read_table(auth_client, dataset, version, sort=sort)
    assert [r["row_id"] for r in result["table"]] == [str(rows[i].id) for i in indices]
    for page, index in enumerate(indices):
        result = read_table(
            auth_client,
            dataset,
            version,
            sort=sort,
            page_size=1,
            current_page_index=page,
        )
        assert [r["row_id"] for r in result["table"]] == [str(rows[index].id)]
        assert result["metadata"]["total_rows"] == 2
        assert result["metadata"]["has_more"] is (page == 0)


@pytest.mark.parametrize("direction", ["ascending", "descending"])
@pytest.mark.parametrize("invalid", [None, "", "not-a-date"])
def test_saved_datetime_null_and_invalid_values_sort_last(
    auth_client, saved_table, direction, invalid
):
    dataset, version, rows, column, _ = saved_table
    set_saved_values(version, column, [invalid, "2026-01-01 00:30:00"], "datetime")
    result = read_table(
        auth_client,
        dataset,
        version,
        sort=json.dumps(
            [
                {
                    "column_id": str(column.id),
                    "type": direction,
                }
            ]
        ),
    )
    assert [r["row_id"] for r in result["table"]] == [str(rows[1].id), str(rows[0].id)]


def test_saved_datetime_sort_excludes_absent_cells_like_live_table(
    auth_client, saved_table
):
    dataset, version, rows, column, _ = saved_table
    set_saved_values(version, column, [None, "2026-01-01T00:00:00Z"], "datetime")
    DatasetVersionItem.objects.filter(
        dataset_version=version,
        metadata__row_id=str(rows[0].id),
    ).update(input={"values": {}})
    result = read_table(
        auth_client,
        dataset,
        version,
        sort=json.dumps(
            [
                {
                    "column_id": str(column.id),
                    "type": "ascending",
                }
            ]
        ),
    )
    assert [r["row_id"] for r in result["table"]] == [str(rows[1].id)]
    assert result["metadata"]["total_rows"] == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_http_append_producer_keeps_frozen_schema_and_saved_row_context(
    auth_client, saved_table, user, legacy
):
    from model_hub.services.http_experiment_source import _append_http_rows

    dataset, _old, rows, column, _ = saved_table
    original, _copied, _columns, _rows = native_copy(dataset, user)
    if legacy:
        metadata = copy.deepcopy(original.metadata)
        metadata.pop("table_schema")
        DatasetVersion.objects.filter(pk=original.pk).update(metadata=metadata)
    binding = NativeExperimentSnapshot.objects.get(dataset_version=original)
    experiment = binding.experiment
    Column.objects.filter(pk=column.pk).update(name="Live name", data_type="json")
    new_row = Row.objects.create(dataset=dataset, order=5)
    Cell.objects.create(dataset=dataset, row=new_row, column=column, value="Gamma")
    split = DatasetSplit.objects.create(dataset=dataset, name="Append", color="blue")
    DatasetSplitMembership.objects.create(split=split, row=new_row)
    assert len(_append_http_rows(experiment, [str(new_row.pk)])) == 1
    version = DatasetVersion.objects.filter(dataset=dataset).latest("created_at")
    assert version.metadata["capture"] == "http-append-v1"
    assert version.metadata["columns"] == original.metadata["columns"]
    with CaptureQueriesContext(connection) as queries:
        result = read_table(auth_client, dataset, version)
    assert_no_mutable_table_reads(queries)
    assert [r["row_id"] for r in result["table"]] == [
        str(rows[0].id),
        str(rows[1].id),
        str(new_row.id),
    ]
    assert result["table"][2]["order"] == 2
    assert result["table"][2][str(column.id)]["cell_value"] == "Gamma"
    assert result["table"][2]["row_meta"]["split_ids"] == [str(split.id)]
    assert result["column_config"][0]["name"] == (
        str(column.id) if legacy else "Question"
    )
    assert result["column_config"][0]["data_type"] == "text"
    assert result["metadata"]["splits"] == [
        {"id": str(split.id), "name": "Append", "color": "blue"},
    ]
    # Repeated appends inherit the first generation's immutable table context.
    next_row = Row.objects.create(dataset=dataset, order=8)
    Cell.objects.create(dataset=dataset, row=next_row, column=column, value="Delta")
    assert len(_append_http_rows(experiment, [str(next_row.pk)])) == 1
    latest = DatasetVersion.objects.filter(dataset=dataset).latest("created_at")
    final = read_table(auth_client, dataset, latest)
    assert [r["row_id"] for r in final["table"]] == [
        str(rows[0].id),
        str(rows[1].id),
        str(new_row.id),
        str(next_row.id),
    ]
    assert final["column_config"] == result["column_config"]
    assert final["table"][2]["row_meta"]["split_ids"] == [str(split.id)]


@pytest.fixture
def unversioned_dataset(version_api_dataset, monkeypatch):
    from model_hub.views import develop_dataset as views

    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", None)
    dataset = version_api_dataset
    column = Column.objects.create(
        dataset=dataset, name="Question", data_type="text", source="OTHERS"
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, row=row, column=column, value="Old")
    assert not DatasetVersion.all_objects.filter(dataset=dataset).exists()
    return dataset, column, row


def test_dataset_without_version_rows_loads_history_and_saves_v1(
    auth_client, unversioned_dataset
):
    dataset, column, row = unversioned_dataset
    listed = auth_client.get(_url(dataset))
    assert listed.status_code == 200
    assert listed.json()["result"]["versions"] == []
    saved = _save(
        auth_client,
        dataset,
        None,
        operations=[
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(column.id),
                "value": "New",
            }
        ],
    )
    assert saved["version"]["number"] == 1
    version = DatasetVersion.objects.get(pk=saved["version"]["id"])
    table = read_table(auth_client, dataset, version)
    assert table["metadata"]["total_rows"] == 1
    assert table["table"][0][str(column.id)]["cell_value"] == "New"


def test_empty_baseline_v1_of_unversioned_dataset_opens_and_compares(
    auth_client, unversioned_dataset
):
    dataset, column, row = unversioned_dataset
    response = auth_client.post(_url(dataset), {"items": []}, format="json")
    assert response.status_code == 201, response.data
    baseline = DatasetVersion.objects.get(pk=response.json()["result"]["id"])
    assert baseline.metadata in ({}, None)
    opened = read_table(auth_client, dataset, baseline)
    assert opened["table"] == []
    assert opened["metadata"]["total_rows"] == 0
    saved = _save(
        auth_client,
        dataset,
        str(baseline.id),
        operations=[
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(column.id),
                "value": "New",
            }
        ],
    )
    assert saved["version"]["number"] == 2
    second = DatasetVersion.objects.get(pk=saved["version"]["id"])
    compared = read_table(auth_client, dataset, second, compare="in")
    assert compared["metadata"]["as_of"]["number"] == 2
    assert [r["row_meta"]["change"]["kind"] for r in compared["table"]] == ["added"]
