"""Tests for recording AgentVersion.activated_at across activation paths."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from django.db import transaction

from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.harness_agent_versions import (
    make_production,
    mirror_default_status,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.services.voice_binding import lock_source
from simulate.services.voice_binding_writer import plan_write

pytestmark = pytest.mark.django_db


def _voice_agent(organization, workspace, *, name="Voice Agent", provider="retell"):
    return AgentDefinition.objects.create(
        agent_name=name,
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="Voice agent for activation timestamp tests",
        organization=organization,
        workspace=workspace,
        provider=provider,
        assistant_id="assistant-1",
    )


def test_creating_active_version_sets_activated_at(organization, workspace):
    t0 = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
    agent = _voice_agent(organization, workspace)
    with patch("simulate.models.agent_version.timezone.now", return_value=t0):
        version = agent.create_version(
            description="v1",
            commit_message="v1",
            status=AgentVersion.StatusChoices.ACTIVE,
        )

    version.refresh_from_db()
    assert version.status == AgentVersion.StatusChoices.ACTIVE
    assert version.activated_at == t0


@pytest.mark.parametrize(
    "status",
    [
        AgentVersion.StatusChoices.DRAFT,
        AgentVersion.StatusChoices.ARCHIVED,
        AgentVersion.StatusChoices.DEPRECATED,
    ],
)
def test_non_active_version_leaves_activated_at_unset(organization, workspace, status):
    agent = _voice_agent(organization, workspace)
    version = agent.create_version(
        description="non-active",
        commit_message="non-active",
        status=status,
    )

    version.refresh_from_db()
    assert version.status == status
    assert version.activated_at is None


def test_activate_distinguishes_prior_production_from_archived_draft(
    organization, workspace
):
    t1 = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 23, 13, 0, 0, tzinfo=UTC)
    agent = _voice_agent(organization, workspace)

    with patch("simulate.models.agent_version.timezone.now", return_value=t1):
        v1 = agent.create_version(
            description="v1",
            commit_message="v1",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
    v2_draft = agent.create_version(
        description="v2 draft",
        commit_message="v2 draft",
        status=AgentVersion.StatusChoices.DRAFT,
    )
    v3 = agent.create_version(
        description="v3",
        commit_message="v3",
        status=AgentVersion.StatusChoices.DRAFT,
    )

    with patch("simulate.models.agent_version.timezone.now", return_value=t3):
        v3.activate(organization_id=organization.id, workspace=workspace)

    v1.refresh_from_db()
    v2_draft.refresh_from_db()
    v3.refresh_from_db()

    assert v1.status == AgentVersion.StatusChoices.ARCHIVED
    assert v1.activated_at == t1
    assert v2_draft.status == AgentVersion.StatusChoices.ARCHIVED
    assert v2_draft.activated_at is None
    assert v3.status == AgentVersion.StatusChoices.ACTIVE
    assert v3.activated_at == t3


def test_reactivate_preserves_first_activated_at_even_from_stale_instance(
    organization, workspace
):
    t1 = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 23, 13, 0, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 23, 14, 0, 0, tzinfo=UTC)
    agent = _voice_agent(organization, workspace)

    with patch("simulate.models.agent_version.timezone.now", return_value=t1):
        v1 = agent.create_version(
            description="v1",
            commit_message="v1",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
    v2 = agent.create_version(
        description="v2",
        commit_message="v2",
        status=AgentVersion.StatusChoices.DRAFT,
    )
    with patch("simulate.models.agent_version.timezone.now", return_value=t2):
        v2.activate(organization_id=organization.id, workspace=workspace)

    # Simulate a caller holding a stale instance whose in-memory activated_at is None.
    v1.activated_at = None
    with patch("simulate.models.agent_version.timezone.now", return_value=t3):
        v1.activate(organization_id=organization.id, workspace=workspace)

    v1.refresh_from_db()
    assert v1.status == AgentVersion.StatusChoices.ACTIVE
    assert v1.activated_at == t1


def test_unrelated_partial_save_does_not_backfill_null_activated_at(
    organization, workspace
):
    agent = _voice_agent(organization, workspace)
    version = agent.create_version(
        description="legacy active",
        commit_message="legacy active",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    AgentVersion._base_manager.filter(pk=version.pk).update(activated_at=None)
    version.refresh_from_db()
    assert version.activated_at is None

    snapshot = dict(version.configuration_snapshot or {})
    snapshot["description"] = "updated snapshot"
    version.configuration_snapshot = snapshot
    version.save(update_fields=["configuration_snapshot", "updated_at"])

    version.refresh_from_db()
    assert version.activated_at is None


def test_activate_rejects_mismatched_org_or_workspace_without_stamping(
    organization, workspace, user
):
    agent = _voice_agent(organization, workspace)
    draft = agent.create_version(
        description="draft",
        commit_message="draft",
        status=AgentVersion.StatusChoices.DRAFT,
    )
    other_workspace = Workspace.objects.create(
        name="Other Workspace", organization=organization, created_by=user
    )

    with pytest.raises(AgentVersion.DoesNotExist):
        draft.activate(organization_id=uuid.uuid4(), workspace=workspace)
    with pytest.raises(AgentVersion.DoesNotExist):
        draft.activate(organization_id=organization.id, workspace=other_workspace)

    draft.refresh_from_db()
    assert draft.status == AgentVersion.StatusChoices.DRAFT
    assert draft.activated_at is None


def test_voice_binding_successor_sets_activated_at(organization, workspace, settings):
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True
    t1 = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 23, 13, 0, 0, tzinfo=UTC)
    agent = _voice_agent(organization, workspace, provider="vapi")
    with patch("simulate.models.agent_version.timezone.now", return_value=t1):
        v1 = agent.create_version(
            description="v1",
            commit_message="v1",
            status=AgentVersion.StatusChoices.ACTIVE,
        )
    ProviderCredentials.objects.create(
        agent_version=v1,
        provider_type=ProviderCredentials.ProviderType.VAPI,
        api_key="old-vapi-key",
        assistant_id="assistant-1",
    )
    agent.edit_base_id = v1.pk

    data = ProviderCredentialsInput.from_request(
        {
            "provider": "retell",
            "assistant_id": "retell-assistant-2",
            "api_key": "new-retell-key",
        },
        {"provider", "assistant_id", "api_key"},
        "vapi",
    )
    with (
        transaction.atomic(),
        patch("simulate.models.agent_version.timezone.now", return_value=t2),
    ):
        plan = plan_write(lock_source(agent, v1), data)
        assert plan.successor is not None
        successor = plan.apply(v1)

    successor.refresh_from_db()
    assert successor.pk != v1.pk
    assert successor.status == AgentVersion.StatusChoices.ACTIVE
    assert successor.activated_at == t2


def test_make_production_sets_and_preserves_activated_at(organization, workspace):
    t1 = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 23, 13, 0, 0, tzinfo=UTC)
    agent = _voice_agent(organization, workspace)
    v1 = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.DRAFT,
    )
    never_active_draft = agent.create_version(
        description="v2",
        commit_message="v2",
        status=AgentVersion.StatusChoices.DRAFT,
    )

    with patch(
        "simulate.services.harness_agent_versions.timezone.now", return_value=t1
    ):
        assert make_production(v1) == "promoted"

    v1.refresh_from_db()
    never_active_draft.refresh_from_db()
    assert v1.status == AgentVersion.StatusChoices.ACTIVE
    assert v1.activated_at == t1
    assert never_active_draft.activated_at is None

    with patch(
        "simulate.services.harness_agent_versions.timezone.now", return_value=t2
    ):
        assert make_production(v1) == "promoted"

    v1.refresh_from_db()
    assert v1.activated_at == t1


def test_mirror_default_status_sets_and_preserves_activated_at(organization, workspace):
    t1 = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 23, 13, 0, 0, tzinfo=UTC)
    agent = _voice_agent(organization, workspace)
    v1 = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.DRAFT,
    )
    HarnessAgentVersionRuntime.objects.create(
        agent_version=v1,
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + "1" * 64,
        source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
        agent_payload={"definition_owner": "environment"},
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    )

    with patch(
        "simulate.services.harness_agent_versions.timezone.now", return_value=t1
    ):
        mirror_default_status(v1)

    v1.refresh_from_db()
    assert v1.status == AgentVersion.StatusChoices.ACTIVE
    assert v1.activated_at == t1

    with patch(
        "simulate.services.harness_agent_versions.timezone.now", return_value=t2
    ):
        mirror_default_status(v1)

    v1.refresh_from_db()
    assert v1.activated_at == t1
