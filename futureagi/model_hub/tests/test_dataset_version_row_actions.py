"""Selection-bar row actions saved through the version save: status and tags."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import pytest

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset, Row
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


def _post(client, dataset, base, operations):
    return client.post(
        _url(dataset),
        {"base_version_id": base, "operations": operations},
        format="json",
    )


def test_tag_and_status_changes_are_saved_for_selected_rows(auth_client, saved_row):
    dataset, _, _, row, old = saved_row
    _save(
        auth_client,
        dataset,
        old["id"],
        operations=[
            {"op": "set_tags", "row_ids": [str(row.id)], "add": ["a", "b"]},
            {"op": "set_status", "row_ids": [str(row.id)], "status": "approved"},
        ],
    )
    row.refresh_from_db()
    assert row.metadata["metadata"]["tags"] == ["a", "b"]
    assert row.metadata["status"] == "approved"


@pytest.mark.parametrize("tag", ["x" * 65, "y" * 200])
def test_a_tag_longer_than_a_row_tag_may_be_is_refused(auth_client, saved_row, tag):
    dataset, _, _, row, old = saved_row
    response = _post(
        auth_client,
        dataset,
        old["id"],
        [{"op": "set_tags", "row_ids": [str(row.id)], "add": [tag]}],
    )
    assert response.status_code == 400
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2
    row.refresh_from_db()
    assert "tags" not in row.metadata.get("metadata", {})


def test_a_row_cannot_hold_more_than_a_hundred_tags(auth_client, saved_row):
    dataset, _, _, row, old = saved_row
    response = _post(
        auth_client,
        dataset,
        old["id"],
        [
            {
                "op": "set_tags",
                "row_ids": [str(row.id)],
                "add": [f"t{i}" for i in range(101)],
            }
        ],
    )
    assert response.status_code == 400
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 2


def test_a_tag_of_exactly_the_limit_is_kept(auth_client, saved_row):
    dataset, _, _, row, old = saved_row
    _save(
        auth_client,
        dataset,
        old["id"],
        operations=[{"op": "set_tags", "row_ids": [str(row.id)], "add": ["z" * 64]}],
    )
    row.refresh_from_db()
    assert row.metadata["metadata"]["tags"] == ["z" * 64]


@pytest.mark.parametrize(
    "operation",
    [
        {"op": "set_tags", "add": ["leak"]},
        {"op": "set_status", "status": "approved"},
    ],
)
def test_status_and_tags_cannot_reach_another_datasets_row(
    auth_client, saved_row, operation
):
    dataset, _, _, row, old = saved_row
    other = Dataset.objects.create(
        name="Another dataset",
        organization=dataset.organization,
        workspace=dataset.workspace,
        user=dataset.user,
    )
    other_row = Row.objects.create(dataset=other, order=0)
    response = _post(
        auth_client, dataset, old["id"], [{**operation, "row_ids": [str(other_row.id)]}]
    )
    assert response.status_code == 400
    other_row.refresh_from_db()
    assert "status" not in other_row.metadata
    assert "tags" not in (other_row.metadata.get("metadata") or {})


def test_status_and_tags_need_workspace_write_access(
    auth_client, saved_row, monkeypatch
):
    from accounts.models.user import User

    dataset, _, _, row, old = saved_row
    monkeypatch.setattr(User, "can_write_to_workspace", lambda *args: False)
    response = _post(
        auth_client,
        dataset,
        old["id"],
        [{"op": "set_status", "row_ids": [str(row.id)], "status": "approved"}],
    )
    assert response.status_code == 403
    row.refresh_from_db()
    assert "status" not in row.metadata


def test_another_workspaces_dataset_is_not_found(auth_client, saved_row):
    import uuid

    dataset, _, _, row, old = saved_row
    dataset.id = uuid.uuid4()
    response = _post(
        auth_client,
        dataset,
        old["id"],
        [{"op": "set_status", "row_ids": [str(row.id)], "status": "approved"}],
    )
    assert response.status_code == 404
