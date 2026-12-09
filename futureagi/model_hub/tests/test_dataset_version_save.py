"""Real API contracts for numbered history and pending-change save/restore."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import pytest
from django.urls import reverse

from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.tests.test_dataset_version_api import version_api_dataset  # noqa: F401

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def _url(dataset, version_id=None):
    kwargs = {"dataset_id": dataset.id}
    if version_id is not None:
        kwargs["version_id"] = version_id
    return reverse(
        "dataset-version-detail" if version_id else "dataset-version-list",
        kwargs=kwargs,
    )


def _save(client, dataset, base, **body):
    response = client.post(
        _url(dataset), {"base_version_id": base, **body}, format="json"
    )
    assert response.status_code == 201, response.data
    result = response.json()["result"]
    assert set(result) == {"version", "row_id_map"}
    return result


@pytest.fixture
def saved_row(auth_client, version_api_dataset, monkeypatch):
    from model_hub.views import develop_dataset as views

    monkeypatch.setattr(views, "log_and_deduct_cost_for_resource_request", None)
    dataset = version_api_dataset
    column = Column.objects.create(
        dataset=dataset, name="Question", data_type="text", source="OTHERS"
    )
    split = DatasetSplit.objects.create(dataset=dataset, name="Train")
    # Existing explicit-items callers retain their original response envelope.
    response = auth_client.post(_url(dataset), {"items": []}, format="json")
    assert response.status_code == 201
    baseline = response.json()["result"]
    assert baseline["created_by"] == str(dataset.user_id)
    added = _save(
        auth_client,
        dataset,
        baseline["id"],
        description="First row",
        tag="golden",
        operations=[
            {
                "op": "add_row",
                "temp_id": "pending-row",
                "cells_by_column_id": {str(column.id): "Before"},
                "split_ids": [str(split.id)],
            }
        ],
    )
    row_id = added["row_id_map"]["pending-row"]
    row = Row.objects.get(dataset=dataset, id=row_id)
    assert added["version"]["number"] == 2
    assert added["version"]["row_count"] == 1
    assert added["version"]["is_latest"] is True
    assert added["version"]["tags"] == ["golden"]
    assert added["version"]["created_by"] == {
        "id": str(dataset.user_id),
        "name": dataset.user.name or "Member",
    }
    # This is v2: assigning splits to a newly added row is a history change.
    assert added["version"]["counts"] == {
        "added": 1,
        "modified": 0,
        "deleted": 0,
        "split_changes": 1,
    }
    item = DatasetVersion.objects.get(pk=added["version"]["id"]).items.get()
    assert item.input == {"values": {str(column.id): "Before"}}
    assert item.metadata["row_id"] == row_id
    assert item.metadata["split_ids"] == [str(split.id)]
    assert Cell.objects.get(row=row, column=column).value == "Before"
    assert list(row.split_memberships.values_list("split_id", flat=True)) == [split.id]
    return dataset, column, split, row, added["version"]


def test_history_numbering_is_stable_across_pages_and_soft_deletion(
    auth_client,
    version_api_dataset,
):
    dataset = version_api_dataset
    versions = [DatasetVersion.objects.create(dataset=dataset) for _ in range(3)]
    DatasetVersion.objects.filter(pk=versions[1].pk).update(deleted=True)
    DatasetVersion.objects.create(dataset=dataset, deleted=True)
    DatasetVersionItem.objects.create(dataset_version=versions[0], input={"a": 1})
    DatasetVersionItem.objects.create(
        dataset_version=versions[0], input={"a": 2}, deleted=True
    )
    for offset, expected, number in [(0, versions[2], 3), (1, versions[0], 1)]:
        response = auth_client.get(_url(dataset), {"limit": 1, "offset": offset})
        assert response.status_code == 200
        version = response.json()["result"]["versions"][0]
        assert version["id"] == str(expected.id)
        assert version["number"] == number
        assert version["is_latest"] is (number == 3)
        expected_count = 1 if number == 1 else 0
        assert version["row_count"] == version["item_count"] == expected_count
        detail = auth_client.get(_url(dataset, expected.id)).json()["result"]
        assert detail["version"] == version


def test_save_edits_live_values_and_splits_without_mutating_old_items(
    auth_client,
    saved_row,
):
    dataset, column, split, row, old = saved_row
    old_item = DatasetVersion.objects.get(pk=old["id"]).items.get()
    previous = (old_item.input, old_item.metadata, old_item.content_hash)
    changed = _save(
        auth_client,
        dataset,
        old["id"],
        description="Edit and remove split",
        operations=[
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(column.id),
                "value": "After",
            },
            {
                "op": "set_splits",
                "row_ids": [str(row.id)],
                "add": [],
                "remove": [str(split.id)],
            },
        ],
    )
    assert changed["row_id_map"] == {}
    assert changed["version"]["number"] == 3
    assert changed["version"]["row_count"] == 1
    assert changed["version"]["counts"] == {
        "added": 0,
        "modified": 1,
        "deleted": 0,
        "split_changes": 1,
    }
    assert Cell.objects.get(row=row, column=column).value == "After"
    assert DatasetSplitMembership.objects.filter(row=row).count() == 0
    old_item.refresh_from_db()
    assert (old_item.input, old_item.metadata, old_item.content_hash) == previous


@pytest.mark.parametrize("selected", [True, False])
def test_restore_reinstates_saved_values_and_splits(auth_client, saved_row, selected):
    dataset, column, split, row, old = saved_row
    deleted = _save(
        auth_client,
        dataset,
        old["id"],
        description="Delete row",
        operations=[{"op": "delete_rows", "row_ids": [str(row.id)]}],
    )
    assert deleted["version"]["row_count"] == 0
    assert Row.objects.filter(pk=row.id).exists() is False
    body = (
        {
            "operations": [
                {
                    "op": "restore_rows",
                    "row_ids": [str(row.id)],
                    "from_version": old["number"],
                }
            ]
        }
        if selected
        else {"restore_from": old["id"]}
    )
    restored = _save(
        auth_client,
        dataset,
        deleted["version"]["id"],
        description="Restore saved row",
        **body,
    )
    assert restored["version"]["number"] == 4
    assert restored["version"]["row_count"] == 1
    counts = {
        "added": 1,
        "modified": 0,
        "deleted": 0,
        "split_changes": 0 if selected else 1,
    }
    if selected:
        counts.update(restored=1, restored_from=old["number"])
    assert restored["version"]["counts"] == counts
    history = auth_client.get(_url(dataset)).json()["result"]["versions"][0]
    assert history["counts"] == counts
    live = Row.objects.get(dataset=dataset)
    assert (live.id == row.id) is selected
    assert Cell.objects.get(row=live, column=column).value == "Before"
    assert list(live.split_memberships.values_list("split_id", flat=True)) == [split.id]
    assert DatasetVersion.objects.get(pk=old["id"]).items.count() == 1


def test_stale_base_conflict_keeps_rows_and_versions_unchanged(auth_client, saved_row):
    dataset, column, _, row, old = saved_row
    latest = _save(
        auth_client,
        dataset,
        old["id"],
        description="Latest edit",
        operations=[
            {
                "op": "update_cell",
                "row_id": str(row.id),
                "column_id": str(column.id),
                "value": "Latest",
            }
        ],
    )
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "description": "Stale",
            "operations": [{"op": "delete_rows", "row_ids": [str(row.id)]}],
        },
        format="json",
    )
    assert response.status_code == 409
    assert response.json()["status"] is False
    assert response.json()["result"] == "dataset_version_conflict"
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 3
    assert Row.objects.filter(pk=row.id).exists() is True
    assert Cell.objects.get(row=row, column=column).value == "Latest"
    assert (
        auth_client.get(_url(dataset)).json()["result"]["versions"][0]["id"]
        == (latest["version"]["id"])
    )


@pytest.mark.parametrize(
    "body",
    [
        {"items": [], "operations": []},
        {"operations": [], "restore_from": "1"},
        {"operations": [{"op": "unknown"}]},
        {"operations": [{"op": "delete_rows", "row_ids": "not-a-list"}]},
    ],
)
def test_invalid_save_shapes_do_not_create_versions(
    auth_client,
    version_api_dataset,
    body,
):
    response = auth_client.post(
        _url(version_api_dataset), {"base_version_id": None, **body}, format="json"
    )
    assert response.status_code == 400
    assert DatasetVersion.objects.filter(dataset=version_api_dataset).count() == 0


@pytest.mark.parametrize("target", ["row", "column", "split", "version"])
def test_save_rejects_cross_dataset_references_atomically(
    auth_client,
    saved_row,
    target,
):
    from model_hub.models.develop_dataset import Dataset

    dataset, column, _, row, old = saved_row
    other = Dataset.objects.create(
        name="Another dataset",
        organization=dataset.organization,
        workspace=dataset.workspace,
        user=dataset.user,
    )
    other_row = Row.objects.create(dataset=other, order=0)
    other_column = Column.objects.create(
        dataset=other, name="Other", data_type="text", source="OTHERS"
    )
    other_split = DatasetSplit.objects.create(dataset=other, name="Other")
    other_version = DatasetVersion.objects.create(dataset=other)
    invalid = {
        "row": {"op": "delete_rows", "row_ids": [str(other_row.id)]},
        "column": {
            "op": "update_cell",
            "row_id": str(row.id),
            "column_id": str(other_column.id),
            "value": "No",
        },
        "split": {
            "op": "set_splits",
            "row_ids": [str(row.id)],
            "add": [str(other_split.id)],
        },
        "version": {
            "op": "restore_rows",
            "from_version": str(other_version.id),
            "row_ids": [str(row.id)],
        },
    }[target]
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": str(column.id),
                    "value": "Must roll back",
                },
                invalid,
            ],
        },
        format="json",
    )
    assert response.status_code == (404 if target == "version" else 400)
    assert Cell.objects.get(row=row, column=column).value == "Before"
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    assert Row.objects.filter(pk=other_row.id).exists() is True


def test_save_requires_workspace_write_access(auth_client, saved_row, monkeypatch):
    from accounts.models.user import User

    dataset, column, _, row, old = saved_row
    monkeypatch.setattr(User, "can_write_to_workspace", lambda *args: False)
    response = auth_client.post(
        _url(dataset),
        {
            "base_version_id": old["id"],
            "operations": [
                {"op": "delete_rows", "row_ids": [str(row.id)]},
            ],
        },
        format="json",
    )
    assert response.status_code == 403
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    assert Cell.objects.get(row=row, column=column).value == "Before"


def test_full_restore_of_identical_snapshot_is_a_noop(auth_client, saved_row):
    dataset, _, _, _, old = saved_row
    response = auth_client.post(
        _url(dataset),
        {"base_version_id": old["id"], "restore_from": old["id"]},
        format="json",
    )
    assert response.status_code == 400
    assert response.json()["result"] == (
        "v2 already matches the latest version. Nothing to restore."
    )
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2


def test_history_first_version_counts_items_and_exposes_actor(
    auth_client,
    version_api_dataset,
):
    dataset = version_api_dataset
    response = auth_client.post(
        _url(dataset), {"items": [{"input": {"question": "First"}}]}, format="json"
    )
    assert response.status_code == 201
    assert response.json()["result"]["created_by"] == str(dataset.user_id)
    history = auth_client.get(_url(dataset)).json()["result"]["versions"][0]
    assert history["created_by"] == {
        "id": str(dataset.user_id),
        "name": dataset.user.name or "Member",
    }
    assert history["counts"] == {
        "added": 1,
        "modified": 0,
        "deleted": 0,
        "split_changes": 0,
    }


def test_restore_rejects_malformed_snapshot_without_writes(auth_client, saved_row):
    dataset, column, _, row, _ = saved_row
    malformed = DatasetVersion.objects.create(
        dataset=dataset,
        metadata={"snapshot_format": "dataset-rows-v1"},
    )
    DatasetVersionItem.objects.create(dataset_version=malformed, input={"other": 1})
    response = auth_client.post(
        _url(dataset),
        {"base_version_id": str(malformed.id), "restore_from": str(malformed.id)},
        format="json",
    )
    assert response.status_code == 400
    assert response.json()["result"] == "Invalid row snapshot."
    assert Cell.objects.get(row=row, column=column).value == "Before"
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 3
