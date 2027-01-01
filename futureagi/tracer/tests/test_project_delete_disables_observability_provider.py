"""Deleting an Observe project ends the voice-provider import into it. Calls are
stored by project name, so a poll that still ran would create the project again."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from simulate.models.agent_definition import AgentDefinition
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project
from tracer.services.project_deletion import soft_delete_projects

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _project(organization, workspace, name: str) -> Project:
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _provider(project: Project, *, workspace=None, provider=ProviderChoices.VAPI):
    return ObservabilityProvider.no_workspace_objects.create(
        project=project,
        organization=project.organization,
        workspace=workspace or project.workspace,
        provider=provider,
        enabled=True,
    )


def _delete(project: Project) -> None:
    with patch("tracer.services.project_deletion.publish_project_invalidation"):
        soft_delete_projects(
            Project.no_workspace_objects.filter(pk=project.pk), "observe"
        )


def test_deleting_a_project_switches_off_only_its_own_providers(
    organization, workspace
):
    deleted = _project(organization, workspace, "Voice deleted")
    live = _project(organization, workspace, "Voice live")
    other_workspace = Workspace.objects.create(
        name="Other workspace", organization=organization
    )
    own = _provider(deleted)
    # The deletion covers every provider of the project, not only the ones the
    # current workspace shows.
    elsewhere = _provider(
        deleted, workspace=other_workspace, provider=ProviderChoices.BLAND
    )
    untouched = _provider(live)

    _delete(deleted)

    for row in (own, elsewhere, untouched):
        row.refresh_from_db()
    assert (own.enabled, own.deleted) == (False, False)
    assert (elsewhere.enabled, elsewhere.deleted) == (False, False)
    assert untouched.enabled is True


def test_deletion_locks_project_then_agent_then_provider(organization, workspace):
    # The switch and the agent-link paths take the rows in this order too; any
    # other order here could deadlock with them.
    project = _project(organization, workspace, "Voice lock order")
    _provider(project)

    with CaptureQueriesContext(connection) as captured:
        _delete(project)

    statements = [query["sql"] for query in captured.captured_queries]
    quote = connection.ops.quote_name

    def first(*texts: str) -> int:
        return next(
            i for i, sql in enumerate(statements) if all(text in sql for text in texts)
        )

    project_at = first(f"FROM {quote(Project._meta.db_table)}", "FOR NO KEY UPDATE")
    agent_at = first(f"UPDATE {quote(AgentDefinition._meta.db_table)} SET")
    provider_at = first(f"UPDATE {quote(ObservabilityProvider._meta.db_table)} SET")
    assert project_at < agent_at < provider_at
