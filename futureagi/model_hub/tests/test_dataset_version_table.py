import copy
import json
import uuid

import pytest
from django.urls import reverse

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture
def saved_table(organization, workspace):
    dataset = Dataset.objects.create(
        name="Saved dataset", organization=organization, workspace=workspace
    )
    column = Column.objects.create(
        dataset=dataset, name="Question", data_type="text", source="OTHERS"
    )
    rows = [Row.objects.create(dataset=dataset, order=n) for n in range(2)]
    for row, value in zip(rows, ["Alpha", "Beta"], strict=True):
        Cell.objects.create(dataset=dataset, row=row, column=column, value=value)
    split_id = str(uuid.uuid4())
    metadata = {
        "snapshot_format": "dataset-rows-v1",
        "columns": [
            {
                "id": str(column.id),
                "name": column.name,
                "data_type": "text",
                "source": "OTHERS",
                "metadata": {},
            }
        ],
        "splits": [{"id": split_id, "name": "Saved split", "color": "blue"}],
    }
    version = DatasetVersion.objects.create(dataset=dataset, metadata=metadata)
    for row, value in zip(rows, ["Alpha", "Beta"], strict=True):
        DatasetVersionItem.objects.create(
            dataset_version=version,
            example_id=DatasetVersionItem.example_id_for_legacy_row(row.id),
            legacy_row=row,
            input={"values": {str(column.id): value}},
            metadata={
                "row_id": str(row.id),
                "order": row.order,
                "split_ids": [split_id] if row.order == 0 else [],
                "metadata": {"source": {"type": "manual"}},
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-02T00:00:00Z",
            },
        )
    return dataset, version, rows, column, split_id


def table_url(dataset, version):
    return reverse(
        "dataset-version-table",
        kwargs={
            "dataset_id": dataset.id,
            "version_id": version.id,
        },
    )


def read_table(client, dataset, version, **query):
    response = client.get(table_url(dataset, version), query)
    assert response.status_code == 200, response.data
    assert response.data["status"] is True
    return response.json()["result"]


def test_saved_table_uses_frozen_values_after_live_changes(auth_client, saved_table):
    dataset, version, rows, column, split_id = saved_table
    first = read_table(auth_client, dataset, version)
    assert first["metadata"]["total_rows"] == 2
    assert first["metadata"]["dataset_name"] == "Saved dataset"
    assert first["metadata"]["splits"] == [
        {"id": split_id, "name": "Saved split", "color": "blue"}
    ]
    assert first["column_config"][0]["name"] == "Question"
    assert first["table"][0]["version_item_id"] == str(
        version.items.get(metadata__row_id=str(rows[0].id)).id
    )
    cell = first["table"][0][str(column.id)]
    assert cell == {
        "cell_id": None,
        "cell_value": "Alpha",
        "status": "pass",
        "metadata": {
            "response_time_ms": None,
            "token_count": None,
            "annotation": None,
        },
        "value_infos": [],
        "feedback_info": {},
    }
    assert first["table"][0]["row_meta"] == {
        "source": {"type": "manual"},
        "split_ids": [split_id],
        "metadata": {"source": {"type": "manual"}},
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z",
        "change": None,
    }
    Cell.objects.filter(dataset=dataset).update(value="MUTATED")
    Column.objects.filter(id=column.id).update(name="Renamed", deleted=True)
    Row.objects.filter(dataset=dataset).update(order=99, deleted=True)
    DatasetVersionItem.objects.filter(dataset_version=version).update(legacy_row=None)
    assert read_table(auth_client, dataset, version) == first
    assert [r["row_id"] for r in first["table"]] == [str(r.id) for r in rows]


def test_saved_table_pagination_selection_and_empty_page(auth_client, saved_table):
    dataset, version, rows, column, _ = saved_table
    result = read_table(auth_client, dataset, version, page_size=1)
    assert result["metadata"]["total_pages"] == 2
    assert result["metadata"]["has_more"] is True
    assert result["metadata"]["next_page_index"] == 1
    assert result["table"][0][str(column.id)]["cell_value"] == "Alpha"
    result = read_table(
        auth_client, dataset, version, page_size=1, current_page_index=1
    )
    assert result["metadata"]["has_more"] is False
    assert result["metadata"]["next_page_index"] is None
    assert result["table"][0][str(column.id)]["cell_value"] == "Beta"
    result = read_table(auth_client, dataset, version, row_ids=str(rows[1].id))
    assert result["metadata"]["total_rows"] == 1
    assert [r["row_id"] for r in result["table"]] == [str(rows[1].id)]
    result = read_table(auth_client, dataset, version, current_page_index=9)
    assert result["table"] == []
    assert result["metadata"]["total_rows"] == 2


