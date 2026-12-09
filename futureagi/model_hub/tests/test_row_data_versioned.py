"""Historical navigation reads immutable items, not the mutable table."""

from uuid import UUID

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)

pytest_plugins = ["model_hub.tests.test_dataset_version_api"]
pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture
def saved_rows(version_api_dataset):
    dataset = version_api_dataset
    column = Column.objects.create(
        dataset=dataset,
        name="Question",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    rows = [Row.objects.create(dataset=dataset, order=n * 3) for n in range(105)]
    Cell.objects.create(dataset=dataset, row=rows[0], column=column, value="live")

    def save(picked=rows, changed=None, parent=None):
        return create_dataset_version(
            dataset=dataset,
            created_by=dataset.user,
            parent_version=parent,
            metadata={
                "snapshot_format": "dataset-rows-v1",
                "splits": [],
                "columns": [
                    {
                        "id": str(column.id),
                        "name": column.name,
                        "data_type": column.data_type,
                        "source": column.source,
                        "metadata": {},
                    }
                ],
            },
            items=[
                DatasetVersionItemInput(
                    legacy_row_id=row.id,
                    input={
                        "values": {
                            str(column.id): (
                                changed
                                if row == rows[0] and changed
                                else f"saved {row.order}"
                            )
                        }
                    },
                    metadata={
                        "row_id": str(row.id),
                        "order": row.order,
                        "split_ids": [],
                        "metadata": {"status": "approved"},
                    },
                )
                for row in picked
            ],
        )

    return dataset, column, rows, save


def read(client, dataset, row, version=None, **query):
    body = {"row_id": str(row.id), **query}
    if version is not None:
        body["version_id"] = str(version.id)
    return client.post(
        f"/model-hub/develops/{dataset.id}/get-row-data/",
        body,
        format="json",
    )


@pytest.mark.parametrize("index", [0, 52, 104])
def test_historical_navigation_boundaries_and_adjacency(
    auth_client,
    saved_rows,
    index,
):
    dataset, column, rows, save = saved_rows
    version = save()
    Cell.objects.filter(dataset=dataset).update(value="changed live")
    Row.no_workspace_objects.filter(dataset=dataset).update(deleted=True)
    response = read(auth_client, dataset, rows[index], version)
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert set(result) == {"current", "prev", "next", "position"}
    assert result["current"] == {
        "row_id": str(rows[index].id),
        "order": index * 3,
        str(column.id): {
            "cell_value": f"saved {index * 3}",
            "cell_id": None,
            "status": "pass",
        },
        "row_meta": {"status": "approved", "split_ids": [], "change": None},
    }
    assert result["prev"] == {
        "row_id": [str(r.id) for r in rows[max(0, index - 50) : index][::-1]],
    }
    assert result["next"] == {
        "row_id": [str(r.id) for r in rows[index + 1 : index + 51]]
    }
    assert result["position"] == {"index": index, "total": 105}
    assert read(auth_client, dataset, rows[index]).status_code == 404


def test_unversioned_row_response_keeps_live_values_and_shape(auth_client, saved_rows):
    dataset, column, rows, save = saved_rows
    save()
    response = read(auth_client, dataset, rows[0])
    assert response.status_code == 200
    result = response.json()["result"]
    assert set(result) == {"current", "next"}
    assert result["current"][str(column.id)]["cell_value"] == "live"
    assert result["next"] == {"row_id": [str(r.id) for r in rows[1:51]]}


@pytest.mark.parametrize("mode", ["search", "filter", "sort", "combined"])
def test_historical_navigation_uses_selected_order(auth_client, saved_rows, mode):
    dataset, column, rows, save = saved_rows
    version = save(rows[:4])
    query = {}
    expected = rows[:4]
    if mode in {"filter", "combined"}:
        query["filters"] = [
            {
                "column_id": str(column.id),
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "in",
                    "filter_value": ["saved 3", "saved 6"],
                },
            }
        ]
        expected = rows[1:3]
    if mode in {"search", "combined"}:
        query["search"] = {"key": "saved 6"}
        expected = rows[2:3]
    if mode in {"sort", "combined"}:
        query["sort"] = [{"column_id": "system:order", "type": "descending"}]
        expected = expected[::-1]
    current = expected[0]
    response = read(auth_client, dataset, current, version, **query)
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["prev"] == {"row_id": []}
    assert result["next"] == {"row_id": [str(r.id) for r in expected[1:]]}
    assert result["position"] == {"index": 0, "total": len(expected)}
    if mode != "sort":
        assert read(auth_client, dataset, rows[0], version, **query).status_code == 404


