# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import copy
import json

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)
from model_hub.services.http_experiment_source import _append_http_rows
from model_hub.tests.test_dataset_version_table import (
    read_table,  # noqa: F401
    saved_table,  # noqa: F401
    table_url,
)
from model_hub.tests.test_dataset_version_table_compatibility import (
    assert_no_mutable_table_reads,
    native_copy,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.mark.parametrize("layout", ["rows", "native", "legacy_native"])
def test_saved_read_ignores_later_arbitrary_items(
    auth_client,
    saved_table,
    user,
    layout,
):
    dataset, version, rows, column, _ = saved_table
    if layout != "rows":
        version, _copied, _columns, _rows = native_copy(dataset, user)
        if layout == "legacy_native":
            metadata = copy.deepcopy(version.metadata)
            metadata.pop("table_schema")
            DatasetVersion.objects.filter(pk=version.pk).update(metadata=metadata)
    before = read_table(auth_client, dataset, version, compare="none")
    response = auth_client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {"items": [{"input": {"question": "Not a row snapshot"}}]},
        format="json",
    )
    assert response.status_code == 201, response.data
    later = DatasetVersion.objects.get(pk=response.json()["result"]["id"])
    Cell.objects.filter(dataset=dataset).update(value="Live changed")
    with CaptureQueriesContext(connection) as queries:
        result = read_table(auth_client, dataset, version, compare="none")
    assert_no_mutable_table_reads(queries)
    assert result["table"] == before["table"]
    assert result["column_config"] == before["column_config"]
    assert [r[str(column.pk)]["cell_value"] for r in result["table"]] == [
        "Alpha",
        "Beta",
    ]
    assert [r["row_id"] for r in result["table"]] == [str(r.pk) for r in rows]
    assert [r["row_meta"]["change"] for r in result["table"]] == [None, None]
    assert result["metadata"]["as_of"] == {
        **before["metadata"]["as_of"],
        "latest_number": before["metadata"]["as_of"]["latest_number"] + 1,
    }
    for query in ({}, {"compare": "since"}, {"compare": "since", "change": "added"}):
        refused = auth_client.get(table_url(dataset, version), query)
        assert refused.status_code == 409
        assert refused.data["result"] == "Comparison version has no row snapshot"
    refused = auth_client.get(table_url(dataset, later), {"compare": "none"})
    assert refused.status_code == 409
    assert refused.data["result"] == "Dataset version has no row snapshot"


@pytest.mark.parametrize("change", ["added", "modified", "deleted"])
def test_comparison_free_read_refuses_change_filter(auth_client, saved_table, change):
    dataset, version, *_ = saved_table
    response = auth_client.get(
        table_url(dataset, version),
        {"compare": "none", "change": change},
    )
    assert response.status_code == 400
    assert response.data["details"]["change"] == [
        "A change filter requires compare=since or compare=in.",
    ]


def test_comparison_free_read_ignores_non_row_parent(auth_client, saved_table, user):
    dataset, source, *_ = saved_table
    parent = create_dataset_version(
        dataset=dataset,
        items=[DatasetVersionItemInput(input={"question": "x"})],
        created_by=user,
    )
    version = create_dataset_version(
        dataset=dataset,
        created_by=user,
        parent_version=parent,
        metadata=source.metadata,
        items=[
            DatasetVersionItemInput(
                example_id=item.example_id,
                input=item.input,
                metadata=item.metadata,
            )
            for item in source.items.all()
        ],
    )
    assert (
        read_table(auth_client, dataset, version, compare="none")["metadata"][
            "total_rows"
        ]
        == 2
    )
    response = auth_client.get(table_url(dataset, version), {"compare": "in"})
    assert response.status_code == 409
    assert response.data["result"] == "Comparison version has no row snapshot"