def test_saved_table_filters_search_and_sort(auth_client, saved_table):
    dataset, version, rows, column, split_id = saved_table
    filters = [
        {
            "column_id": "system:splits",
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "in",
                "filter_value": [split_id],
            },
        }
    ]
    result = read_table(auth_client, dataset, version, filters=json.dumps(filters))
    assert [r["row_id"] for r in result["table"]] == [str(rows[0].id)]
    result = read_table(
        auth_client,
        dataset,
        version,
        search=json.dumps(
            {
                "key": "BETA",
                "type": ["text"],
            }
        ),
    )
    assert [r["row_id"] for r in result["table"]] == [str(rows[1].id)]
    result = read_table(
        auth_client,
        dataset,
        version,
        sort=json.dumps(
            [
                {
                    "column_id": str(column.id),
                    "type": "descending",
                }
            ]
        ),
    )
    assert [r["row_id"] for r in result["table"]] == [str(rows[1].id), str(rows[0].id)]
    filters = [
        {
            "column_id": str(column.id),
            "filter_config": {
                "filter_type": "text",
                "filter_op": "contains",
                "filter_value": "lph",
            },
        }
    ]
    result = read_table(auth_client, dataset, version, filters=json.dumps(filters))
    assert [r["row_id"] for r in result["table"]] == [str(rows[0].id)]


def next_version(dataset, previous, column):
    version = DatasetVersion.objects.create(
        dataset=dataset,
        parent_version=previous,
        metadata=copy.deepcopy(previous.metadata),
    )
    item = previous.items.order_by("created_at").first()
    DatasetVersionItem.objects.create(
        dataset_version=version,
        example_id=item.example_id,
        input={"values": {str(column.id): "Changed"}},
        metadata=item.metadata,
    )
    added_id = str(uuid.uuid4())
    DatasetVersionItem.objects.create(
        dataset_version=version,
        input={"values": {str(column.id): "New"}},
        metadata={"row_id": added_id, "order": 2, "split_ids": [], "metadata": {}},
    )
    return version, added_id


def test_saved_table_comparison_modes_read_both_frozen_sides(auth_client, saved_table):
    dataset, old, rows, column, _ = saved_table
    new, added_id = next_version(dataset, old, column)
    result = read_table(auth_client, dataset, old, change="modified")
    assert result["table"][0][str(column.id)]["cell_value"] == "Alpha"
    assert result["table"][0]["row_meta"]["change"] == {
        "kind": "modified",
        "against": 2,
        "changed_column_ids": [str(column.id)],
        "latest_values": {str(column.id): "Changed"},
    }
    result = read_table(auth_client, dataset, old, change="deleted")
    assert [r["row_id"] for r in result["table"]] == [str(rows[1].id)]
    assert result["table"][0]["row_meta"]["change"] == {
        "kind": "deleted_later",
        "against": 2,
    }
    result = read_table(auth_client, dataset, old, change="added")
    assert [r["row_id"] for r in result["table"]] == [added_id]
    assert result["metadata"]["as_of"]["latest_view"] is True
    result = read_table(auth_client, dataset, new, compare="in", change="deleted")
    assert [r["row_id"] for r in result["table"]] == [str(rows[1].id)]
    assert result["table"][0][str(column.id)]["cell_value"] == "Beta"
    assert result["table"][0]["row_meta"]["change"] == {
        "kind": "deleted",
        "version": 2,
    }
    result = read_table(auth_client, dataset, new, compare="in", change="modified")
    assert result["table"][0]["row_meta"]["change"] == {
        "kind": "modified",
        "against": 1,
        "changed_column_ids": [str(column.id)],
        "previous_values": {str(column.id): "Alpha"},
    }
    result = read_table(auth_client, dataset, old, compare="in", change="added")
    assert result["metadata"]["total_rows"] == 2


def test_saved_table_preserves_missing_and_null(auth_client, saved_table):
    dataset, version, rows, column, _ = saved_table
    items = list(version.items.order_by("created_at"))
    DatasetVersionItem.objects.filter(id=items[0].id).update(input={"values": {}})
    DatasetVersionItem.objects.filter(id=items[1].id).update(
        input={"values": {str(column.id): None}}
    )
    result = read_table(auth_client, dataset, version)
    assert str(column.id) not in result["table"][0]
    assert result["table"][1][str(column.id)]["cell_value"] is None


