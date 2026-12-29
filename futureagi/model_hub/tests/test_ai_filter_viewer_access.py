"""Workspace Viewers may use Ask AI: POST /model-hub/ai-filter/ only reads.

Callers sign in with a real token, so the authentication class's workspace
write check runs as it does in the app.
"""

import uuid
from unittest import mock

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.views import ai_filter
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import sign_in
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

URL = "/model-hub/ai-filter/"
WRITE_DENIED = "Write access denied to this workspace"
STATUS_FIELD = {
    "field": "status",
    "label": "Status",
    "type": "enum",
    "operators": ["is"],
    "choices": ["OK", "ERROR"],
}
AUTHORIZED_STATUS_FIELD = {
    "field": "status",
    "property_id": "system_attribute:traces:status",
    "label": "Status",
    "type": "string",
    "category": "system",
}


def _viewer(organization: Organization, workspace: Workspace) -> User:
    person = User.objects.create_user(
        email=f"ai-filter-viewer-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Ask AI viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER_VIEW_ONLY,
            "level": Level.VIEWER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=person,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_VIEWER,
            "level": Level.WORKSPACE_VIEWER,
            "organization_membership": membership,
            "is_active": True,
        },
    )
    return person


def _viewer_client(organization: Organization, workspace: Workspace) -> APIClient:
    return sign_in(_viewer(organization, workspace), workspace=workspace)


def _project(organization: Organization, workspace: Workspace) -> Project:
    return Project.objects.create(
        name=f"Ask AI {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _smart_body(project: Project) -> dict:
    return {
        "mode": "smart",
        "query": "errors",
        "source": "traces",
        "project_id": str(project.id),
        "schema": [STATUS_FIELD],
    }


def test_viewer_reaches_ai_filter_view(organization, workspace):
    client = _viewer_client(organization, workspace)

    response = client.post(URL, {"query": "errors", "schema": []}, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    body = response.content.decode()
    assert "Schema is required" in body
    assert WRITE_DENIED not in body


def test_viewer_smart_mode_returns_filters(organization, workspace):
    project = _project(organization, workspace)
    client = _viewer_client(organization, workspace)

    with (
        mock.patch.object(
            ai_filter,
            "_authorize_smart_property_schema",
            return_value=[AUTHORIZED_STATUS_FIELD],
        ),
        mock.patch.object(ai_filter, "_run_smart_agent", return_value=[]) as agent,
    ):
        response = client.post(URL, _smart_body(project), format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.data["result"]["filters"] == []
    agent.assert_called_once()


def test_viewer_cannot_read_another_workspace_project(organization, workspace, user):
    project = _project(organization, workspace)
    other = Workspace.objects.create(
        name="Other workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    client = _viewer_client(organization, other)

    with mock.patch.object(ai_filter, "_run_smart_agent", return_value=[]) as agent:
        response = client.post(URL, _smart_body(project), format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "project not found in workspace" in response.content.decode()
    agent.assert_not_called()
