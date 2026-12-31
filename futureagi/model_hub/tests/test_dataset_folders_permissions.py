"""Workspace permissions for dataset folder reads and mutations."""

from uuid import uuid4

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory

from accounts.authentication import bearer_is_support_session
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.dataset_folders import DatasetFolder
from model_hub.models.develop_dataset import Dataset
from model_hub.views.dataset_folders import (
    DatasetFoldersView,
    DatasetFolderView,
    MoveDatasetsToFolderView,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

FOLDERS_URL = "/model-hub/dataset-folders/"
MOVE_URL = f"{FOLDERS_URL}move-datasets/"


def _workspace_user(organization, workspace, *, role, level, ws_role, ws_level):
    person = User.objects.create_user(
        email=f"dataset-folder-{uuid4().hex}@futureagi.com",
        password="testpassword123",
        name=f"Dataset folder {role}",
        organization=organization,
        organization_role=role,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role=role,
        level=level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=person,
        workspace=workspace,
        role=ws_role,
        level=ws_level,
        organization_membership=membership,
        is_active=True,
    )
    return person


@pytest.fixture
def viewer(organization, workspace):
    return _workspace_user(
        organization,
        workspace,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
    )


@pytest.fixture
def folder(organization, workspace):
    return DatasetFolder.objects.create(
        organization=organization,
        workspace=workspace,
        path="existing",
    )


@pytest.fixture
def dataset(user, organization, workspace):
    return Dataset.no_workspace_objects.create(
        name="Folder dataset",
        source=DatasetSourceChoices.BUILD.value,
        organization=organization,
        workspace=workspace,
        user=user,
    )


def _support_client(user, workspace):
    access = start_sos_session(user, source="dataset-folder-tests")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _mutation(client, operation, folder, dataset):
    if operation == "create":
        return client.post(FOLDERS_URL, {"path": "created"}, format="json")
    if operation == "rename":
        return client.patch(
            f"{FOLDERS_URL}{folder.id}/", {"path": "renamed"}, format="json"
        )
    if operation == "delete":
        return client.delete(f"{FOLDERS_URL}{folder.id}/")
    return client.post(
        MOVE_URL,
        {"dataset_ids": [str(dataset.id)], "folder_id": str(folder.id)},
        format="json",
    )


@pytest.mark.parametrize("operation", ["create", "rename", "delete", "move"])
def test_viewer_cannot_mutate_dataset_folders(
    viewer, workspace, folder, dataset, operation
):
    client = sign_in(viewer, workspace=workspace)
    response = _mutation(client, operation, folder, dataset)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content


@pytest.mark.parametrize("operation", ["create", "rename", "delete", "move"])
def test_viewer_cannot_mutate_dataset_folders_with_forced_authentication(
    api_client, viewer, workspace, folder, dataset, operation
):
    api_client.force_authenticate(user=viewer)
    api_client.set_workspace(workspace)
    response = _mutation(api_client, operation, folder, dataset)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content


@pytest.mark.parametrize("operation", ["create", "rename", "delete", "move"])
def test_support_session_cannot_mutate_dataset_folders(
    user, workspace, folder, dataset, operation
):
    response = _mutation(_support_client(user, workspace), operation, folder, dataset)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"
    assert response.json()["detail"] == RefusesSupportSession.message


def test_workspace_writer_can_mutate_all_dataset_folder_endpoints(
    user, organization, workspace
):
    client = sign_in(user, workspace=workspace)
    prefix = f"writer-{uuid4().hex}"

    created = client.post(FOLDERS_URL, {"path": f"{prefix}/created"}, format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content
    folder_id = created.json()["result"]["id"]

    renamed = client.patch(
        f"{FOLDERS_URL}{folder_id}/",
        {"path": f"{prefix}/renamed"},
        format="json",
    )
    assert renamed.status_code == status.HTTP_200_OK, renamed.content

    dataset = Dataset.no_workspace_objects.create(
        name="Writer folder dataset",
        source=DatasetSourceChoices.BUILD.value,
        organization=organization,
        workspace=workspace,
        user=user,
    )
    moved = client.post(
        MOVE_URL,
        {"dataset_ids": [str(dataset.id)], "folder_id": folder_id},
        format="json",
    )
    assert moved.status_code == status.HTTP_200_OK, moved.content
    dataset.refresh_from_db()
    assert str(dataset.folder_id) == folder_id

    deleted = client.delete(f"{FOLDERS_URL}{folder_id}/")
    assert deleted.status_code == status.HTTP_200_OK, deleted.content
    dataset.refresh_from_db()
    assert dataset.folder_id is None


@pytest.mark.parametrize("reader", ["viewer", "support"])
def test_readers_can_list_and_view_dataset_folders(
    user, viewer, workspace, folder, reader
):
    client = (
        sign_in(viewer, workspace=workspace)
        if reader == "viewer"
        else _support_client(user, workspace)
    )

    listed = client.get(FOLDERS_URL)
    detail = client.get(f"{FOLDERS_URL}{folder.id}/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert detail.status_code == status.HTTP_200_OK, detail.content


@pytest.mark.parametrize(
    "view_class", [DatasetFoldersView, DatasetFolderView, MoveDatasetsToFolderView]
)
def test_safe_permissions_allow_workspace_readers_on_all_views(
    viewer, workspace, view_class
):
    request = APIRequestFactory().get("/")
    request.user = viewer
    request.workspace = workspace
    view = view_class()
    view.request = request

    assert all(
        permission.has_permission(request, view)
        for permission in view.get_permissions()
    )
