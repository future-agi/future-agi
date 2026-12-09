"""Results expose example metadata for "Group by" and metadata filters.

The Matrix and grid reads give each row ``group_values`` (the example's public
scalar metadata) and the summary gives ``metadata_keys`` / ``metadata_values``
(the keys worth grouping by and their distinct values). Internal keys, keys
with too many distinct values and non-scalar values are never offered.
"""

import pytest

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.tests.test_results_launch_reads import read, record, result, run_for

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

INTERNAL = {
    "split_names": ["test"],
    "split_name": "x",
    "row_id": "r-1",
    "order": 3,
    "tags": ["a"],
    "traces": ["t"],
}


def seed(organization, workspace, user, metadata):
    dataset = Dataset.no_workspace_objects.create(
        name="Group keys",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    examples = [
        DatasetVersionItem(
            dataset_version=version,
            input={"question": f"q{i}"},
            expected={"answer": i},
            metadata=meta,
        )
        for i, meta in enumerate(metadata)
    ]
    DatasetVersionItem.no_workspace_objects.bulk_create(examples)
    run = run_for(version, examples)
    for example in examples:
        record(run, example)
    return dataset, run, examples


def groups_by_example(rows, examples, metadata):
    position = {str(e.example_id): i for i, e in enumerate(examples)}
    return {
        metadata[position[r["row_id"] if "row_id" in r else r["example_id"]]].get(
            "tier"
        ): r["group_values"]
        for r in rows
    }


@pytest.fixture
def two_examples(auth_client, organization, workspace, user):
    metadata = [
        {
            "tier": "gold",
            "split_name": "x",
            **{k: v for k, v in INTERNAL.items() if k != "split_name"},
        },
        {"tier": "free"},
    ]
    dataset, run, examples = seed(organization, workspace, user, metadata)
    return auth_client, dataset, run, examples, metadata


def test_matrix_rows_carry_group_values(two_examples):
    client, dataset, run, examples, metadata = two_examples
    data = result(
        read(client, dataset, runs=str(run.id), baseline="none", shape="matrix")
    )
    assert groups_by_example(data["rows"], examples, metadata) == {
        "gold": {"tier": "gold"},
        "free": {"tier": "free"},
    }
    assert data["summary"]["metadata_keys"] == ["tier"]
    assert data["summary"]["metadata_values"] == {"tier": ["free", "gold"]}


def test_grid_rows_and_summary_carry_group_keys(two_examples):
    client, dataset, run, examples, metadata = two_examples
    data = result(read(client, dataset, runs=str(run.id), baseline="none"))
    assert groups_by_example(data["rows"], examples, metadata) == {
        "gold": {"tier": "gold"},
        "free": {"tier": "free"},
    }
    assert data["summary"]["metadata_keys"] == ["tier"]
    assert data["summary"]["metadata_values"] == {"tier": ["free", "gold"]}
    for key in INTERNAL:
        assert key not in data["summary"]["metadata_keys"]
        assert key not in data["summary"]["metadata_values"]
        assert all(key not in r["group_values"] for r in data["rows"])


def test_key_with_more_than_50_values_and_non_scalars_are_left_out(
    auth_client, organization, workspace, user
):
    metadata = [
        {
            "tier": "gold" if i % 2 else "free",
            "uid": f"u{i}",
            "nested": {"a": i},
            "items": [i],
            "flag": bool(i % 2),
            "score": i % 3 + 0.5,
        }
        for i in range(51)
    ]
    dataset, run, _ = seed(organization, workspace, user, metadata)
    data = result(
        read(auth_client, dataset, runs=str(run.id), baseline="none", shape="matrix")
    )
    summary = data["summary"]
    assert summary["metadata_keys"] == ["flag", "score", "tier"]
    assert summary["metadata_values"]["tier"] == ["free", "gold"]
    assert "uid" not in summary["metadata_values"]
    assert "nested" not in summary["metadata_keys"]
    assert "items" not in summary["metadata_keys"]
    for row in data["rows"]:
        assert set(row["group_values"]) == {"tier", "uid", "flag", "score"}
        assert "nested" not in row["group_values"]
        assert "items" not in row["group_values"]
