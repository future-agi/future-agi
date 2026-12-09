"""Runtime switch to disable dataset versioning routes cleanly."""

import uuid

import pytest
from django.urls import reverse
from rest_framework.test import APIRequestFactory

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.services import dataset_version_table
from model_hub.views.dataset_version_changes import DatasetVersionChangesView
from model_hub.views.dataset_version_table import DatasetVersionTableView
from model_hub.views.dataset_versions import (
    DatasetVersionDetailView,
    DatasetVersionListView,
    DatasetVersionResolveView,
)


def test_versioning_switch_helper_reads_env_per_call(monkeypatch):
    monkeypatch.delenv("DSX_DATASET_VERSIONING_ENABLED", raising=False)
    assert dataset_version_table.versioning_enabled() is True

    for off in ("false", "0", "no", "off", "FALSE", " Off "):
        monkeypatch.setenv("DSX_DATASET_VERSIONING_ENABLED", off)
        assert dataset_version_table.versioning_enabled() is False, off

    for on in ("", "true", "1", "yes", "on"):
        monkeypatch.setenv("DSX_DATASET_VERSIONING_ENABLED", on)
        assert dataset_version_table.versioning_enabled() is True, on


@pytest.mark.parametrize(
    "view_cls",
    [
        DatasetVersionListView,
        DatasetVersionResolveView,
        DatasetVersionDetailView,
        DatasetVersionTableView,
        DatasetVersionChangesView,
    ],
)
def test_every_version_view_refuses_with_409_dataset_versioning_off(
    monkeypatch, view_cls
):
    monkeypatch.setenv("DSX_DATASET_VERSIONING_ENABLED", "false")
    factory = APIRequestFactory()
    request = factory.get("/model-hub/datasets/ds-1/versions/")
    response = view_cls.as_view()(
        request, dataset_id=uuid.uuid4(), version_id=uuid.uuid4()
    )
    assert response.status_code == 409
    assert response.data.get("code") == "dataset_versioning_off" or getattr(
        response, "exception", False
    )


def test_version_list_post_and_detail_patch_refuse_before_write_when_off(monkeypatch):
    monkeypatch.setenv("DSX_DATASET_VERSIONING_ENABLED", "off")
    factory = APIRequestFactory()

    post_resp = DatasetVersionListView.as_view()(
        factory.post("/model-hub/datasets/ds-1/versions/", {"items": []}, format="json"),
        dataset_id=uuid.uuid4(),
    )
    assert post_resp.status_code == 409

    patch_resp = DatasetVersionDetailView.as_view()(
        factory.patch(
            "/model-hub/datasets/ds-1/versions/v-1/", {"tag": "prod"}, format="json"
        ),
        dataset_id=uuid.uuid4(),
        version_id=uuid.uuid4(),
    )
    assert patch_resp.status_code == 409


@pytest.fixture
def versioned_dataset(organization, workspace, user):
    return Dataset.objects.create(
        name="Versioning switch dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


def _urls(dataset):
    version_id = uuid.uuid4()
    kwargs = {"dataset_id": dataset.id}
    detail = {**kwargs, "version_id": version_id}
    return {
        "list": reverse("dataset-version-list", kwargs=kwargs),
        "resolve": reverse("dataset-version-resolve", kwargs=kwargs),
        "detail": reverse("dataset-version-detail", kwargs=detail),
    }


@pytest.mark.django_db
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
@pytest.mark.parametrize("value", ["false", "0", "off"])
def test_version_reads_answer_a_typed_refusal_when_versioning_is_off(
    auth_client, versioned_dataset, monkeypatch, value
):
    monkeypatch.setenv("DSX_DATASET_VERSIONING_ENABLED", value)
    urls = _urls(versioned_dataset)

    for name in ("list", "detail"):
        response = auth_client.get(urls[name])
        assert response.status_code == 409, name
        assert response.json()["code"] == "dataset_versioning_off", name
    response = auth_client.get(urls["resolve"], {"as_of": "2030-01-01T00:00:00Z"})
    assert response.status_code == 409
    assert response.json()["code"] == "dataset_versioning_off"


@pytest.mark.django_db
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
def test_a_save_creates_no_version_when_versioning_is_off(
    auth_client, versioned_dataset, monkeypatch
):
    monkeypatch.setenv("DSX_DATASET_VERSIONING_ENABLED", "false")

    response = auth_client.post(
        _urls(versioned_dataset)["list"], {"items": []}, format="json"
    )

    assert response.status_code == 409
    assert response.json()["code"] == "dataset_versioning_off"
    assert DatasetVersion.objects.filter(dataset=versioned_dataset).count() == 0


@pytest.mark.django_db
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
@pytest.mark.parametrize("value", [None, "", "true", "1"])
def test_versioning_stays_on_unless_turned_off(
    auth_client, versioned_dataset, monkeypatch, value
):
    if value is None:
        monkeypatch.delenv("DSX_DATASET_VERSIONING_ENABLED", raising=False)
    else:
        monkeypatch.setenv("DSX_DATASET_VERSIONING_ENABLED", value)

    response = auth_client.get(_urls(versioned_dataset)["list"])

    assert response.status_code == 200
