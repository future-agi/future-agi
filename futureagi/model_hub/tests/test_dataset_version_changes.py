# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

from uuid import UUID

import pytest
from django.urls import reverse

from accounts.models.organization import Organization
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.experiments import ExperimentsTable
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)
from model_hub.tests.test_dataset_version_api import version_api_dataset  # noqa: F401

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def snapshot(dataset, rows, parent=None):
    return create_dataset_version(
        dataset=dataset,
        created_by=dataset.user,
        parent_version=parent,
        metadata={"snapshot_format": "dataset-rows-v1", "columns": [], "splits": []},
        items=[
            DatasetVersionItemInput(
                example_id=UUID(int=n),
                input={"values": {"text": text}},
                metadata={
                    "order": n - 1,
                    "split_ids": splits,
                    "metadata": {"status": status},
                },
            )
            for n, text, splits, status in rows
        ],
    )


def url(version):
    kwargs = {"dataset_id": version.dataset_id, "version_id": version.id}
    return reverse("dataset-version-changes", kwargs=kwargs)


@pytest.mark.parametrize("against", ["parent", "latest", "explicit", "reverse"])
def test_snapshot_changes_contract(auth_client, version_api_dataset, against):
    before = snapshot(
        version_api_dataset,
        [
            (1, "old", [], "approved"),
            (2, "gone", [], "approved"),
            (4, "same", [], "approved"),
        ],
    )
    after = snapshot(
        version_api_dataset,
        [
            (1, "new", [], "archived"),
            (3, "added", [], "approved"),
            (4, "same", ["train"], "approved"),
        ],
        before,
    )
    target = before if against in {"latest", "reverse"} else after
    other = str(after.id if against == "reverse" else before.id)
    query = {"against": other if against in {"explicit", "reverse"} else against}
    response = auth_client.get(url(target), query)
    assert response.status_code == 200
    result = response.json()["result"]
    assert (result["from"], result["to"], result["has_more"]) == (1, 2, False)
    assert result["counts"] == {
        "added": 1,
        "modified": 1,
        "deleted": 1,
        "split_changes": 1,
        "status_changes": 1,
    }
    assert [r["kind"] for r in result["rows"]] == [
        "modified",
        "deleted",
        "added",
        "splits",
    ]
    assert result["rows"][0] == {
        "row_id": str(UUID(int=1)),
        "row_label": "Row 1",
        "order": 0,
        "kind": "modified",
        "version": 2,
        "preview": None,
        "cells": {"text": {"column_name": "text", "before": "old", "after": "new"}},
        "splits": {"before": [], "after": []},
    }
    assert result["rows"][2]["preview"] == {
        "column_id": "text",
        "column_name": "text",
        "value": "added",
    }
    assert result["rows"][3]["splits"] == {"before": [], "after": ["train"]}
    assert result["status_rows"] == [
        {
            "row_id": str(UUID(int=1)),
            "row_label": "Row 1",
            "order": 0,
            "before": "approved",
            "after": "archived",
        }
    ]
    assert result["split_defs"] == result["emptied_by_type_change"] == []
    query["row_id"] = str(UUID(int=1))
    assert auth_client.get(url(target), query).json()["result"]["rows"] == [
        result["rows"][0]
    ]


@pytest.mark.parametrize(
    "query,status",
    [({"page": -1}, 400), ({"against": "not-a-version"}, 404), ({"page": 0}, 200)],
)
def test_changes_query_and_scope(auth_client, version_api_dataset, query, status):
    version = snapshot(version_api_dataset, [])
    assert auth_client.get(url(version), query).status_code == status
    version.dataset.organization = Organization.objects.create(name="Other scope")
    version.dataset.save(update_fields=["organization"])
    assert auth_client.get(url(version)).status_code == 404


