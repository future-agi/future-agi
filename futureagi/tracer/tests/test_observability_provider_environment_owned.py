"""Observability provider writes align with environment-owned agent rules."""

from unittest.mock import patch

import pytest
from django.db import connection
from rest_framework.test import APIClient

from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
from tracer.models import Project
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import ProjectSourceChoices

pytestmark = [pytest.mark.django_db, pytest.mark.api]

PROVIDERS_URL = "/tracer/observability-providers/"


def _make_env_agent(organization, workspace, user, *, deleted: bool = False):
    project = Project.objects.create(
        name=f"env-proj-{deleted}",
        organization=organization,
        workspace=workspace,
        created_by=user,
        project_type="observe",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    provider = ObservabilityProvider.objects.create(
        provider=ProviderChoices.VAPI.value,
        project=project,
        organization=organization,
        workspace=workspace,
        enabled=True,
    )
    agent = AgentDefinition.no_workspace_objects.create(
        name=f"env-agent-{deleted}",
        organization=organization,
        workspace=workspace,
        production_project=project,
        observability_provider=provider,
        deleted=deleted,
    )
    HarnessAgentVersionRuntime._base_manager.create(
        agent_definition=agent,
        agent_payload={"definition_owner": "environment"},
    )
    return project, provider, agent


def test_post_refuses_second_poller_for_environment_owned_project(
    auth_client: APIClient, organization, workspace, user
) -> None:
    project, _provider, _agent = _make_env_agent(organization, workspace, user)
    before = ObservabilityProvider.objects.filter(project=project).count()
    with patch(
        "tracer.views.observability_provider.collector_grants_enabled",
        return_value=True,
    ):
        resp = auth_client.post(
            PROVIDERS_URL,
            {
                "provider": ProviderChoices.VAPI.value,
                "project_name": project.name,
                "enabled": True,
            },
            format="json",
        )
    assert resp.status_code == 409, resp.json()
    assert resp.json()["code"] == "managed_by_environment"
    assert ObservabilityProvider.objects.filter(project=project).count() == before


def test_patch_and_delete_lock_agent_row_and_refuse_environment_owned_poller(
    auth_client: APIClient, organization, workspace, user
) -> None:
    _project, provider, _agent = _make_env_agent(organization, workspace, user)
    seen_sql: list[str] = []

    def record_sql(execute, sql, params, many, context):
        seen_sql.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record_sql):
        patch_resp = auth_client.patch(
            f"{PROVIDERS_URL}{provider.id}/",
            {"enabled": False},
            format="json",
        )
        delete_resp = auth_client.delete(f"{PROVIDERS_URL}{provider.id}/")

    assert patch_resp.status_code == 409, patch_resp.json()
    assert patch_resp.json()["code"] == "managed_by_environment"
    assert delete_resp.status_code == 409, delete_resp.json()
    assert delete_resp.json()["code"] == "managed_by_environment"
    assert any("FOR NO KEY UPDATE" in sql for sql in seen_sql)


def test_deleted_environment_owned_agent_does_not_block_provider_writes(
    auth_client: APIClient, organization, workspace, user
) -> None:
    project, provider, _agent = _make_env_agent(
        organization, workspace, user, deleted=True
    )
    with patch(
        "tracer.views.observability_provider.collector_grants_enabled",
        return_value=True,
    ):
        post_resp = auth_client.post(
            PROVIDERS_URL,
            {
                "provider": ProviderChoices.VAPI.value,
                "project_name": project.name,
                "enabled": True,
            },
            format="json",
        )
    assert post_resp.status_code == 200, post_resp.json()

    patch_resp = auth_client.patch(
        f"{PROVIDERS_URL}{provider.id}/",
        {"enabled": False},
        format="json",
    )
    assert patch_resp.status_code == 200, patch_resp.json()

    delete_resp = auth_client.delete(f"{PROVIDERS_URL}{provider.id}/")
    assert delete_resp.status_code == 200, delete_resp.json()