@pytest.mark.parametrize(
    "compare,change,which",
    [
        ("in", "modified", 0),
        ("in", "deleted", 1),
        ("in", "added", 2),
        ("since", "modified", 0),
        ("since", "deleted", 1),
        ("since", "added", 2),
    ],
)
def test_comparison_navigation_uses_the_correct_frozen_side(
    auth_client,
    saved_rows,
    compare,
    change,
    which,
):
    dataset, column, rows, save = saved_rows
    before = save(rows[:2])
    after = save([rows[0], rows[2]], changed="later")
    version = after if compare == "in" else before
    response = read(
        auth_client,
        dataset,
        rows[which],
        version,
        compare=compare,
        change=change,
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    value = "later" if compare == "in" and which == 0 else f"saved {which * 3}"
    assert result["current"][str(column.id)]["cell_value"] == value
    assert result["position"] == {"index": 0, "total": 1}
    assert result["prev"] == result["next"] == {"row_id": []}


@pytest.mark.parametrize("hidden_by", ["dataset", "workspace", "organization"])
def test_historical_version_cannot_cross_scope(auth_client, saved_rows, hidden_by):
    dataset, column, rows, save = saved_rows
    version = save(rows[:1])
    other_org = Organization.objects.create(name="Hidden organization")
    other_workspace = Workspace.no_workspace_objects.create(
        name="Hidden workspace",
        organization=dataset.organization,
        created_by=dataset.user,
        is_default=False,
    )
    other = Dataset.no_workspace_objects.create(
        name="Other dataset",
        organization=dataset.organization,
        workspace=dataset.workspace,
        user=dataset.user,
    )
    if hidden_by == "dataset":
        assert read(auth_client, other, rows[0], version).status_code == 404
    else:
        Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
            **{
                hidden_by: other_org
                if hidden_by == "organization"
                else other_workspace,
            }
        )
        assert read(auth_client, dataset, rows[0], version).status_code == 404


@pytest.mark.parametrize(
    "field,value",
    [
        ("version_id", "invalid"),
        ("compare", "unrecognized"),
        ("change", "unrecognized"),
        ("unknown", True),
    ],
)
def test_historical_request_remains_strict(auth_client, saved_rows, field, value):
    dataset, column, rows, save = saved_rows
    body = {"version_id": str(save(rows[:1]).id), field: value}
    assert read(auth_client, dataset, rows[0], **body).status_code == 400


def test_deleted_and_foreign_comparison_versions_are_not_read(auth_client, saved_rows):
    dataset, column, rows, save = saved_rows
    before = save(rows[:1])
    other = Dataset.objects.create(
        name="Another dataset",
        organization=dataset.organization,
        workspace=dataset.workspace,
        user=dataset.user,
    )
    create_dataset_version(
        dataset=other,
        created_by=dataset.user,
        items=[
            DatasetVersionItemInput(
                example_id=UUID(int=99),
                input={"values": {str(column.id): "private"}},
                metadata={"order": 0},
            )
        ],
    )
    response = read(auth_client, dataset, rows[0], before, compare="since")
    assert response.status_code == 200
    current = response.json()["result"]["current"]
    assert current[str(column.id)]["cell_value"] == "saved 0"
    DatasetVersion.no_workspace_objects.filter(pk=before.pk).update(deleted=True)
    assert read(auth_client, dataset, rows[0], before).status_code == 404


def test_versioned_multi_sort_preserves_live_single_sort_limit(auth_client, saved_rows):
    dataset, column, rows, save = saved_rows
    version = save(rows[:3])
    sort = [
        {"column_id": "system:order", "type": "descending"},
        {"column_id": str(column.id), "type": "ascending"},
    ]
    response = read(auth_client, dataset, rows[0], version, sort=sort)
    assert response.status_code == 200
    assert response.json()["result"]["next"] == {
        "row_id": [str(rows[1].id), str(rows[2].id)],
    }
    assert read(auth_client, dataset, rows[2], sort=sort).status_code == 400


