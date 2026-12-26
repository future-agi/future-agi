"""Tests for disabling ObservabilityProvider on project soft-delete."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Workspace
from model_hub.models.ai_model import AIModel
from tfc.middleware.workspace_context import set_workspace_context
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project
from tracer.services.project_deletion import soft_delete_projects
from tracer.utils import observability_provider as provider_utils

pytestmark = pytest.mark.django_db


def test_soft_delete_projects_disables_observability_provider(
    user, organization, workspace
):
    project_a = Project.no_workspace_objects.create(
        name="Voice delete A",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    project_b = Project.no_workspace_objects.create(
        name="Voice live B",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_ws = Workspace.objects.create(
        name="Other WS",
        organization=organization,
    )
    prov_same_ws = ObservabilityProvider.no_workspace_objects.create(
        project=project_a,
        organization=organization,
        workspace=workspace,
        provider=ProviderChoices.VAPI,
        enabled=True,
    )
    prov_other_ws = ObservabilityProvider.no_workspace_objects.create(
        project=project_a,
        organization=organization,
        workspace=other_ws,
        provider=ProviderChoices.BLAND,
        enabled=True,
    )
    prov_live = ObservabilityProvider.no_workspace_objects.create(
        project=project_b,
        organization=organization,
        workspace=workspace,
        provider=ProviderChoices.VAPI,
        enabled=True,
    )

    set_workspace_context(workspace=workspace, organization=organization, user=user)
    soft_delete_projects(Project.objects.filter(pk=project_a.pk), "observe")

    prov_same_ws.refresh_from_db()
    prov_other_ws.refresh_from_db()
    prov_live.refresh_from_db()
    assert prov_same_ws.enabled is False
    assert prov_same_ws.deleted is False
    assert prov_other_ws.enabled is False
    assert prov_other_ws.deleted is False
    assert prov_live.enabled is True


def test_scheduled_and_manual_fetch_skip_providers_on_deleted_projects(
    organization, workspace
):
    live_project = Project.no_workspace_objects.create(
        name="Live poll project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    deleted_project = Project.no_workspace_objects.create(
        name="Deleted poll project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    live_prov = ObservabilityProvider.no_workspace_objects.create(
        project=live_project,
        organization=organization,
        workspace=workspace,
        provider=ProviderChoices.VAPI,
        enabled=True,
    )
    dead_prov = ObservabilityProvider.no_workspace_objects.create(
        project=deleted_project,
        organization=organization,
        workspace=workspace,
        provider=ProviderChoices.VAPI,
        enabled=True,
    )
    Project.all_objects.filter(pk=deleted_project.pk).update(
        deleted=True, deleted_at=timezone.now()
    )

    polled: list[str] = []
    with (
        patch(
            "tracer.services.collector_ingest.provider_import_poll_enabled",
            return_value=True,
        ),
        patch.object(
            provider_utils,
            "fetch_logs_for_provider",
            side_effect=lambda pid, **_kw: polled.append(str(pid)),
        ),
    ):
        provider_utils.fetch_observability_logs._original_func()

    assert str(live_prov.id) in polled
    assert str(dead_prov.id) not in polled

    now = timezone.now()
    with (
        patch(
            "tracer.services.collector_ingest.provider_import_poll_enabled",
            return_value=True,
        ),
        patch.object(provider_utils, "_poll_other_provider") as mock_poll,
    ):
        outcome = provider_utils.fetch_logs_for_provider(
            dead_prov.id,
            scheduled=False,
            start_time=now - timedelta(minutes=10),
            end_time=now,
        )
    assert outcome is None
    mock_poll.assert_not_called()
