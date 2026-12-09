"""Wire payload, nested schema, sparse restore and history regressions."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import json

import pytest

from model_hub.models.dataset_splits import DatasetSplit
from model_hub.models.dataset_versions import DatasetVersion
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


def _history_version(client, dataset, version):
    response = client.get(_url(dataset))
    assert response.status_code == 200
    return next(
        v for v in response.json()["result"]["versions"] if v["id"] == version["id"]
    )


def test_import_and_pending_review_hints_survive_mixed_submission(
    auth_client,
    saved_row,
):
    dataset, column, split, row, old = saved_row
    source = {
        "kind": "review_correction",
        "correction_id": "correction-1",
        "reviewer": {"id": "reviewer-1", "name": "Reviewer", "outside": True},
        "queue_name": "Quality review",
    }
    # Exact toChangeSetOps / toPendingOps / CorrectionsBlock wire shapes after
    # toOperations removes only id, at and before. Hints are not row metadata.
    result = _save(
        auth_client,
        dataset,
        old["id"],
        description="Mixed changes",
        operations=[
            {
                "op": "add_row",
                "temp_id": "imp-batch-1",
                "kind": "row",
                "source": None,
                "expected_source": "empty",
                "cells": {str(column.id): "Add Data"},
                "split_ids": [str(split.id)],
                "description_hint": "Imported 1 row",
            },
            {
                "op": "add_row",
                "temp_id": "file-batch-1",
                "kind": "row",
                "source": {"kind": "file", "file_name": "sample.csv"},
                "cells": {str(column.id): "File row"},
                "split_ids": [],
                "split_names": ["Imported"],
                "metadata": {"tags": ["file"]},
                "status": "approved",
                "description_hint": "Uploaded rows",
            },
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(column.id),
                "value": "Upserted",
                "description_hint": "Uploaded rows",
            },
            {
                "op": "set_tags",
                "row_ids": [str(row.id)],
                "add": ["imported"],
                "remove": [],
                "description_hint": "Uploaded rows",
            },
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(column.id),
                "value": "Reviewed",
                "source": source,
                "description_hint": "Review corrections",
            },
            {
                "op": "set_environment",
                "image": "sandbox:2",
                "description_hint": "Environment note",
            },
            {
                "op": "set_row_metadata",
                "row_id": str(row.id),
                "metadata": {"checked": True},
            },
        ],
    )
    assert set(result["row_id_map"]) == {"imp-batch-1", "file-batch-1"}
    assert result["version"]["description"] == "Mixed changes"
    for temp, value in (("imp-batch-1", "Add Data"), ("file-batch-1", "File row")):
        added = Row.objects.get(pk=result["row_id_map"][temp])
        assert Cell.objects.get(row=added, column=column).value == value
        assert "description_hint" not in added.metadata
    row.refresh_from_db()
    assert Cell.objects.get(row=row, column=column).value == "Reviewed"
    assert row.metadata["cell_sources"][str(column.id)] == {
        **source,
        "by": {"id": str(dataset.user_id), "name": dataset.user.name},
    }
    assert row.metadata["metadata"]["tags"] == ["imported"]
    assert row.metadata["metadata"]["checked"] is True
    assert "description_hint" not in row.metadata
    dataset.refresh_from_db()
    assert dataset.dataset_config["environment"] == {"image": "sandbox:2"}
    detail = auth_client.get(_url(dataset, result["version"]["id"]))
    assert detail.status_code == 200
    assert detail.json()["result"]["version"] == result["version"]
    assert _history_version(auth_client, dataset, result["version"])["counts"] == {
        "added": 2,
        "modified": 1,
        "deleted": 0,
        "split_changes": 2,
    }


@pytest.mark.parametrize("workflow", ["add_data", "file_import", "upsert", "review"])
def test_each_import_or_review_payload_accepts_description_hint(
    auth_client,
    saved_row,
    workflow,
):
    dataset, column, _, row, old = saved_row
    source = {
        "kind": "review_correction",
        "correction_id": "correction-1",
        "reviewer": None,
        "queue_name": "Quality review",
    }
    operations = {
        "add_data": {
            "op": "add_row",
            "temp_id": "imp-1",
            "kind": "row",
            "source": None,
            "expected_source": "empty",
            "cells": {str(column.id): "Imported"},
            "split_ids": [],
            "description_hint": "Imported 1 row",
        },
        "file_import": {
            "op": "add_row",
            "temp_id": "file-1",
            "kind": "row",
            "source": None,
            "cells": {str(column.id): "Imported"},
            "split_ids": [],
            "description_hint": "Uploaded sample.csv",
        },
        "upsert": {
            "op": "update_cell",
            "row_id": str(row.id),
            "column_id": str(column.id),
            "value": "Imported",
            "description_hint": "Uploaded sample.csv; 1 row updated",
        },
        "review": {
            "op": "update_cell",
            "row_id": str(row.id),
            "column_id": str(column.id),
            "value": "Imported",
            "source": source,
            "description_hint": "Review corrections",
        },
    }
    op = operations[workflow]
    result = _save(auth_client, dataset, old["id"], operations=[op])
    row_id = result["row_id_map"].get(op.get("temp_id"), str(row.id))
    assert Cell.objects.get(row_id=row_id, column=column).value == "Imported"
    assert result["version"]["description"] == ""
    assert "description_hint" not in Row.objects.get(pk=row_id).metadata
    detail = auth_client.get(_url(dataset, result["version"]["id"]))
    assert detail.status_code == 200
    item = next(
        i for i in detail.json()["result"]["items"] if i["metadata"]["row_id"] == row_id
    )
    assert item["input"] == {"values": {str(column.id): "Imported"}}


@pytest.mark.parametrize("hint", [None, 7, False, [], {}])
def test_description_hint_rejects_nontext_and_rolls_back(
    auth_client,
    saved_row,
    hint,
):
    dataset, column, _, row, old = saved_row
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "operations": [
                {
                    "op": "add_row",
                    "cells": {"Question": "New"},
                    "split_names": ["Must roll back"],
                },
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(column.id),
                    "value": "After",
                    "description_hint": hint,
                },
            ],
        },
        format="json",
    )
    assert response.status_code == 400
    assert response.json() == {
        "status": False,
        "result": "description_hint must be text.",
    }
    assert Cell.objects.get(row=row, column=column).value == "Before"
    assert Row.objects.filter(dataset=dataset).count() == 1
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    assert not DatasetSplit.objects.filter(
        dataset=dataset,
        name="Must roll back",
    ).exists()


@pytest.mark.parametrize(
    "rule,initial,value,path,message",
    [
        (
            {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
            },
            {"answer": "yes"},
            {},
            "Payload.answer",
            "Required field is missing",
        ),
        (
            {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"answer": {"type": "string"}},
                    "required": ["answer"],
                },
            },
            [{"answer": "yes"}],
            [{}],
            "Payload.0.answer",
            "Required field is missing",
        ),
        (
            {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "additionalProperties": False,
            },
            {"answer": "yes"},
            {"answer": "yes", "extra": True},
            "Payload.extra",
            "Additional properties are not allowed ('extra' was unexpected)",
        ),
        (
            {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"answer": {"type": "string"}},
                    "additionalProperties": False,
                },
            },
            [{"answer": "yes"}],
            [{"answer": "yes", "extra": True}],
            "Payload.0.extra",
            "Additional properties are not allowed ('extra' was unexpected)",
        ),
    ],
)
def test_nested_schema_edit_reports_owning_column_and_rolls_back(
    auth_client,
    saved_row,
    rule,
    initial,
    value,
    path,
    message,
):
    dataset, column, _, row, old = saved_row
    payload = Column.objects.create(
        dataset=dataset,
        name="Payload",
        data_type="json",
        source="OTHERS",
    )
    cell = Cell.objects.create(
        dataset=dataset,
        row=row,
        column=payload,
        value=json.dumps(initial),
    )
    # A top-level field with the same name must not satisfy an inner required.
    answer = Column.objects.create(
        dataset=dataset,
        name="answer",
        data_type="text",
        source="OTHERS",
    )
    Cell.objects.create(dataset=dataset, row=row, column=answer, value="top level")
    dataset.dataset_config = {
        "schema": {
            "enforce": "reject",
            "declared": {
                "type": "object",
                "properties": {"Payload": rule},
            },
        }
    }
    dataset.save(update_fields=["dataset_config"])
    config = dataset.dataset_config
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "operations": [
                {
                    "op": "add_row",
                    "cells": {"Question": "New"},
                    "split_names": ["Must roll back"],
                },
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(column.id),
                    "value": "After",
                },
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(payload.id),
                    "value": value,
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
                    "row_id": str(row.id),
                    "row_label": "Row 1",
                    "column": "Payload",
                    "column_id": str(payload.id),
                    "path": path,
                    "message": message,
                }
            ],
        },
    }
    cell.refresh_from_db()
    dataset.refresh_from_db()
    assert cell.value == json.dumps(initial)
    assert dataset.dataset_config == config
    assert Cell.objects.get(row=row, column=column).value == "Before"
    assert Row.objects.filter(dataset=dataset).count() == 1
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    assert not DatasetSplit.objects.filter(
        dataset=dataset,
        name="Must roll back",
    ).exists()


@pytest.mark.parametrize("name", ["Undeclared", "Undeclared.with.dot"])
def test_edit_to_undeclared_column_reports_root_additional_property(
    auth_client,
    saved_row,
    name,
):
    dataset, column, _, row, old = saved_row
    extra = Column.objects.create(
        dataset=dataset,
        name=name,
        data_type="text",
        source="OTHERS",
    )
    dataset.dataset_config = {
        "schema": {
            "enforce": "reject",
            "declared": {
                "type": "object",
                "properties": {"Question": {"type": "string"}},
                "additionalProperties": False,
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
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(column.id),
                    "value": "After",
                },
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(extra.id),
                    "value": "Not declared",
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
                    "row_id": str(row.id),
                    "row_label": "Row 1",
                    "column": name,
                    "column_id": str(extra.id),
                    "path": name,
                    "message": "Additional properties are not allowed "
                    f"('{name}' was unexpected)",
                }
            ],
        },
    }
    assert not Cell.objects.filter(row=row, column=extra).exists()
    assert Cell.objects.get(row=row, column=column).value == "Before"
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2


def test_schema_validation_ignores_untouched_invalid_column(
    auth_client,
    saved_row,
):
    dataset, column, _, row, old = saved_row
    payload = Column.objects.create(
        dataset=dataset,
        name="Payload",
        data_type="json",
        source="OTHERS",
    )
    Cell.objects.create(dataset=dataset, row=row, column=payload, value="{}")
    dataset.dataset_config = {
        "schema": {
            "enforce": "reject",
            "declared": {
                "type": "object",
                "properties": {
                    "Payload": {
                        "type": "object",
                        "properties": {"answer": {"type": "string"}},
                        "required": ["answer"],
                    }
                },
            },
        }
    }
    dataset.save(update_fields=["dataset_config"])
    result = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(column.id),
                "value": "After",
            }
        ],
    )
    assert result["version"]["row_count"] == 1
    assert Cell.objects.get(row=row, column=column).value == "After"
    assert Cell.objects.get(row=row, column=payload).value == "{}"


def test_nested_required_fields_are_not_duplicated(auth_client, saved_row):
    dataset, _, _, row, old = saved_row
    payload = Column.objects.create(
        dataset=dataset,
        name="Payload",
        data_type="json",
        source="OTHERS",
    )
    dataset.dataset_config = {
        "schema": {
            "enforce": "reject",
            "declared": {
                "type": "object",
                "properties": {
                    "Payload": {
                        "type": "object",
                        "properties": {"answer": {}, "reason": {}},
                        "required": ["answer", "reason"],
                    }
                },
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
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(payload.id),
                    "value": {},
                }
            ],
        },
        format="json",
    )
    assert response.status_code == 422
    assert response.json() == {
        "status": False,
        "result": {
            "code": "schema_violation",
            "message": "2 changes don't match the schema",
            "violations": [
                {
                    "row_id": str(row.id),
                    "row_label": "Row 1",
                    "column": "Payload",
                    "column_id": str(payload.id),
                    "path": "Payload." + name,
                    "message": "Required field is missing",
                }
                for name in ("answer", "reason")
            ],
        },
    }
    assert not Cell.objects.filter(row=row, column=payload).exists()
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2


@pytest.mark.parametrize(
    "presence,value",
    [
        ("omitted", None),
        ("present", None),
        ("present", "Historical"),
    ],
)
def test_full_restore_preserves_historical_cell_presence(
    auth_client,
    saved_row,
    presence,
    value,
):
    dataset, column, _, _, old = saved_row
    optional = Column.objects.create(
        dataset=dataset,
        name="Optional",
        data_type="text",
        source="OTHERS",
    )
    values = {str(column.id): "Sparse"}
    if presence == "present":
        values[str(optional.id)] = value
    snapshot = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "add_row",
                "temp_id": "sparse",
                "cells": values,
            }
        ],
    )
    row_id = snapshot["row_id_map"]["sparse"]
    later = Column.objects.create(
        dataset=dataset,
        name="Later",
        data_type="text",
        source="OTHERS",
    )
    changed = _save(
        auth_client,
        dataset,
        snapshot["version"]["id"],
        operations=[
            {
                "op": "update_cell",
                "row_id": row_id,
                "column_id": str(optional.id),
                "value": "Filled later",
            },
            {
                "op": "update_cell",
                "row_id": row_id,
                "column_id": str(later.id),
                "value": "Keep later column",
            },
        ],
    )
    restored = _save(
        auth_client,
        dataset,
        changed["version"]["id"],
        restore_from=snapshot["version"]["id"],
    )
    cells = Cell.objects.filter(row_id=row_id, column=optional)
    assert list(cells.values_list("value", flat=True)) == (
        [value] if presence == "present" else []
    )
    assert Cell.objects.get(row_id=row_id, column=later).value == "Keep later column"
    read = auth_client.get(_url(dataset, restored["version"]["id"]))
    assert read.status_code == 200
    item = next(
        i for i in read.json()["result"]["items"] if i["metadata"]["row_id"] == row_id
    )
    assert item["input"] == {"values": {**values, str(later.id): "Keep later column"}}
    historical = DatasetVersion.objects.get(pk=snapshot["version"]["id"])
    assert historical.items.get(legacy_row_id=row_id).input == {"values": values}


def test_new_rows_with_splits_count_after_initial_version_only(
    auth_client,
    version_api_dataset,
    monkeypatch,
):
    from model_hub.views import develop_dataset as views

    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", None)
    dataset = version_api_dataset
    column = Column.objects.create(
        dataset=dataset,
        name="Question",
        data_type="text",
        source="OTHERS",
    )
    split = DatasetSplit.objects.create(dataset=dataset, name="Train")
    first = _save(
        auth_client,
        dataset,
        None,
        operations=[
            {
                "op": "add_row",
                "cells": {str(column.id): "First"},
                "split_ids": [str(split.id)],
            }
        ],
    )["version"]
    second = _save(
        auth_client,
        dataset,
        first["id"],
        operations=[
            {
                "op": "add_row",
                "cells": {str(column.id): "With split"},
                "split_ids": [str(split.id)],
            },
            {"op": "add_row", "cells": {str(column.id): "Without split"}},
        ],
    )["version"]
    for version, expected in (
        (first, {"added": 1, "modified": 0, "deleted": 0, "split_changes": 0}),
        (second, {"added": 2, "modified": 0, "deleted": 0, "split_changes": 1}),
    ):
        assert version["counts"] == expected
        assert _history_version(auth_client, dataset, version)["counts"] == expected
        detail = auth_client.get(_url(dataset, version["id"]))
        assert detail.status_code == 200
        assert detail.json()["result"]["version"]["counts"] == expected


def test_selected_restore_counts_are_persisted_without_item_hydration(
    auth_client,
    saved_row,
    monkeypatch,
):
    from model_hub.models.dataset_versions import DatasetVersionItem

    dataset, column, split, row, old = saved_row
    deleted = _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {
                "op": "delete_rows",
                "row_ids": [str(row.id)],
            }
        ],
    )["version"]
    result = _save(
        auth_client,
        dataset,
        deleted["id"],
        operations=[
            {
                "op": "restore_rows",
                "from_version": old["number"],
                "row_ids": [str(row.id)],
            },
            {
                "op": "add_row",
                "cells": {str(column.id): "Actually new"},
                "split_ids": [str(split.id)],
            },
        ],
    )["version"]
    expected = {
        "added": 2,
        "modified": 0,
        "deleted": 0,
        "split_changes": 1,
        "restored": 1,
        "restored_from": old["number"],
    }
    assert result["counts"] == expected
    detail = auth_client.get(_url(dataset, result["id"]))
    assert detail.status_code == 200
    assert detail.json()["result"]["version"]["counts"] == expected

    def refuse_hydration(*args):
        raise AssertionError("History must not hydrate snapshot items")

    monkeypatch.setattr(DatasetVersionItem, "from_db", classmethod(refuse_hydration))
    assert _history_version(auth_client, dataset, result)["counts"] == expected
    assert _history_version(auth_client, dataset, deleted)["counts"] == {
        "added": 0,
        "modified": 0,
        "deleted": 1,
        "split_changes": 0,
    }


def test_legacy_creation_and_row_save_keep_distinct_actor_contracts(
    auth_client,
    saved_row,
):
    dataset, _, _, _, version = saved_row
    actor = {"id": str(dataset.user_id), "name": dataset.user.name or "Member"}
    assert version["created_by"] == actor
    response = auth_client.post(_url(dataset), {"items": []}, format="json")
    assert response.status_code == 201
    legacy = response.json()["result"]
    assert "version" not in legacy
    assert legacy["created_by"] == str(dataset.user_id)
    assert _history_version(auth_client, dataset, legacy)["created_by"] == actor
    detail = auth_client.get(_url(dataset, version["id"]))
    assert detail.status_code == 200
    assert detail.json()["result"]["version"]["created_by"] == actor