@pytest.mark.parametrize("compare", ["since", "in"])
def test_modified_row_exposes_exact_comparison_marker(auth_client, saved_rows, compare):
    dataset, column, rows, save = saved_rows
    before = save(rows[:1])
    after = save(rows[:1], changed="new value")
    target = before if compare == "since" else after
    response = read(auth_client, dataset, rows[0], target, compare=compare)
    assert response.status_code == 200
    assert response.json()["result"]["current"]["row_meta"]["change"] == {
        "kind": "modified",
        "against": 2 if compare == "since" else 1,
        "changed_column_ids": [str(column.id)],
        "latest_values" if compare == "since" else "previous_values": {
            str(column.id): "new value" if compare == "since" else "saved 0",
        },
    }


def test_deleted_row_reports_later_restoration(auth_client, saved_rows):
    dataset, column, rows, save = saved_rows
    save(rows[:1])
    deleted = save([])
    save(rows[:1])
    response = read(
        auth_client, dataset, rows[0], deleted, compare="in", change="deleted"
    )
    assert response.status_code == 200
    assert response.json()["result"] == {
        "current": {
            "row_id": str(rows[0].id),
            "order": 0,
            str(column.id): {
                "cell_value": "saved 0",
                "cell_id": None,
                "status": "pass",
            },
            "row_meta": {
                "status": "approved",
                "split_ids": [],
                "change": {
                    "kind": "deleted",
                    "version": 2,
                    "in_latest": True,
                    "restored_in": 3,
                },
            },
        },
        "prev": {"row_id": []},
        "next": {"row_id": []},
        "position": {"index": 0, "total": 1},
    }


@pytest.fixture
def filtered_snapshot(saved_rows):
    dataset, column, rows, save = saved_rows
    split_id = str(UUID(int=23))
    dates = [
        "2025-01-01 00:00:00",
        "2025-01-02 00:00:00",
        "2025-01-03 00:00:00",
        "2025-01-04 00:00:00",
    ]
    version = create_dataset_version(
        dataset=dataset,
        created_by=dataset.user,
        metadata={
            "snapshot_format": "dataset-rows-v1",
            "splits": [],
            "columns": [
                {
                    "id": str(column.id),
                    "name": "When",
                    "data_type": "datetime",
                    "source": "others",
                }
            ],
        },
        items=[
            DatasetVersionItemInput(
                legacy_row_id=row.id,
                input={"values": {str(column.id): dates[i]}},
                metadata={
                    "row_id": str(row.id),
                    "order": row.order,
                    "split_ids": [split_id] if i % 2 else [],
                    "metadata": {
                        "status": "approved",
                        "source": {
                            "kind": "file" if i < 3 else "session",
                            "project_id": "one" if i % 2 == 0 else "two",
                        },
                    },
                },
            )
            for i, row in enumerate(rows[:4])
        ],
    )
    return dataset, column, rows[:4], version, split_id


@pytest.mark.parametrize(
    "key,values,indices",
    [
        ("system:splits", ["__none__"], [0, 2]),
        ("system:splits", ["__none__", str(UUID(int=23))], [0, 1, 2, 3]),
        ("system:row_ids", "selected", [1, 3]),
        ("system:source_kind", ["file"], [0, 1, 2]),
        ("system:source_project", ["one"], [0, 2]),
    ],
)
def test_frozen_system_filter_navigation(
    auth_client,
    filtered_snapshot,
    key,
    values,
    indices,
):
    dataset, column, rows, version, split_id = filtered_snapshot
    if values == "selected":
        values = [str(rows[i].id) for i in indices]
    query = {
        "filters": [
            {
                "column_id": key,
                "filter_config": {
                    "filter_type": "categorical",
                    "filter_op": "in",
                    "filter_value": values,
                },
            }
        ]
    }
    # Live identity/state changes must never affect the historical selection.
    Row.no_workspace_objects.filter(dataset=dataset).update(
        metadata={"source": {"kind": "other", "project_id": "other"}},
    )
    for position, i in enumerate(indices):
        response = read(auth_client, dataset, rows[i], version, **query)
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        assert result["position"] == {"index": position, "total": len(indices)}
        assert result["prev"] == {
            "row_id": [str(rows[j].id) for j in indices[:position][::-1]],
        }
        assert result["next"] == {
            "row_id": [str(rows[j].id) for j in indices[position + 1 :]],
        }
    for i in set(range(4)) - set(indices):
        assert read(auth_client, dataset, rows[i], version, **query).status_code == 404


