"""Workspace RBAC for prompt folders and prompt base templates."""

from uuid import uuid4

import pytest
from rest_framework import status

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.services.sos_service import start_sos_session
from model_hub.models.prompt_base_template import PromptBaseTemplate
from model_hub.models.prompt_folders import PromptFolder
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db

FOLDER_URL = "/model-hub/prompt-folders/"
BASE_TEMPLATE_URL = "/model-hub/prompt-base-templates/"


def _workspace_user(organization, workspace, *, role, level):
    person = User.objects.create_user(
        email=f"prompt-rbac-{uuid4().hex}@futureagi.com",
        password="testpassword123",
        name=f"Prompt RBAC {role}",
        organization=organization,
        organization_role=role,
    )
    organization_membership = OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=organization,
        role=role,
        level=level,
        is_active=True,
    )
    workspace_role = (
        OrganizationRoles.WORKSPACE_VIEWER
        if level == Level.VIEWER
        else OrganizationRoles.WORKSPACE_MEMBER
    )
    workspace_level = (
        Level.WORKSPACE_VIEWER if level == Level.VIEWER else Level.WORKSPACE_MEMBER
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=person,
        workspace=workspace,
        role=workspace_role,
        level=workspace_level,
        organization_membership=organization_membership,
        is_active=True,
    )
    return person


def _support_client(user, workspace):
    access = start_sos_session(user, source="prompt-rbac-test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _folder(organization, workspace, user, name):
    return PromptFolder.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        created_by=user,
    )


def _base_template(organization, workspace, user, name):
    return PromptBaseTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        category="RBAC",
        prompt_config_snapshot={"messages": []},
        created_by=user,
    )


def _assert_reads_succeed(client, folder, base_template):
    folder_list = client.get(FOLDER_URL)
    assert folder_list.status_code == status.HTTP_200_OK, folder_list.content
    folder_detail = client.get(f"{FOLDER_URL}{folder.id}/")
    assert folder_detail.status_code == status.HTTP_200_OK, folder_detail.content

    base_list = client.get(BASE_TEMPLATE_URL, {"page_size": 25})
    assert base_list.status_code == status.HTTP_200_OK, base_list.content
    base_detail = client.get(f"{BASE_TEMPLATE_URL}{base_template.id}/")
    assert base_detail.status_code == status.HTTP_200_OK, base_detail.content


def _assert_write_refused(response, *, code=None):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    if code is not None:
        assert response.json()["code"] == code


def _assert_folder_mutations_refused(client, folder_name, folder):
    original_name = folder.name
    create_response = client.post(FOLDER_URL, {"name": folder_name}, format="json")
    _assert_write_refused(create_response)
    assert not PromptFolder.no_workspace_objects.filter(name=folder_name).exists()

    update_response = client.patch(
        f"{FOLDER_URL}{folder.id}/",
        {"name": f"{original_name} updated"},
        format="json",
    )
    _assert_write_refused(update_response)
    folder.refresh_from_db()
    assert folder.name == original_name

    delete_response = client.delete(f"{FOLDER_URL}{folder.id}/")
    _assert_write_refused(delete_response)
    folder.refresh_from_db()
    assert folder.deleted is False


def _assert_base_mutations_refused(client, base_name, base_template):
    create_response = client.post(
        BASE_TEMPLATE_URL,
        {"name": base_name, "category": "RBAC"},
        format="json",
    )
    _assert_write_refused(create_response)
    assert not PromptBaseTemplate.no_workspace_objects.filter(name=base_name).exists()

    updated_name = f"{base_template.name} updated"
    update_response = client.patch(
        f"{BASE_TEMPLATE_URL}{base_template.id}/",
        {"name": updated_name},
        format="json",
    )
    _assert_write_refused(update_response)
    base_template.refresh_from_db()
    assert base_template.name != updated_name

    delete_response = client.delete(f"{BASE_TEMPLATE_URL}{base_template.id}/")
    _assert_write_refused(delete_response)
    base_template.refresh_from_db()
    assert base_template.deleted is False


