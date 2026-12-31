"""Support sessions may read a dataset's versions, not save, edit or tag them."""

from types import SimpleNamespace

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIRequestFactory

from accounts.authentication import bearer_is_support_session
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.user import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.dataset_versions import (
    DatasetVersion,
    DatasetVersionItem,
    DatasetVersionTag,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views.dataset_versions import (
    DatasetVersionDetailView,
    DatasetVersionListView,
)
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]


def _support_client(user, workspace):
    """A session support started for ``user``."""
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _api_key_client(user, workspace):
    """A full-access API key that acts as ``user``."""
    key = OrgApiKey.no_workspace_objects.create(
        name="Dataset versions API key",
        organization=workspace.organization,
        workspace=workspace,
        type="user",
        user=user,
        api_key="dataset-versions-api-key",
        secret_key="dataset-versions-secret-key",
    )
    client = SignedInClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _versions_url(scene):
    return reverse("dataset-version-list", kwargs={"dataset_id": scene.dataset.pk})


def _version_url(scene, version_id):
    kwargs = {"dataset_id": scene.dataset.pk, "version_id": version_id}
    return reverse("dataset-version-detail", kwargs=kwargs)


def _save_cell(client, scene, base, value, description):
    operation = {
        "op": "update_cell",
        "row_id": str(scene.row.pk),
        "column_id": str(scene.column.pk),
        "value": value,
    }
    body = {
        "base_version_id": base,
        "description": description,
        "operations": [operation],
    }
    return client.post(_versions_url(scene), body, format="json")


def _update(client, scene, version_id, body):
    return client.patch(_version_url(scene, version_id), body, format="json")


