"""Regression tests for binding trace share links to their authorized project."""

import uuid

import pytest

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from tracer.models.project import Project


def _make_org_workspace_projects():
    org = Organization.objects.create(name=f"ShareBind Org {uuid.uuid4().hex[:6]}")
    user = User.objects.create_user(
        email=f"sharebind-{uuid.uuid4().hex[:6]}@example.com",
        password="test-password-123!",
        organization=org,
        is_active=True,
    )
    workspace = Workspace.objects.create(
        name="ShareBind WS",
        organization=org,
        is_default=True,
        created_by=user,
    )
    project_a = Project.no_workspace_objects.create(
        name="Project A",
        organization=org,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={},
    )
    project_b = Project.no_workspace_objects.create(
        name="Project B",
        organization=org,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={},
    )
    return org, workspace, user, project_a, project_b


@pytest.mark.django_db
class TestSharedLinkCreateAndListProjectBinding:
    """API create/list scoping when a trace ID exists in multiple projects."""


    def test_create_project_id_on_non_trace_400(
        self, auth_client, organization, workspace
    ):
        project = Project.no_workspace_objects.create(
            name="NonTrace Proj",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        response = auth_client.post(
            "/tracer/shared-links/",
            {
                "resource_type": "dashboard",
                "resource_id": str(uuid.uuid4()),
                "project_id": str(project.id),
            },
            format="json",
        )
        assert response.status_code == 400


    @pytest.mark.parametrize(
        "params",
        [
            {
                "resource_type": "trace",
                "resource_id": str(uuid.uuid4()),
                "project_id": "not-a-uuid",
            },
            {
                "resource_type": "trace",
                "resource_id": "not-a-uuid",
                "project_id": str(uuid.uuid4()),
            },
        ],
    )
    def test_list_malformed_uuids_return_400(self, auth_client, params):
        response = auth_client.get("/tracer/shared-links/", params)
        assert response.status_code == 400