def item_version(dataset, value, expected=None, parent=None, canonical=False):
    return create_dataset_version(
        dataset=dataset,
        created_by=dataset.user,
        parent_version=parent,
        metadata={"snapshot_format": "dataset-rows-v1", "columns": [], "splits": []}
        if canonical
        else {},
        items=[
            DatasetVersionItemInput(
                example_id=UUID(int=1),
                input=value,
                expected=expected,
                metadata={"order": 6},
            )
        ],
    )


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("edit", ["input", "expected", "both"])
def test_expected_and_input_namespaces_never_overwrite(
    auth_client,
    version_api_dataset,
    wrapped,
    edit,
):
    before_values = {"expected": "input before", "expected:expected": "kept"}
    after_values = {**before_values}
    if edit != "expected":
        after_values["expected"] = "input after"
    before = item_version(
        version_api_dataset,
        {"values": before_values} if wrapped else before_values,
        {"answer": "before"},
        canonical=wrapped,
    )
    after = item_version(
        version_api_dataset,
        {"values": after_values} if wrapped else after_values,
        {"answer": "before" if edit == "input" else "after"},
        before,
        canonical=wrapped,
    )
    response = auth_client.get(url(after))
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["counts"]["modified"] == 1
    cells = {}
    if edit != "expected":
        cells["expected"] = {
            "column_name": "expected",
            "before": "input before",
            "after": "input after",
        }
    if edit != "input":
        cells["expected:expected:expected"] = {
            "column_name": "Expected",
            "before": {"answer": "before"},
            "after": {"answer": "after"},
        }
    assert result["rows"][0]["cells"] == cells
    assert result["rows"][0]["row_label"] == "Row 7"


def test_singleton_raw_values_key_remains_part_of_the_payload(
    auth_client,
    version_api_dataset,
):
    before = item_version(version_api_dataset, {"text": "same"})
    after = item_version(
        version_api_dataset,
        {"values": {"text": "same"}},
        parent=before,
    )
    result = auth_client.get(url(after)).json()["result"]
    assert result["counts"] == {
        "added": 0,
        "modified": 1,
        "deleted": 0,
        "split_changes": 0,
        "status_changes": 0,
    }
    assert result["rows"][0]["cells"] == {
        "text": {"column_name": "text", "before": "same", "after": None},
        "values": {"column_name": "values", "before": None, "after": {"text": "same"}},
    }


@pytest.mark.parametrize("branched", [False, True])
def test_parent_is_previous_number_even_without_lineage(
    auth_client,
    version_api_dataset,
    branched,
):
    first = snapshot(version_api_dataset, [(1, "first", [], "approved")])
    second = snapshot(version_api_dataset, [(1, "second", [], "approved")])
    third = snapshot(
        version_api_dataset,
        [(1, "third", [], "approved")],
        first if branched else None,
    )
    for version, start, before in [(second, 1, "first"), (third, 2, "second")]:
        result = auth_client.get(url(version)).json()["result"]
        assert (result["from"], result["to"]) == (start, start + 1)
        assert result["rows"][0]["cells"]["text"]["before"] == before
    initial = auth_client.get(url(first)).json()["result"]
    assert (initial["from"], initial["to"]) == (0, 1)
    assert initial["counts"]["added"] == 1


@pytest.mark.parametrize("later", ["split", "status"])
def test_modified_attribution_includes_later_row_state_edits(
    auth_client,
    version_api_dataset,
    later,
):
    first = snapshot(version_api_dataset, [(1, "old", [], "approved")])
    second = snapshot(version_api_dataset, [(1, "new", [], "approved")], first)
    third = snapshot(
        version_api_dataset,
        [
            (
                1,
                "new",
                ["train"] if later == "split" else [],
                "archived" if later == "status" else "approved",
            )
        ],
        second,
    )
    result = auth_client.get(url(third), {"against": str(first.id)}).json()["result"]
    assert result["rows"][0]["kind"] == "modified"
    assert result["rows"][0]["version"] == 3
    assert result["rows"][0]["cells"] == {
        "text": {"column_name": "text", "before": "old", "after": "new"},
    }