def test_http_appends_inherit_row_snapshot_envelopes_and_roles(
    auth_client,
    saved_table,
    user,
):
    dataset, source, rows, column, split_id = saved_table
    split = DatasetSplit.objects.create(
        id=split_id,
        dataset=dataset,
        name="Live split",
        color="red",
    )
    DatasetSplitMembership.objects.create(split=split, row=rows[1])
    config = {
        str(column.pk): {
            "role": "input",
            "is_visible": True,
            "is_frozen": True,
        }
    }
    metadata = {**source.metadata, "column_config": config}
    items = []
    for item in source.items.order_by("created_at"):
        envelope = copy.deepcopy(item.metadata)
        envelope["metadata"] = {
            "status": "needs_review",
            "status_reason": "Saved reason",
            "source": {"type": "upload", "name": "Saved source"},
        }
        items.append(
            DatasetVersionItemInput(
                example_id=item.example_id,
                legacy_row_id=item.legacy_row_id,
                input=item.input,
                metadata=envelope,
            )
        )
    original = create_dataset_version(
        dataset=dataset,
        created_by=user,
        items=items,
        metadata=metadata,
    )
    original_payloads = list(
        original.items.order_by("example_id").values(
            "example_id",
            "input",
            "metadata",
            "content_hash",
        )
    )
    before = read_table(auth_client, dataset, original, compare="none")
    experiment = ExperimentsTable.objects.create(
        dataset=dataset,
        user=user,
        name="HTTP saved rows",
    )
    ExperimentDatasetTable.objects.create(
        experiment=experiment,
        name="HTTP source",
        legacy_prompt_config={"target_type": "http"},
    )
    copied, _columns, _rows = create_dataset_snapshot(
        dataset,
        experiment,
        rows_from_version=original,
    )
    Column.objects.filter(pk=column.pk).update(name="Live column", data_type="json")
    Dataset.objects.filter(pk=dataset.pk).update(
        column_config={
            str(column.pk): {"role": "metadata", "is_visible": False},
        }
    )
    prior = original
    for index, value in enumerate(["Gamma", "Delta"]):
        Row.objects.filter(dataset=dataset).update(metadata={"status": "archived"})
        DatasetSplitMembership.objects.filter(split=split).delete()
        new_row = Row.objects.create(
            dataset=dataset,
            order=20 + index,
            metadata={"status": "approved", "source": {"type": "manual"}},
        )
        DatasetSplitMembership.objects.create(split=split, row=new_row)
        Cell.objects.create(dataset=dataset, row=new_row, column=column, value=value)
        assert len(_append_http_rows(experiment, [str(new_row.pk)])) == 1
        version = DatasetVersion.objects.filter(dataset=dataset).latest("created_at")
        assert version.parent_version_id == prior.pk
        assert version.metadata["table_schema"]["column_config"] == config
        assert (
            list(
                version.items.filter(
                    example_id__in=[item["example_id"] for item in original_payloads],
                )
                .order_by("example_id")
                .values(
                    "example_id",
                    "input",
                    "metadata",
                    "content_hash",
                )
            )
            == original_payloads
        )
        with CaptureQueriesContext(connection) as queries:
            result = read_table(auth_client, dataset, version, compare="none")
        assert_no_mutable_table_reads(queries)
        assert result["column_config"] == before["column_config"]
        assert result["metadata"]["total_rows"] == 3 + index
        assert result["metadata"]["splits"] == [
            {"id": split_id, "name": "Saved split", "color": "blue"},
        ]
        assert [r[str(column.pk)]["cell_value"] for r in result["table"]] == (
            ["Alpha", "Beta", "Gamma", "Delta"][: 3 + index]
        )
        for position in range(2):
            assert (
                result["table"][position]["row_meta"]
                == (before["table"][position]["row_meta"])
            )
        assert result["table"][2]["row_meta"]["status"] == "approved"
        assert result["table"][2]["row_meta"]["source"] == {"type": "manual"}
        assert result["table"][2]["row_meta"]["split_ids"] == [split_id]
        prior = version
    Cell.objects.filter(dataset_id__in=[dataset.pk, copied.pk]).update(value="Live")
    with CaptureQueriesContext(connection) as queries:
        assert read_table(auth_client, dataset, prior, compare="none") == result
    assert_no_mutable_table_reads(queries)
    original.refresh_from_db()
    assert original.metadata == metadata
    assert (
        list(
            original.items.order_by("example_id").values(
                "example_id",
                "input",
                "metadata",
                "content_hash",
            )
        )
        == original_payloads
    )


@pytest.mark.parametrize(
    "direction,valid_order",
    [
        ("ascending", [2, 1]),
        ("descending", [1, 2]),
    ],
)
@pytest.mark.parametrize(
    "data_type,values,invalid_order",
    [
        ("text", [None, "Beta", "Alpha", None], [0, 3]),
        ("integer", [None, "10", "2", "invalid", "NaN", "Infinity"], [0, 3, 4, 5]),
        ("float", [None, "10.5", "2.1", "invalid", "NaN", "-Infinity"], [0, 3, 4, 5]),
    ],
)
def test_saved_text_and_numeric_sorts_keep_nulls_last_before_pagination(
    auth_client,
    saved_table,
    user,
    direction,
    valid_order,
    data_type,
    values,
    invalid_order,
):
    dataset, original, _rows, column, _split = saved_table
    metadata = copy.deepcopy(original.metadata)
    metadata["columns"][0]["data_type"] = data_type
    rows = [
        Row.objects.create(dataset=dataset, order=i + 2) for i in range(len(values))
    ]
    version = create_dataset_version(
        dataset=dataset,
        created_by=user,
        metadata=metadata,
        items=[
            DatasetVersionItemInput(
                legacy_row_id=row.pk,
                input={"values": {str(column.pk): value}},
                metadata={"row_id": str(row.pk), "order": i, "metadata": {}},
            )
            for i, (row, value) in enumerate(zip(rows, values, strict=True))
        ],
    )
    indices = valid_order + invalid_order
    sort = json.dumps([{"column_id": str(column.pk), "type": direction}])
    result = read_table(auth_client, dataset, version, sort=sort)
    assert [r["row_id"] for r in result["table"]] == [str(rows[i].pk) for i in indices]
    assert [r[str(column.pk)]["cell_value"] for r in result["table"]] == [
        values[i] for i in indices
    ]
    for page in range(len(values) // 2):
        result = read_table(
            auth_client,
            dataset,
            version,
            sort=sort,
            page_size=2,
            current_page_index=page,
        )
        assert [r["row_id"] for r in result["table"]] == [
            str(rows[i].pk) for i in indices[page * 2 : (page + 1) * 2]
        ]
        assert result["metadata"]["total_rows"] == len(values)
        assert result["metadata"]["has_more"] is ((page + 1) * 2 < len(values))