def test_workspace_viewer_can_read_but_cannot_mutate_prompt_library(
    organization, workspace, user
):
    folder = _folder(organization, workspace, user, "Viewer prompt folder")
    base_template = _base_template(
        organization, workspace, user, "Viewer prompt base template"
    )
    viewer = _workspace_user(
        organization,
        workspace,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
    )
    client = sign_in(viewer, workspace=workspace)

    _assert_reads_succeed(client, folder, base_template)
    _assert_folder_mutations_refused(client, "Viewer-created folder", folder)
    _assert_base_mutations_refused(
        client, "Viewer-created base template", base_template
    )


def test_support_session_can_read_but_cannot_mutate_prompt_library(
    organization, workspace, user
):
    folder = _folder(organization, workspace, user, "Support prompt folder")
    base_template = _base_template(
        organization, workspace, user, "Support prompt base template"
    )
    client = _support_client(user, workspace)

    _assert_reads_succeed(client, folder, base_template)

    create_folder = client.post(
        FOLDER_URL, {"name": "Support-created folder"}, format="json"
    )
    _assert_write_refused(create_folder, code="support_session")
    assert not PromptFolder.no_workspace_objects.filter(
        name="Support-created folder"
    ).exists()
    update_folder = client.patch(
        f"{FOLDER_URL}{folder.id}/", {"name": "Support folder updated"}, format="json"
    )
    _assert_write_refused(update_folder, code="support_session")
    folder.refresh_from_db()
    assert folder.name == "Support prompt folder"
    delete_folder = client.delete(f"{FOLDER_URL}{folder.id}/")
    _assert_write_refused(delete_folder, code="support_session")
    folder.refresh_from_db()
    assert folder.deleted is False

    create_base = client.post(
        BASE_TEMPLATE_URL,
        {"name": "Support-created base template", "category": "RBAC"},
        format="json",
    )
    _assert_write_refused(create_base, code="support_session")
    assert not PromptBaseTemplate.no_workspace_objects.filter(
        name="Support-created base template"
    ).exists()
    update_base = client.patch(
        f"{BASE_TEMPLATE_URL}{base_template.id}/",
        {"name": "Support base template updated"},
        format="json",
    )
    _assert_write_refused(update_base, code="support_session")
    base_template.refresh_from_db()
    assert base_template.name == "Support prompt base template"
    delete_base = client.delete(f"{BASE_TEMPLATE_URL}{base_template.id}/")
    _assert_write_refused(delete_base, code="support_session")
    base_template.refresh_from_db()
    assert base_template.deleted is False


def _assert_prompt_library_writes(client, suffix):
    folder_name = f"{suffix} prompt folder"
    folder_response = client.post(FOLDER_URL, {"name": folder_name}, format="json")
    assert folder_response.status_code == status.HTTP_201_CREATED
    folder_id = folder_response.json()["result"]["id"]
    folder_update = client.patch(
        f"{FOLDER_URL}{folder_id}/",
        {"name": f"{folder_name} updated"},
        format="json",
    )
    assert folder_update.status_code == status.HTTP_200_OK, folder_update.content
    folder_delete = client.delete(f"{FOLDER_URL}{folder_id}/")
    assert folder_delete.status_code == status.HTTP_200_OK, folder_delete.content

    base_name = f"{suffix} prompt base template"
    base_response = client.post(
        BASE_TEMPLATE_URL,
        {"name": base_name, "category": "RBAC"},
        format="json",
    )
    assert base_response.status_code == status.HTTP_201_CREATED
    base_id = base_response.json()["result"]["id"]
    base_update = client.patch(
        f"{BASE_TEMPLATE_URL}{base_id}/",
        {"name": f"{base_name} updated"},
        format="json",
    )
    assert base_update.status_code == status.HTTP_200_OK, base_update.content
    base_delete = client.delete(f"{BASE_TEMPLATE_URL}{base_id}/")
    assert base_delete.status_code == status.HTTP_200_OK, base_delete.content


def test_workspace_editor_and_admin_can_mutate_prompt_library(
    organization, workspace, user
):
    editor = _workspace_user(
        organization,
        workspace,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
    )
    _assert_prompt_library_writes(sign_in(editor, workspace=workspace), "Editor")
    _assert_prompt_library_writes(sign_in(user, workspace=workspace), "Admin")