@pytest.mark.parametrize(
    "op,value,indices",
    [
        ("equals", "2025-01-02 00:00:00", [1]),
        ("not_equals", "2025-01-02 00:00:00", [0, 2, 3]),
        ("greater_than", "2025-01-02 00:00:00", [2, 3]),
        ("greater_than_or_equal", "2025-01-02 00:00:00", [1, 2, 3]),
        ("less_than", "2025-01-02 00:00:00", [0]),
        ("less_than_or_equal", "2025-01-02 00:00:00", [0, 1]),
        ("between", ["2025-01-02 00:00:00", "2025-01-03 00:00:00"], [1, 2]),
        ("not_between", ["2025-01-02 00:00:00", "2025-01-03 00:00:00"], [0, 3]),
    ],
)
def test_datetime_predicates_select_frozen_rows(
    auth_client,
    filtered_snapshot,
    op,
    value,
    indices,
):
    dataset, column, rows, version, split_id = filtered_snapshot
    response = read(
        auth_client,
        dataset,
        rows[indices[0]],
        version,
        filters=[
            {
                "column_id": str(column.id),
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": op,
                    "filter_value": value,
                },
            }
        ],
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["position"] == {"index": 0, "total": len(indices)}
    assert result["next"] == {"row_id": [str(rows[i].id) for i in indices[1:]]}


@pytest.mark.parametrize("stage", ["history", "decode", "filter", "sort", "final"])
def test_historical_read_keeps_one_wall_deadline(
    auth_client,
    saved_rows,
    monkeypatch,
    stage,
):
    from model_hub.services import bounded_dataset_read as bounded
    from model_hub.services import dataset_version_filters as predicates
    from model_hub.services import dataset_version_snapshot as snapshots
    from model_hub.services.dataset_version_snapshot import SnapshotReader
    from model_hub.views import develop_dataset

    dataset, column, rows, save = saved_rows
    version = save(rows[:1])
    clock = [0]
    started = []

    def start():
        started.append(True)
        return bounded.BoundedDatasetReadDeadline(10)

    monkeypatch.setattr(bounded.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bounded.BoundedDatasetReadDeadline, "start", start)
    query = {}
    if stage in {"history", "filter", "sort"}:
        module, name = {
            "history": (snapshots, "version_history"),
            "filter": (predicates, "scalar_matches"),
            "sort": (predicates, "scalar_value"),
        }[stage]
        original = getattr(module, name)

        def expired(*args, **kwargs):
            result = original(*args, **kwargs)
            clock[0] = 11
            return result

        monkeypatch.setattr(module, name, expired)
        if stage == "filter":
            query["filters"] = [
                {
                    "column_id": str(column.id),
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "saved 0",
                    },
                }
            ]
        if stage == "sort":
            query["sort"] = [{"column_id": str(column.id), "type": "ascending"}]
    elif stage == "decode":
        original = SnapshotReader.read

        def expired(self, version):
            result = original(self, version)
            clock[0] = 11
            return result

        monkeypatch.setattr(SnapshotReader, "read", expired)
    else:

        def expired(result):
            clock[0] = 11

        monkeypatch.setattr(
            develop_dataset, "assert_dataset_table_response_within_limits", expired
        )
    response = read(auth_client, dataset, rows[0], version, **query)
    assert response.status_code == 503
    assert response.json()["code"] == "dataset_read_unavailable"
    assert started == [True]


def test_snapshot_projection_refused_before_item_materialization(
    auth_client,
    saved_rows,
    monkeypatch,
):
    from dataclasses import replace

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from model_hub.services import dataset_version_snapshot as snapshots

    dataset, column, rows, save = saved_rows
    version = save(rows[:4])
    monkeypatch.setattr(
        snapshots,
        "LIMITS",
        replace(
            snapshots.LIMITS,
            exact_max_cells=3,
        ),
    )
    with CaptureQueriesContext(connection) as captured:
        response = read(auth_client, dataset, rows[0], version)
    assert response.status_code == 413
    assert response.json()["code"] == "dataset_read_limit_exceeded"
    materialized = [
        q
        for q in captured.captured_queries
        if '"model_hub_dataset_version_item"."content_hash"' in q["sql"]
    ]
    assert materialized == []