@pytest.mark.parametrize(
    "query,field",
    [
        ({"page_size": 0}, "page_size"),
        ({"page_size": 501}, "page_size"),
        ({"current_page_index": -1}, "current_page_index"),
        ({"row_ids": "not-a-uuid"}, "row_ids"),
        ({"compare": "other"}, "compare"),
        ({"change": "other"}, "change"),
        ({"filters": "not-json"}, "filters"),
        ({"sort": "{}"}, "sort"),
        ({"search": "[]"}, "search"),
        ({"unexpected": "yes"}, "unexpected"),
    ],
)
def test_saved_table_rejects_invalid_query(auth_client, saved_table, query, field):
    dataset, version, *_ = saved_table
    response = auth_client.get(table_url(dataset, version), query)
    assert response.status_code == 400
    assert response.data["status"] is False
    assert field in response.data["details"]


@pytest.mark.parametrize("hidden_by", ["organization", "workspace", "deleted"])
def test_saved_table_hides_inaccessible_dataset(
    auth_client, organization, workspace, user, hidden_by
):
    other_org = (
        Organization.objects.create(name="Other")
        if hidden_by == "organization"
        else organization
    )
    other_workspace = (
        Workspace.no_workspace_objects.create(
            name="Other", organization=other_org, created_by=user, is_default=False
        )
        if hidden_by in {"organization", "workspace"}
        else workspace
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Hidden",
        organization=other_org,
        workspace=other_workspace,
        deleted=hidden_by == "deleted",
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    response = auth_client.get(table_url(dataset, version))
    assert response.status_code == 404
    assert response.data["result"] == "Dataset version not found"


def test_saved_table_rejects_other_dataset_and_deleted_version(
    auth_client, saved_table, organization, workspace
):
    dataset, version, *_ = saved_table
    other = Dataset.objects.create(
        name="Other", organization=organization, workspace=workspace
    )
    assert auth_client.get(table_url(other, version)).status_code == 404
    DatasetVersion.objects.filter(id=version.id).update(deleted=True)
    assert auth_client.get(table_url(dataset, version)).status_code == 404


def test_saved_table_refuses_arbitrary_items_without_live_fallback(
    auth_client, saved_table
):
    dataset, *_ = saved_table
    version = DatasetVersion.objects.create(dataset=dataset)
    DatasetVersionItem.objects.create(dataset_version=version, input={"q": "x"})
    response = auth_client.get(table_url(dataset, version))
    assert response.status_code == 409
    assert response.data["result"] == "Dataset version has no row snapshot"


def test_saved_table_get_never_mutates_snapshot(auth_client, saved_table):
    dataset, version, *_ = saved_table
    before = list(version.items.order_by("id").values())
    read_table(auth_client, dataset, version)
    assert list(version.items.order_by("id").values()) == before
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 1


def test_saved_table_numbers_include_hidden_versions(auth_client, saved_table):
    dataset, old, _rows, column, _ = saved_table
    new, _ = next_version(dataset, old, column)
    DatasetVersion.objects.filter(id=old.id).update(deleted=True)
    result = read_table(auth_client, dataset, new, compare="in", change="modified")
    assert result["metadata"]["as_of"] == {
        "number": 2,
        "latest_number": 2,
        "compare": "in",
        "change": "modified",
        "latest_view": False,
    }
    assert result["table"][0]["row_meta"]["change"]["previous_values"] == {
        str(column.id): "Alpha",
    }


def test_saved_table_empty_snapshot_is_not_a_live_table(auth_client, saved_table):
    dataset, old, *_ = saved_table
    empty = DatasetVersion.objects.create(dataset=dataset, metadata=old.metadata)
    result = read_table(auth_client, dataset, empty)
    assert result["table"] == []
    assert result["metadata"]["total_rows"] == 0
    assert result["metadata"]["total_pages"] == 0
    assert result["metadata"]["next_page_index"] is None


def test_saved_table_omits_deleted_items(auth_client, saved_table):
    dataset, version, rows, _column, _ = saved_table
    item = version.items.get(metadata__row_id=str(rows[0].id))
    DatasetVersionItem.objects.filter(id=item.id).update(deleted=True)
    result = read_table(auth_client, dataset, version)
    assert [r["row_id"] for r in result["table"]] == [str(rows[1].id)]


def test_saved_table_no_split_and_archived_filters(auth_client, saved_table):
    dataset, version, rows, _column, _ = saved_table
    filters = [
        {
            "column_id": "system:splits",
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "in",
                "filter_value": ["__none__"],
            },
        }
    ]
    result = read_table(auth_client, dataset, version, filters=json.dumps(filters))
    assert [r["row_id"] for r in result["table"]] == [str(rows[1].id)]
    item = version.items.get(metadata__row_id=str(rows[1].id))
    meta = copy.deepcopy(item.metadata)
    meta["metadata"]["status"] = "archived"
    DatasetVersionItem.objects.filter(id=item.id).update(metadata=meta)
    result = read_table(auth_client, dataset, version)
    assert [r["row_id"] for r in result["table"]] == [str(rows[0].id)]
    filters = [
        {
            "column_id": "system:status",
            "filter_config": {
                "filter_type": "categorical",
                "filter_op": "in",
                "filter_value": ["archived"],
            },
        }
    ]
    result = read_table(auth_client, dataset, version, filters=json.dumps(filters))
    assert [r["row_id"] for r in result["table"]] == [str(rows[1].id)]