def test_addition_and_deletion_keep_boundary_attribution(
    auth_client,
    version_api_dataset,
):
    first = snapshot(version_api_dataset, [(1, "gone", [], "approved")])
    second = snapshot(version_api_dataset, [(2, "added", [], "approved")], first)
    third = snapshot(version_api_dataset, [(2, "edited", [], "archived")], second)
    result = auth_client.get(url(third), {"against": str(first.id)}).json()["result"]
    assert [(row["kind"], row["version"]) for row in result["rows"]] == [
        ("deleted", 2),
        ("added", 2),
    ]


def test_native_snapshot_labels_keep_non_contiguous_row_orders(
    auth_client,
    version_api_dataset,
):
    dataset = version_api_dataset
    column = Column.objects.create(
        dataset=dataset,
        name="Question",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    rows = [
        Row.objects.create(
            dataset=dataset,
            order=n,
            metadata={"order": 999},
        )
        for n in (2, 7, 15)
    ]
    for row in rows:
        Cell.objects.create(dataset=dataset, row=row, column=column, value="old")

    def capture(name):
        experiment = ExperimentsTable.objects.create(
            dataset=dataset,
            user=dataset.user,
            name=name,
        )
        create_dataset_snapshot(dataset, experiment)
        return dataset.dataset_versions.order_by("-created_at", "-id").first()

    first = capture("before")
    Row.no_workspace_objects.filter(pk=rows[0].pk).update(deleted=True)
    Cell.no_workspace_objects.filter(row=rows[1]).update(value="new")
    second = capture("after")
    Column.no_workspace_objects.filter(pk=column.pk).update(
        name="Live rename",
        data_type=DataTypeChoices.INTEGER.value,
    )
    # Even later live renumbering cannot change a captured label.
    Row.no_workspace_objects.filter(pk=rows[1].pk).update(order=100)
    result = auth_client.get(url(second), {"against": str(first.id)}).json()["result"]
    assert [(r["row_id"], r["order"], r["row_label"]) for r in result["rows"]] == [
        (str(rows[0].id), 2, "Row 3"),
        (str(rows[1].id), 7, "Row 8"),
    ]
    assert result["rows"][1]["cells"] == {
        str(column.id): {"column_name": "Question", "before": "old", "after": "new"},
    }


def test_hidden_versions_do_not_renumber_changes(auth_client, version_api_dataset):
    first = snapshot(version_api_dataset, [(1, "one", [], "approved")])
    hidden = snapshot(version_api_dataset, [(1, "two", [], "approved")])
    third = snapshot(version_api_dataset, [(1, "three", [], "approved")])
    DatasetVersion.no_workspace_objects.filter(pk=hidden.id).update(deleted=True)
    result = auth_client.get(url(third)).json()["result"]
    assert (result["from"], result["to"]) == (2, 3)
    assert result["rows"][0]["cells"]["text"]["before"] == "two"
    result = auth_client.get(url(first), {"against": "latest"}).json()["result"]
    assert (result["from"], result["to"]) == (1, 3)
    assert auth_client.get(url(hidden)).status_code == 404


def test_raw_input_values_key_is_not_dropped(auth_client, version_api_dataset):
    before = item_version(
        version_api_dataset,
        {"values": {"nested": "before"}, "other": 1},
    )
    after = item_version(
        version_api_dataset,
        {"values": {"nested": "after"}, "other": 2},
        parent=before,
    )
    result = auth_client.get(url(after)).json()["result"]
    assert result["rows"][0]["cells"] == {
        "values": {
            "column_name": "values",
            "before": {"nested": "before"},
            "after": {"nested": "after"},
        },
        "other": {"column_name": "other", "before": 1, "after": 2},
    }


def test_row_snapshot_descriptor_and_definitions_stay_frozen(
    auth_client,
    version_api_dataset,
):
    dataset = version_api_dataset
    row = Row.objects.create(dataset=dataset, order=11)
    column = Column.objects.create(
        dataset=dataset,
        name="Frozen name",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    versions = []
    for value, state in [("before", "approved"), ("after", "archived")]:
        versions.append(
            create_dataset_version(
                dataset=dataset,
                created_by=dataset.user,
                metadata={
                    "snapshot_format": "dataset-rows-v1",
                    "splits": [],
                    "columns": [{"id": str(column.id), "name": column.name}],
                },
                items=[
                    DatasetVersionItemInput(
                        legacy_row_id=row.id,
                        input={"values": {str(column.id): value}},
                        metadata={
                            "row_id": str(row.id),
                            "order": 11,
                            "split_ids": [],
                            "metadata": {"status": state},
                        },
                    )
                ],
            )
        )
    Column.no_workspace_objects.filter(pk=column.pk).update(name="Live rename")
    Row.no_workspace_objects.filter(pk=row.pk).update(order=999, deleted=True)
    result = auth_client.get(url(versions[-1])).json()["result"]
    assert result["rows"][0]["row_label"] == "Row 12"
    assert result["rows"][0]["row_id"] == str(row.id)
    assert result["rows"][0]["cells"] == {
        str(column.id): {
            "column_name": "Frozen name",
            "before": "before",
            "after": "after",
        },
    }
    assert result["status_rows"] == [
        {
            "row_id": str(row.id),
            "order": 11,
            "row_label": "Row 12",
            "before": "approved",
            "after": "archived",
        }
    ]


def test_native_and_canonical_captures_compare_the_same_saved_values(
    auth_client,
    version_api_dataset,
):
    dataset = version_api_dataset
    column = Column.objects.create(
        dataset=dataset,
        name="Question",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=9, metadata={"status": "approved"})
    Cell.objects.create(dataset=dataset, column=column, row=row, value="same")
    experiment = ExperimentsTable.objects.create(
        dataset=dataset,
        user=dataset.user,
        name="Native capture",
    )
    create_dataset_snapshot(dataset, experiment)
    native = dataset.dataset_versions.order_by("-created_at", "-id").first()
    canonical = create_dataset_version(
        dataset=dataset,
        created_by=dataset.user,
        metadata={
            "snapshot_format": "dataset-rows-v1",
            "splits": [],
            "columns": [
                {
                    "id": str(column.id),
                    "name": column.name,
                    "data_type": column.data_type,
                }
            ],
        },
        items=[
            DatasetVersionItemInput(
                legacy_row_id=row.id,
                input={"values": {str(column.id): "same"}},
                metadata={
                    "row_id": str(row.id),
                    "order": 9,
                    "split_ids": [],
                    "metadata": {"status": "approved"},
                },
            )
        ],
    )
    result = auth_client.get(url(canonical), {"against": str(native.id)})
    assert result.status_code == 200
    assert result.json()["result"]["counts"] == {
        "added": 0,
        "modified": 0,
        "deleted": 0,
        "split_changes": 0,
        "status_changes": 0,
    }
    assert result.json()["result"]["rows"] == []


def test_comparison_version_must_belong_to_the_authorized_dataset(
    auth_client,
    version_api_dataset,
):
    from model_hub.models.develop_dataset import Dataset

    own = snapshot(version_api_dataset, [(1, "own", [], "approved")])
    other = Dataset.objects.create(
        name="Other comparison dataset",
        organization=version_api_dataset.organization,
        workspace=version_api_dataset.workspace,
        user=version_api_dataset.user,
    )
    foreign = snapshot(other, [(1, "not visible here", [], "approved")])
    response = auth_client.get(url(own), {"against": str(foreign.id)})
    assert response.status_code == 404
    assert response.json()["result"] == "Version to compare against not found"
