"""Shipped Save dialog payloads and bounded history regressions."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.tests.test_dataset_version_save import (
    _save,  # noqa: F401
    _url,
    saved_row,  # noqa: F401
    version_api_dataset,  # noqa: F401
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def test_frontend_mixed_changes_and_temporary_row_mapping(auth_client, saved_row):
    dataset, column, split, row, old = saved_row
    result = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "add_row",
                "temp_id": "new-1",
                "cells": {"Question": "New"},
                "split_ids": [],
                "split_names": ["Imported"],
                "metadata": {},
                "source": {"type": "production", "label": "Review"},
                "production": {"outcome": "failed"},
                "expected_source": "human",
                "kind": "example",
                "content": {"msg": "New"},
                "status": "draft",
            },
            {
                "op": "update_cell",
                "row_id": "new-1",
                "column_id": str(column.id),
                "value": "Updated",
                "source": {"type": "review"},
            },
            {
                "op": "set_status",
                "row_ids": [str(row.id)],
                "status": "archived",
                "reason": "Retired",
            },
            {
                "op": "set_tags",
                "row_ids": [str(row.id)],
                "add": [" reviewed "],
                "remove": [],
            },
            {
                "op": "set_environment",
                "image": "sandbox:2",
                "resources": {"cpu": 2, "memory_gb": 4},
            },
        ],
    )
    added = Row.objects.get(pk=result["row_id_map"]["new-1"])
    assert Cell.objects.get(row=added, column=column).value == "Updated"
    assert added.metadata["production"] == {"outcome": "failed"}
    assert added.metadata["expected_source"] == {"kind": "human"}
    assert list(added.split_memberships.values_list("split__name", flat=True)) == [
        "Imported"
    ]
    row.refresh_from_db()
    assert row.metadata["status"] == "archived"
    assert row.metadata["status_reason"] == "Retired"
    assert row.metadata["metadata"]["tags"] == ["reviewed"]
    dataset.refresh_from_db()
    assert dataset.dataset_config["environment"] == {
        "image": "sandbox:2",
        "resources": {"cpu": 2, "memory_gb": 4},
    }
    assert result["version"]["row_count"] == 2


def test_selection_delete_uses_filters_and_exclusions(auth_client, saved_row):
    dataset, column, _, row, old = saved_row
    added = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "add_row",
                "temp_id": "keep",
                "cells": {str(column.id): "Before"},
                "metadata": {},
                "split_ids": [],
            },
        ],
    )
    kept_id = added["row_id_map"]["keep"]
    deleted = _save(
        auth_client,
        dataset,
        added["version"]["id"],
        operations=[
            {
                "op": "delete_rows",
                "selection": {
                    "filters": [
                        {
                            "column_id": str(column.id),
                            "filter_config": {
                                "filter_type": "text",
                                "filter_op": "equals",
                                "filter_value": "Before",
                            },
                        }
                    ],
                    "exclude_row_ids": [kept_id],
                    "selected_all_rows": True,
                },
            },
        ],
    )
    assert deleted["version"]["row_count"] == 1
    assert list(Row.objects.filter(dataset=dataset).values_list("id", flat=True)) == [
        Row.objects.get(pk=kept_id).id
    ]
    assert not Row.objects.filter(pk=row.id).exists()


def test_deleted_highest_row_keeps_original_number_on_selected_restore(
    auth_client,
    saved_row,
):
    dataset, column, _, row, old = saved_row
    changed = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {"op": "delete_rows", "row_ids": [str(row.id)]},
            {
                "op": "add_row",
                "temp_id": "new",
                "cells": {"Question": "Later"},
                "metadata": {},
                "split_ids": [],
            },
        ],
    )
    restored = _save(
        auth_client,
        dataset,
        changed["version"]["id"],
        operations=[
            {
                "op": "restore_rows",
                "from_version": old["number"],
                "row_ids": [str(row.id)],
            },
        ],
    )
    assert restored["version"]["row_count"] == 2
    row.refresh_from_db()
    assert row.order == 0
    assert Row.objects.get(pk=changed["row_id_map"]["new"]).order == 1


@pytest.mark.parametrize("split_value", [None, 7, {"nested": [1]}, [{"a": [None]}]])
def test_explicit_items_keep_arbitrary_metadata_in_create_and_reads(
    auth_client,
    version_api_dataset,
    split_value,
):
    dataset = version_api_dataset
    example = str(uuid4())
    item = {
        "example_id": example,
        "input": {"a": 1},
        "metadata": {"split_ids": split_value},
    }
    parent = auth_client.post(_url(dataset), {"items": [item]}, format="json")
    assert parent.status_code == 201
    child = auth_client.post(
        _url(dataset),
        {
            "items": [item],
            "parent_version_id": parent.json()["result"]["id"],
        },
        format="json",
    )
    assert child.status_code == 201
    expected = {"added": 0, "modified": 0, "deleted": 0, "split_changes": 0}
    assert child.json()["result"]["counts"] == expected
    detail = auth_client.get(_url(dataset, child.json()["result"]["id"]))
    assert detail.status_code == 200
    assert detail.json()["result"]["items"][0]["metadata"] == item["metadata"]
    assert detail.json()["result"]["version"]["counts"] == expected
    history = auth_client.get(_url(dataset))
    assert history.status_code == 200
    assert history.json()["result"]["versions"][0]["counts"] == expected


def test_history_and_detail_never_hydrate_unrequested_item_payloads(
    auth_client,
    version_api_dataset,
    monkeypatch,
):
    dataset = version_api_dataset
    parent = None
    for _ in range(6):
        version = DatasetVersion.objects.create(dataset=dataset, parent_version=parent)
        DatasetVersionItem.objects.bulk_create(
            [
                DatasetVersionItem(
                    dataset_version=version,
                    example_id=uuid4(),
                    input={"large": "x" * 8192},
                )
                for _ in range(30)
            ]
        )
        parent = version
    hydrated = []
    original = DatasetVersionItem.from_db.__func__

    def track(cls, db, fields, values):
        hydrated.append(tuple(fields))
        return original(cls, db, fields, values)

    monkeypatch.setattr(DatasetVersionItem, "from_db", classmethod(track))
    queries = []
    for limit in (1, 6):
        with CaptureQueriesContext(connection) as captured:
            response = auth_client.get(_url(dataset), {"limit": limit})
        assert response.status_code == 200
        assert len(response.json()["result"]["versions"]) == limit
        assert hydrated == []
        queries.append(len(captured))
    assert queries[0] == queries[1]
    response = auth_client.get(_url(dataset, parent.id), {"limit": 2})
    assert response.status_code == 200
    assert len(hydrated) == 3  # requested page plus the existing has_more probe
    assert len(response.json()["result"]["items"]) == 2


def test_schema_rejection_matches_dialog_envelope_and_is_atomic(
    auth_client,
    saved_row,
):
    dataset, column, _, row, old = saved_row
    dataset.dataset_config = {
        "schema": {
            "enforce": "reject",
            "declared": {
                "type": "object",
                "properties": {"Question": {"type": "string"}},
                "required": ["Question"],
            },
        }
    }
    dataset.save(update_fields=["dataset_config"])
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "operations": [
                {
                    "op": "add_row",
                    "temp_id": "new-1",
                    "cells": {"Question": 9},
                    "metadata": {},
                    "split_ids": [],
                },
            ],
        },
        format="json",
    )
    assert response.status_code == 422
    assert response.json() == {
        "status": False,
        "result": {
            "code": "schema_violation",
            "message": "1 change doesn't match the schema",
            "violations": [
                {
                    "temp_id": "new-1",
                    "row_label": "New row",
                    "column": "Question",
                    "column_id": str(column.id),
                    "path": "Question",
                    "message": "9 is not of type 'string'",
                }
            ],
        },
    }
    assert Row.objects.filter(dataset=dataset).count() == 1
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    assert Cell.objects.get(row=row, column=column).value == "Before"


@pytest.mark.parametrize(
    "kind,raw,expected",
    [
        ("trim_whitespace", " hello ", "hello"),
        (
            "remove_system_messages",
            [{"role": "system", "content": "x"}, {"role": "user", "content": "y"}],
            [{"role": "user", "content": "y"}],
        ),
        (
            "to_openai_messages",
            [{"speaker": "human", "text": "Hi"}],
            [{"role": "user", "content": "Hi"}],
        ),
        (
            "to_openai_tools",
            [{"name": "lookup", "input_schema": {"type": "object"}}],
            [
                {
                    "type": "function",
                    "function": {"name": "lookup", "parameters": {"type": "object"}},
                }
            ],
        ),
        ("drop_unknown_fields", {"keep": 1, "drop": 2}, {"keep": 1}),
    ],
)
def test_add_row_applies_frontend_transform_semantics(
    auth_client,
    saved_row,
    kind,
    raw,
    expected,
):
    import json

    dataset, column, _, _, old = saved_row
    dataset.dataset_config = {
        "schema": {
            "transforms": [{"column": "Question", "kind": kind}],
            "declared": {"properties": {"Question": {"properties": {"keep": {}}}}},
        }
    }
    dataset.save(update_fields=["dataset_config"])
    result = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "add_row",
                "temp_id": "new-1",
                "cells": {"Question": raw},
                "metadata": {},
                "split_ids": [],
            },
        ],
    )
    value = Cell.objects.get(row_id=result["row_id_map"]["new-1"], column=column).value
    assert (json.loads(value) if not isinstance(expected, str) else value) == expected


@pytest.mark.parametrize("evolution", ["added", "deleted", "renamed", "type"])
def test_restore_reconciles_historical_definitions(auth_client, saved_row, evolution):
    dataset, column, split, row, old = saved_row
    changed = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(column.id),
                "value": "After",
            },
        ],
    )
    split_id = split.id
    if evolution == "added":
        extra = Column.objects.create(
            dataset=dataset,
            name="Later",
            data_type="text",
            source="OTHERS",
        )
        Cell.objects.create(dataset=dataset, row=row, column=extra, value="Keep")
    elif evolution == "deleted":
        column.delete()
        split.delete()
    elif evolution == "renamed":
        column.name = "Renamed"
        column.save(update_fields=["name"])
        split.name = "Renamed split"
        split.save(update_fields=["name"])
    else:
        column.data_type = "integer"
        column.save(update_fields=["data_type"])
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": changed["version"]["id"],
            "restore_from": old["id"],
        },
        format="json",
    )
    assert response.status_code == (400 if evolution == "type" else 201)
    if evolution == "type":
        assert Cell.objects.get(row=row, column=column).value == "After"
        assert DatasetVersion.objects.filter(dataset=dataset).count() == 3
    else:
        assert Cell.objects.get(row=row, column=column).value == "Before"
        assert list(row.split_memberships.values_list("split_id", flat=True)) == [
            split_id
        ]
        if evolution == "added":
            assert Cell.objects.get(row=row, column=extra).value == "Keep"
        if evolution == "renamed":
            column.refresh_from_db()
            assert column.name == "Renamed"


@pytest.mark.parametrize(
    "value,data_type,expected",
    [
        (False, "boolean", "false"),
        (0, "integer", "0"),
        ({"nested": [None, True]}, "json", '{"nested": [null, true]}'),
    ],
)
def test_save_preserves_typed_values(
    auth_client,
    saved_row,
    value,
    data_type,
    expected,
):
    dataset, _, _, _, old = saved_row
    column = Column.objects.create(
        dataset=dataset,
        name="Typed",
        data_type=data_type,
        source="OTHERS",
    )
    result = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "add_row",
                "temp_id": "typed",
                "cells": {str(column.id): value},
                "metadata": {},
                "split_ids": [],
            }
        ],
    )
    assert (
        Cell.objects.get(
            row_id=result["row_id_map"]["typed"],
            column=column,
        ).value
        == expected
    )


def test_unchanged_encoded_transform_preserves_stored_bytes(auth_client, saved_row):
    dataset, column, _, _, old = saved_row
    raw = '[ { "role": "user", "content": "hello" } ]'
    dataset.dataset_config = {
        "schema": {
            "transforms": [{"column": column.name, "kind": "remove_system_messages"}],
        }
    }
    dataset.save(update_fields=["dataset_config"])
    result = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "add_row",
                "temp_id": "new",
                "cells": {column.name: raw},
                "metadata": {},
                "split_ids": [],
            }
        ],
    )
    assert (
        Cell.objects.get(
            row_id=result["row_id_map"]["new"],
            column=column,
        ).value
        == raw
    )


def test_invalid_selection_rolls_back_previous_operations(auth_client, saved_row):
    dataset, column, _, row, old = saved_row
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(column.id),
                    "value": "Must not persist",
                },
                {
                    "op": "delete_rows",
                    "selection": {
                        "filters": [
                            {
                                "column_id": str(column.id),
                                "filter_config": {},
                            }
                        ],
                        "exclude_row_ids": [],
                    },
                },
            ],
        },
        format="json",
    )
    assert response.status_code == 400
    assert Cell.objects.get(row=row, column=column).value == "Before"
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