def test_saved_table_does_not_query_live_cell_row_or_column(auth_client, saved_table):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    dataset, version, *_ = saved_table
    with CaptureQueriesContext(connection) as queries:
        result = read_table(auth_client, dataset, version)
    assert result["metadata"]["total_rows"] == 2
    for query in queries.captured_queries:
        for table in ("model_hub_cell", "model_hub_row", "model_hub_column"):
            assert f'FROM "{table}"' not in query["sql"]
            assert f'JOIN "{table}"' not in query["sql"]


def test_saved_table_requires_authentication(saved_table):
    from rest_framework.test import APIRequestFactory

    from model_hub.views.dataset_version_table import DatasetVersionTableView

    dataset, version, *_ = saved_table
    response = DatasetVersionTableView.as_view(authentication_classes=[])(
        APIRequestFactory().get(table_url(dataset, version)),
        dataset_id=dataset.id,
        version_id=version.id,
    )
    assert response.status_code == 403


def test_saved_table_refuses_unknown_snapshot_column(auth_client, saved_table):
    dataset, version, *_ = saved_table
    response = auth_client.get(
        table_url(dataset, version),
        {
            "sort": json.dumps(
                [
                    {"column_id": str(uuid.uuid4()), "type": "ascending"},
                ]
            )
        },
    )
    assert response.status_code == 400


def test_saved_table_read_does_not_require_workspace_write_access(
    auth_client, saved_table, monkeypatch
):
    from accounts.models.user import User

    monkeypatch.setattr(User, "can_write_to_workspace", lambda *_: False)
    dataset, version, *_ = saved_table
    assert read_table(auth_client, dataset, version)["metadata"]["total_rows"] == 2


@pytest.mark.parametrize(
    "source,wanted",
    [
        ({"kind": "session"}, "session"),
        ({"type": "session"}, "session"),
        ({"type": "trace"}, "trace"),
        ({"kind": None, "type": "trace"}, "trace"),
        ({"kind": "session", "type": "trace"}, "session"),
        ({"type": "upload"}, "file"),
        ({"kind": "upload"}, "file"),
    ],
)
def test_saved_table_source_kind_uses_grid_filter(
    auth_client, saved_table, source, wanted
):
    dataset, version, rows, _column, _ = saved_table
    item = version.items.get(metadata__row_id=str(rows[0].id))
    saved = copy.deepcopy(item.metadata)
    saved["metadata"]["source"] = source
    DatasetVersionItem.objects.filter(id=item.id).update(metadata=saved)
    result = read_table(
        auth_client,
        dataset,
        version,
        filters=json.dumps(
            [
                {
                    "column_id": "system:source_kind",
                    "filter_config": {
                        "filter_type": "categorical",
                        "filter_op": "equals",
                        "filter_value": wanted,
                    },
                }
            ]
        ),
    )
    assert [r["row_id"] for r in result["table"]] == [str(rows[0].id)]
    assert result["table"][0]["row_meta"]["source"] == source


def test_saved_table_projects_frozen_row_attributes(auth_client, saved_table):
    dataset, version, rows, _column, _ = saved_table
    item = version.items.get(metadata__row_id=str(rows[0].id))
    saved = copy.deepcopy(item.metadata)
    attributes = {
        "status": "needs_review",
        "status_reason": "Confirm the expected reply",
        "kind": "conversation",
        "expected_source": {"type": "human"},
        "production": {
            "outcome": "fail",
            "criterion": "Resolution",
            "template_id": "judge",
            "reason": "No callback",
            "failing_turn": 2,
        },
        "content": {"language": "en"},
        "tags": ["review"],
    }
    saved["metadata"].update(attributes)
    DatasetVersionItem.objects.filter(id=item.id).update(metadata=saved)
    Row.objects.filter(id=rows[0].id).update(metadata={"status": "approved"})
    result = read_table(auth_client, dataset, version, row_ids=str(rows[0].id))
    assert result["table"][0]["row_meta"] == {
        **attributes,
        "source": {"type": "manual"},
        "split_ids": saved["split_ids"],
        "metadata": saved["metadata"],
        "created_at": saved["created_at"],
        "updated_at": saved["updated_at"],
        "change": None,
    }