@pytest.fixture
def scene(organization, workspace, user):
    """A one-row dataset with two saved versions; the first holds both labels."""
    dataset = Dataset.no_workspace_objects.create(
        name="Versioned examples",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    column = Column.no_workspace_objects.create(
        name="question",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.no_workspace_objects.create(dataset=dataset, order=0)
    Cell.no_workspace_objects.create(
        dataset=dataset, column=column, row=row, value="original"
    )
    scene = SimpleNamespace(dataset=dataset, column=column, row=row)

    client = sign_in(user, workspace=workspace)
    saved = _save_cell(client, scene, None, "one", "First save")
    assert saved.status_code == status.HTTP_201_CREATED, saved.content
    scene.first = saved.json()["result"]["version"]["id"]
    saved = _save_cell(client, scene, scene.first, "two", "Second save")
    assert saved.status_code == status.HTTP_201_CREATED, saved.content
    scene.second = saved.json()["result"]["version"]["id"]
    for label in ("golden", "production"):
        body = {"tag": label, "note": "Baseline"}
        tagged = _update(client, scene, scene.first, body)
        assert tagged.status_code == status.HTTP_200_OK, tagged.content
    return scene


def _create_from_items(client, scene):
    body = {"items": [{"input": {"question": "2 + 2?"}, "expected": "4"}]}
    return client.post(_versions_url(scene), body, format="json")


def _save_row_change(client, scene):
    return _save_cell(client, scene, scene.second, "three", "Third save")


def _restore_first(client, scene):
    body = {"base_version_id": scene.second, "restore_from": scene.first}
    return client.post(_versions_url(scene), body, format="json")


def _move_tag(client, scene):
    return _update(client, scene, scene.second, {"tag": "golden"})


def _move_environment(client, scene):
    body = {"tag": "production", "note": "Promote"}
    return _update(client, scene, scene.second, body)


def _clear_tags(client, scene):
    return _update(client, scene, scene.first, {"tag": None})


def _edit_description(client, scene):
    return _update(client, scene, scene.second, {"description": "Reviewed"})


CREATED, OK = status.HTTP_201_CREATED, status.HTTP_200_OK

# Each write, the status it answers when allowed, and what it then changes.
writes = pytest.mark.parametrize(
    ("write", "accepted", "changes"),
    [
        (_create_from_items, CREATED, {"versions": 3}),
        (_save_row_change, CREATED, {"versions": 3, "cell": "three"}),
        (_restore_first, CREATED, {"versions": 3, "cell": "one"}),
        (_move_tag, OK, {"golden": "second"}),
        (_move_environment, OK, {"production": "second"}),
        (_clear_tags, OK, {"golden": None, "production": None}),
        (_edit_description, OK, {"description": "Reviewed"}),
    ],
    ids=[
        "create-from-items",
        "save-row-change",
        "restore",
        "move-tag",
        "move-environment",
        "clear-tags",
        "edit-description",
    ],
)


def _stored_rows(scene):
    """Every stored row that these writes can add or change."""
    dataset = scene.dataset
    items = DatasetVersionItem.no_workspace_objects
    audited = [AuditAction.DATASET_VERSION_SAVED, AuditAction.DATASET_LABEL_MOVED]
    querysets = [
        Dataset.no_workspace_objects.filter(pk=dataset.pk),
        DatasetVersion.no_workspace_objects.filter(dataset=dataset),
        items.filter(dataset_version__dataset=dataset),
        DatasetVersionTag.objects.filter(dataset=dataset),
        Row.no_workspace_objects.filter(dataset=dataset),
        Cell.no_workspace_objects.filter(dataset=dataset),
        AuditLog.no_workspace_objects.filter(action__in=audited),
    ]
    return [list(queryset.order_by("pk").values()) for queryset in querysets]


def _summary(scene):
    """The version count, live cell, label holders and second description."""
    names = {scene.first: "first", scene.second: "second"}
    versions = DatasetVersion.no_workspace_objects.filter(dataset=scene.dataset)
    tags = DatasetVersionTag.objects.filter(dataset=scene.dataset)
    holders = {tag.name: names[str(tag.version_id)] for tag in tags}
    cell = Cell.no_workspace_objects.get(row=scene.row, column=scene.column)
    return {
        "versions": versions.count(),
        "cell": cell.value,
        "golden": holders.get("golden"),
        "production": holders.get("production"),
        "description": versions.get(pk=scene.second).description,
    }


@writes
def test_support_session_cannot_write(user, workspace, scene, write, accepted, changes):
    support = _support_client(user, workspace)
    stored = _stored_rows(scene)

    response = write(support, scene)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message
    assert _stored_rows(scene) == stored


@writes
@pytest.mark.parametrize(
    "make_client", [sign_in, _api_key_client], ids=["signed-in", "api-key"]
)
def test_the_users_own_credentials_can_write(
    user, workspace, scene, make_client, write, accepted, changes
):
    client = make_client(user, workspace=workspace)
    summary = _summary(scene)
    assert summary == {
        "versions": 2,
        "cell": "two",
        "golden": "first",
        "production": "first",
        "description": "Second save",
    }

    response = write(client, scene)

    assert response.status_code == accepted, response.content
    assert _summary(scene) == {**summary, **changes}


@pytest.mark.parametrize(
    "make_client",
    [_support_client, sign_in, _api_key_client],
    ids=["support", "signed-in", "api-key"],
)
def test_every_caller_can_read_versions(user, workspace, scene, make_client):
    client = make_client(user, workspace=workspace)
    kwargs = {"dataset_id": scene.dataset.pk}
    resolve_url = reverse("dataset-version-resolve", kwargs=kwargs)

    listed = client.get(_versions_url(scene))
    detail = client.get(_version_url(scene, scene.first))
    resolved = client.get(resolve_url, {"tag": "golden"})

    assert listed.status_code == status.HTTP_200_OK, listed.content
    versions = listed.json()["result"]["versions"]
    assert [version["id"] for version in versions] == [scene.second, scene.first]
    assert detail.status_code == status.HTTP_200_OK, detail.content
    result = detail.json()["result"]
    assert result["version"]["id"] == scene.first
    assert result["version"]["tags"] == ["golden", "production"]
    values = [item["input"]["values"] for item in result["items"]]
    assert values == [{str(scene.column.pk): "one"}]
    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    assert resolved.json()["result"]["version"]["id"] == scene.first


@pytest.mark.parametrize("view", [DatasetVersionListView, DatasetVersionDetailView])
def test_only_unsafe_methods_refuse_support_sessions(view):
    refused = set()
    for method in ("GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"):
        instance = view()
        instance.request = APIRequestFactory().generic(method, "/")
        permissions = instance.get_permissions()
        if any(isinstance(p, RefusesSupportSession) for p in permissions):
            refused.add(method)

    assert refused == {"POST", "PUT", "PATCH", "DELETE"}
    # A view built without a request, as schema generation may do.
    assert [type(p) for p in view().get_permissions()] == [IsAuthenticated]