@pytest.mark.parametrize("history_length", [0, 80])
@pytest.mark.parametrize("target,query_count", [("latest", 2), ("first", 4)])
def test_row_read_does_not_decode_intervening_history(
    auth_client,
    saved_rows,
    target,
    query_count,
    history_length,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    dataset, column, rows, save = saved_rows
    first = save(rows[:1])
    for _ in range(history_length):
        save([])
    latest = save(rows[:1])
    with CaptureQueriesContext(connection) as captured:
        response = read(
            auth_client, dataset, rows[0], latest if target == "latest" else first
        )
    assert response.status_code == 200
    item_queries = [
        q
        for q in captured.captured_queries
        if 'FROM "model_hub_dataset_version_item"' in q["sql"]
    ]
    # Each snapshot needs one byte/cardinality preflight and one payload SELECT.
    # The identity lookup must not add item summary counts, regardless of history.
    assert len(item_queries) == query_count
    assert response.json()["result"]["position"] == {"index": 0, "total": 1}


def test_native_schema_and_nested_metadata_are_frozen(auth_client, version_api_dataset):
    from model_hub.models.experiments import ExperimentsTable
    from model_hub.services.dataset_snapshot import create_dataset_snapshot

    dataset = version_api_dataset
    column = Column.objects.create(
        dataset=dataset,
        name="Saved JSON",
        data_type=DataTypeChoices.JSON.value,
        source=SourceChoices.OTHERS.value,
    )
    state = {
        "metadata": {"nested": "kept"},
        "status": "archived",
        "source": {"kind": "file", "project_id": "original"},
    }
    row = Row.objects.create(dataset=dataset, order=5, metadata=state)
    Cell.objects.create(
        dataset=dataset, column=column, row=row, value='{"answer":"frozen"}'
    )
    experiment = ExperimentsTable.objects.create(
        dataset=dataset,
        user=dataset.user,
        name="Native frozen schema",
    )
    create_dataset_snapshot(dataset, experiment)
    version = dataset.dataset_versions.order_by("-created_at", "-id").first()
    Column.no_workspace_objects.filter(pk=column.pk).update(
        name="Changed live",
        data_type=DataTypeChoices.INTEGER.value,
    )
    Row.no_workspace_objects.filter(pk=row.pk).update(metadata={}, order=99)
    filters = [
        {
            "column_id": f"{column.id}::answer",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "frozen",
            },
        },
        {
            "column_id": "system:status",
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "in",
                "filter_value": ["archived"],
            },
        },
        {
            "column_id": "system:source_kind",
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "equals",
                "filter_value": "file",
            },
        },
    ]
    response = read(auth_client, dataset, row, version, filters=filters)
    assert response.status_code == 200, response.content
    assert response.json()["result"]["current"] == {
        "row_id": str(row.id),
        "order": 5,
        str(column.id): {
            "cell_value": '{"answer":"frozen"}',
            "cell_id": None,
            "status": "pass",
        },
        "row_meta": {**state, "split_ids": [], "change": None},
    }


def test_snapshot_bytes_are_bounded_before_item_materialization(
    auth_client,
    saved_rows,
    monkeypatch,
):
    from dataclasses import replace

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from model_hub.services import dataset_version_snapshot as snapshots

    dataset, column, rows, save = saved_rows
    version = save(rows[:1], changed="x" * 2048)
    monkeypatch.setattr(
        snapshots,
        "LIMITS",
        replace(
            snapshots.LIMITS,
            exact_max_cell_variable_bytes=1024,
        ),
    )
    with CaptureQueriesContext(connection) as captured:
        response = read(auth_client, dataset, rows[0], version)
    assert response.status_code == 413
    assert response.json()["code"] == "dataset_read_limit_exceeded"
    assert [
        q
        for q in captured.captured_queries
        if '"model_hub_dataset_version_item"."content_hash"' in q["sql"]
    ] == []


def test_historical_sort_callbacks_keep_each_selected_column(saved_rows, monkeypatch):
    from model_hub.services import dataset_version_diff as service

    _, column, rows, save = saved_rows
    version = save(rows[:3])
    callbacks = []

    def capture(values, *, key=None, reverse=False):
        if key is not None:
            callbacks.append(key)
        return sorted(values, key=key, reverse=reverse)

    monkeypatch.setattr(service, "sorted", capture, raising=False)
    result = service.historical_row_selection(
        [version],
        0,
        {
            "sort": [
                {"column_id": "system:order", "type": "descending"},
                {"column_id": str(column.id), "type": "ascending"},
            ],
        },
    )
    assert [row["row_id"] for row in result] == [str(row.id) for row in rows[:3]]
    assert len(callbacks) == 2
    # Retained keys must still refer to their own iteration, not the last one.
    probe = {"order": 7, "values": {str(column.id): "saved 9"}}
    assert [key(probe) for key in callbacks] == [(0, 7), (1, "saved 9")]