def test_saved_table_marks_selected_row_restored_in_latest(auth_client, saved_table):
    dataset, first, rows, column, _ = saved_table
    deleted = DatasetVersion.objects.create(
        dataset=dataset,
        parent_version=first,
        metadata=first.metadata,
    )
    source = first.items.get(metadata__row_id=str(rows[0].id))
    restored = DatasetVersion.objects.create(
        dataset=dataset,
        parent_version=deleted,
        metadata=first.metadata,
    )
    restored_item = DatasetVersionItem.objects.create(
        dataset_version=restored,
        example_id=source.example_id,
        input=source.input,
        metadata=source.metadata,
    )
    # Live rows deliberately disagree with the saved latest snapshot.
    Row.objects.filter(dataset=dataset).update(deleted=True)
    result = read_table(auth_client, dataset, deleted, compare="in", change="deleted")
    assert [r["row_id"] for r in result["table"]] == [str(r.id) for r in rows]
    assert result["table"][0]["row_meta"]["change"] == {
        "kind": "deleted",
        "version": 2,
        "in_latest": True,
        "restored_in": 3,
    }
    assert result["table"][1]["row_meta"]["change"] == {
        "kind": "deleted",
        "version": 2,
    }
    assert result["table"][0]["version_item_id"] == str(source.id)
    current = read_table(auth_client, dataset, restored)
    assert current["table"][0]["version_item_id"] == str(restored_item.id)
    assert current["table"][0][str(column.id)]["cell_value"] == "Alpha"


def test_saved_column_roles_are_captured_once_and_preserved_on_copy(
    auth_client, saved_table, user
):
    from model_hub.services.dataset_version_service import (
        DatasetVersionItemInput,
        create_dataset_version,
    )

    dataset, original, rows, column, _ = saved_table
    columns = [column] + [
        Column.objects.create(
            dataset=dataset,
            name=name,
            data_type="text",
            source="OTHERS",
        )
        for name in ("Answer", "Category")
    ]
    config = {
        str(c.id): {"role": role, "is_visible": True}
        for c, role in zip(columns, ["input", "expected", "metadata"], strict=True)
    }
    Dataset.objects.filter(id=dataset.id).update(column_config=config)
    metadata = copy.deepcopy(original.metadata)
    metadata["columns"] = [
        {
            "id": str(c.id),
            "name": c.name,
            "data_type": c.data_type,
            "source": c.source,
            "metadata": {},
        }
        for c in columns
    ]
    source = original.items.get(metadata__row_id=str(rows[0].id))
    items = [
        DatasetVersionItemInput(
            example_id=source.example_id,
            metadata=source.metadata,
            input={
                "values": {
                    str(c.id): value
                    for c, value in zip(
                        columns,
                        ["Question", "Saved answer", "Saved category"],
                        strict=True,
                    )
                }
            },
        )
    ]
    version = create_dataset_version(
        dataset=dataset,
        items=items,
        created_by=user,
        metadata=metadata,
    )
    version.refresh_from_db()
    assert version.metadata["column_config"] == config
    assert "column_config" not in metadata
    Dataset.objects.filter(id=dataset.id).update(
        column_config={
            str(c.id): {"role": "metadata", "is_visible": False} for c in columns
        }
    )
    Column.objects.filter(dataset=dataset).update(name="Live name")
    result = read_table(auth_client, dataset, version)
    assert [c["role"] for c in result["column_config"]] == [
        "input",
        "expected",
        "metadata",
    ]
    assert [c["name"] for c in result["column_config"]] == [
        "Question",
        "Answer",
        "Category",
    ]
    assert [c["is_visible"] for c in result["column_config"]] == [True] * 3
    copied = create_dataset_version(
        dataset=dataset,
        items=items,
        created_by=user,
        metadata=version.metadata,
        parent_version=version,
    )
    copied.refresh_from_db()
    assert copied.metadata["column_config"] == config
    assert (
        read_table(auth_client, dataset, copied)["column_config"]
        == (result["column_config"])
    )
