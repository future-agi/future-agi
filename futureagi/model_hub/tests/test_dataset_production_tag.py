"""A dataset tagged as production traffic: the dataset list says where each
dataset came from and whether it holds production traffic, and the behaviour
edit sets the tag."""

import pytest

from model_hub.models.develop_dataset import Dataset

pytestmark = pytest.mark.django_db

DATASETS = "/model-hub/develops/get-datasets/"


def _dataset(organization, workspace, user, name) -> Dataset:
    return Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


def _behaviour(auth_client, dataset, body):
    return auth_client.put(
        f"/model-hub/develops/{dataset.id}/edit_dataset_behavior/", body, format="json"
    )


def _listed(auth_client, *names) -> dict[str, tuple[str, bool]]:
    response = auth_client.get(DATASETS)
    assert response.status_code == 200, response.content
    return {
        row["name"]: (row["source"], row["is_production"])
        for row in response.json()["result"]["datasets"]
        if row["name"] in names
    }


def test_the_edit_tags_a_dataset_and_the_list_says_so(
    auth_client, organization, workspace, user
):
    tagged = _dataset(organization, workspace, user, "Production calls")
    _dataset(organization, workspace, user, "Hand-written cases")

    tagging = _behaviour(auth_client, tagged, {"is_production": True})
    # An edit that does not name the tag leaves it as it is.
    renaming = _behaviour(auth_client, tagged, {"dataset_name": "Production chats"})

    assert tagging.status_code == 200, tagging.content
    assert renaming.status_code == 200, renaming.content
    assert _listed(auth_client, "Production chats", "Hand-written cases") == {
        "Production chats": ("build", True),
        "Hand-written cases": ("build", False),
    }


def test_the_edit_removes_the_tag(auth_client, organization, workspace, user):
    tagged = _dataset(organization, workspace, user, "Production calls")
    Dataset.objects.filter(id=tagged.id).update(is_production=True)

    response = _behaviour(auth_client, tagged, {"is_production": False})

    assert response.status_code == 200, response.content
    assert _listed(auth_client, "Production calls") == {
        "Production calls": ("build", False)
    }
