"""Project deletion refuses projects linked to environment-owned agents."""

import uuid
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from model_hub.models.ai_model import AIModel
from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
from tracer.models.project import Project

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _make_project(organization, workspace, name: str) -> Project:
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _make_linked_agent(
    organization,
    workspace,
    project: Project,
    *,
    name: str,
    owner: str | None,
    deleted: bool = False,
) -> AgentDefinition:
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description=f"Description for {name}",
        organization=organization,
        workspace=workspace,
        production_project=project,
    )
    if owner is not None:
        version = agent.create_version("Initial", "First version", status="active")
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            hash=f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}",
            source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
            agent_payload={"definition_owner": owner},
        )
    if deleted:
        AgentDefinition._base_manager.filter(pk=agent.pk).update(
            deleted=True, deleted_at=timezone.now()
        )
        agent.refresh_from_db()
    return agent


def test_destroy_refuses_project_linked_by_environment_owned_agent(
    auth_client, organization, workspace
):
    project = _make_project(organization, workspace, "Env Linked Project")
    agent = _make_linked_agent(
        organization,
        workspace,
        project,
        name="Env Owned Agent",
        owner="environment",
    )

    with patch("tracer.services.project_deletion.publish_project_invalidation") as pub:
        response = auth_client.delete(f"/tracer/project/{project.id}/")

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "managed_by_environment"
    pub.assert_not_called()
    project.refresh_from_db()
    agent.refresh_from_db()
    assert project.deleted is False
    assert agent.production_project_id == project.id


def test_bulk_delete_refuses_project_linked_by_environment_owned_agent(
    auth_client, organization, workspace
):
    linked_project = _make_project(organization, workspace, "Env Linked Bulk")
    other_project = _make_project(organization, workspace, "Unlinked Sibling")
    agent = _make_linked_agent(
        organization,
        workspace,
        linked_project,
        name="Env Owned Bulk Agent",
        owner="environment",
    )

    with patch("tracer.services.project_deletion.publish_project_invalidation") as pub:
        response = auth_client.delete(
            "/tracer/project/",
            {
                "project_ids": [str(linked_project.id), str(other_project.id)],
                "project_type": "observe",
            },
            format="json",
        )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "managed_by_environment"
    pub.assert_not_called()
    linked_project.refresh_from_db()
    other_project.refresh_from_db()
    agent.refresh_from_db()
    assert linked_project.deleted is False
    assert other_project.deleted is False
    assert agent.production_project_id == linked_project.id


def test_destroy_allows_unlinked_connected_and_soft_deleted_env_agent_projects(
    auth_client, organization, workspace
):
    unlinked = _make_project(organization, workspace, "Plain Unlinked Project")
    connected_project = _make_project(organization, workspace, "Connected Project")
    connected_agent = _make_linked_agent(
        organization,
        workspace,
        connected_project,
        name="Connected Agent",
        owner="connected",
    )
    stale_env_project = _make_project(organization, workspace, "Deleted Env Project")
    _make_linked_agent(
        organization,
        workspace,
        stale_env_project,
        name="Deleted Env Agent",
        owner="environment",
        deleted=True,
    )

    with patch("tracer.services.project_deletion.publish_project_invalidation"):
        resp_unlinked = auth_client.delete(f"/tracer/project/{unlinked.id}/")
        resp_connected = auth_client.delete(f"/tracer/project/{connected_project.id}/")
        resp_stale = auth_client.delete(f"/tracer/project/{stale_env_project.id}/")

    assert resp_unlinked.status_code == status.HTTP_200_OK
    assert resp_connected.status_code == status.HTTP_200_OK
    assert resp_stale.status_code == status.HTTP_200_OK
    unlinked.refresh_from_db()
    connected_project.refresh_from_db()
    connected_agent.refresh_from_db()
    stale_env_project.refresh_from_db()
    assert unlinked.deleted is True
    assert connected_project.deleted is True
    assert connected_agent.production_project_id is None
    assert stale_env_project.deleted is True
