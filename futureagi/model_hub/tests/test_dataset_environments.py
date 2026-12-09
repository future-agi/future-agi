"""Environment registration, label classification and atomic move history."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import pytest
from django.urls import reverse

from accounts.models.organization import Organization
from accounts.models.user import User
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionTag
from model_hub.models.develop_dataset import Dataset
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


def _settings(dataset):
    return reverse("edit-dataset-behavior", kwargs={"dataset_id": dataset.id})


def test_custom_environment_registration_preserves_unrelated_configuration(
    auth_client,
    version_api_dataset,
):
    dataset = version_api_dataset
    dataset.dataset_config = {"schema": {"enforce": "off"}, "dismiss_banner": False}
    dataset.save(update_fields=["dataset_config"])
    response = auth_client.put(
        _settings(dataset),
        {
            "dataset_config": {"environment_labels": ["canary"]},
        },
        format="json",
    )
    assert response.status_code == 200
    dataset.refresh_from_db()
    assert dataset.dataset_config == {
        "schema": {"enforce": "off"},
        "dismiss_banner": False,
        "environment_labels": ["canary"],
    }
    version = DatasetVersion.objects.create(dataset=dataset)
    tagged = auth_client.patch(
        _url(dataset, version.id),
        {
            "tag": "canary",
            "note": "  Validated  ",
        },
        format="json",
    )
    assert tagged.status_code == 200
    data = tagged.json()["result"]["version"]
    assert data["labels"] == [{"name": "canary", "kind": "environment"}]
    assert data["tags"] == ["canary"]
    move = data["label_moves"][0]
    keys = ("label", "kind", "from", "to", "note", "actor")
    assert {key: move[key] for key in keys} == {
        "label": "canary",
        "kind": "environment",
        "from": None,
        "to": 1,
        "note": "Validated",
        "actor": dataset.user.name or "Member",
    }
    assert move["at"]
    assert auth_client.get(_url(dataset)).json()["result"]["versions"][0] == data


@pytest.mark.parametrize("labels", [None, "canary", ["Upper"], ["a", "a"], [""]])
def test_environment_registration_refuses_invalid_names(
    auth_client,
    version_api_dataset,
    labels,
):
    dataset = version_api_dataset
    previous = dataset.dataset_config
    response = auth_client.put(
        _settings(dataset),
        {
            "dataset_config": {"environment_labels": labels},
        },
        format="json",
    )
    assert response.status_code == 400
    dataset.refresh_from_db()
    assert dataset.dataset_config == previous


@pytest.mark.parametrize("note", [None, "", "   "])
def test_environment_missing_note_does_not_change_description_or_holder(
    auth_client,
    version_api_dataset,
    note,
):
    dataset = version_api_dataset
    previous = DatasetVersion.objects.create(dataset=dataset)
    target = DatasetVersion.objects.create(dataset=dataset, description="Keep")
    DatasetVersionTag.objects.create(
        dataset=dataset,
        version=previous,
        name="production",
    )
    body = {"tag": "production", "description": "Must not persist"}
    if note is not None:
        body["note"] = note
    response = auth_client.patch(_url(dataset, target.id), body, format="json")
    assert response.status_code == 400
    assert response.json()["result"] == "Add a note to move an environment"
    target.refresh_from_db()
    assert target.description == "Keep"
    assert DatasetVersionTag.objects.get(dataset=dataset).version_id == previous.id


def test_environment_move_history_and_same_version_retry(
    auth_client,
    version_api_dataset,
):
    dataset = version_api_dataset
    first = DatasetVersion.objects.create(dataset=dataset)
    second = DatasetVersion.objects.create(dataset=dataset)
    for version, note in ((first, "Initial"), (second, "Promoted")):
        response = auth_client.patch(
            _url(dataset, version.id),
            {
                "tag": "staging",
                "note": note,
            },
            format="json",
        )
        assert response.status_code == 200
    assert response.json()["result"]["tag_moved_from"] == str(first.id)
    data = response.json()["result"]["version"]
    assert data["label_moves"][0]["from"] == 1
    assert data["label_moves"][0]["to"] == 2
    assert data["label_moves"][0]["note"] == "Promoted"
    retry = auth_client.patch(
        _url(dataset, second.id),
        {"tag": "staging"},
        format="json",
    )
    assert retry.status_code == 200
    assert retry.json()["result"]["tag_moved_from"] is None
    assert retry.json()["result"]["version"]["label_moves"] == data["label_moves"]
    first_read = auth_client.get(_url(dataset, first.id)).json()["result"]["version"]
    assert first_read["labels"] == []
    assert len(first_read["label_moves"]) == 1
    assert first_read["label_moves"][0]["note"] == "Initial"
    dataset.refresh_from_db()
    assert len(dataset.dataset_config["label_moves"]) == 2


def test_save_environment_tag_uses_description_as_note(auth_client, saved_row):
    dataset, _, _, row, old = saved_row
    result = _save(
        auth_client,
        dataset,
        old["id"],
        tag="production",
        description="Release candidate",
        operations=[
            {
                "op": "set_row_metadata",
                "row_id": str(row.id),
                "metadata": {"reviewed": True},
            }
        ],
    )
    assert result["version"]["labels"] == [
        {"name": "production", "kind": "environment"},
    ]
    assert result["version"]["label_moves"][0]["note"] == "Release candidate"


def test_environment_writes_require_workspace_access(
    auth_client,
    version_api_dataset,
    monkeypatch,
):
    dataset = version_api_dataset
    version = DatasetVersion.objects.create(dataset=dataset)
    monkeypatch.setattr(User, "can_write_to_workspace", lambda *args: False)
    response = auth_client.put(
        _settings(dataset),
        {
            "dataset_config": {"environment_labels": ["canary"]},
        },
        format="json",
    )
    assert response.status_code == 403
    response = auth_client.patch(
        _url(dataset, version.id),
        {
            "tag": "production",
            "note": "No access",
        },
        format="json",
    )
    assert response.status_code == 403
    assert not DatasetVersionTag.objects.filter(dataset=dataset).exists()


def test_version_writes_hide_other_organization(auth_client, version_api_dataset):
    dataset = version_api_dataset
    other = Organization.objects.create(name="Other dataset organization")
    hidden = Dataset.no_workspace_objects.create(
        name="Private dataset",
        organization=other,
        workspace=None,
        user=dataset.user,
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=hidden)
    assert (
        auth_client.post(
            _url(hidden),
            {
                "base_version_id": str(version.id),
                "operations": [],
            },
            format="json",
        ).status_code
        == 404
    )
    assert (
        auth_client.patch(
            _url(hidden, version.id),
            {
                "tag": "production",
                "note": "No access",
            },
            format="json",
        ).status_code
        == 404
    )
    assert (
        auth_client.put(
            _settings(hidden),
            {
                "dataset_config": {"environment_labels": ["canary"]},
            },
            format="json",
        ).status_code
        == 404
    )
