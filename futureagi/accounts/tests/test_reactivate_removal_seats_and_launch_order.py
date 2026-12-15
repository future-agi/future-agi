"""Tests for removal-scoped seat reactivation, config push metadata, and agent-fix launch guards."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services.agent_fix_runs import continue_fix_run, retry_fix_run
from simulate.services.hosted_harness import HostedHarnessError


def test_config_push_build_payload_includes_version_and_pushed_at_meta():
    """Organization config payloads include meta.version and meta.pushed_at for ordered delivery."""
    from agentcc.services import config_push

    updated_at = datetime(2026, 12, 15, 2, 10, 0, tzinfo=UTC)
    cfg = SimpleNamespace(
        id="cfg-123",
        version=7,
        updated_at=updated_at,
        guardrails=None,
        routing=None,
        cache=None,
        rate_limiting=None,
        budgets=None,
        cost_tracking=None,
        ip_acl=None,
        alerting=None,
        privacy=None,
        tool_policy=None,
        mcp=None,
        a2a=None,
        audit=None,
        model_database=None,
        model_map=None,
    )
    with (
        patch.object(config_push, "_load_metadata_properties", return_value=[]),
        patch.object(config_push, "_load_guardrail_policies", return_value=[]),
        patch.object(config_push, "_transform_guardrails", return_value=None),
        patch.object(config_push, "_build_key_policies", return_value={}),
        patch.object(config_push, "_assemble_providers", return_value={}),
        patch.object(config_push, "_load_routing_policies", return_value=[]),
        patch.object(config_push, "apply_routing_policies", return_value=None),
        patch.object(config_push, "normalize_cache_config", return_value=None),
        patch.object(config_push, "_transform_budgets", return_value=None),
        patch.object(config_push, "_normalize_alerting", return_value=None),
        patch.object(config_push, "_privacy_payload", return_value=None),
    ):
        built = config_push._build_payload("org-1", cfg)

    assert built["meta"]["version"] == 7
    assert built["meta"]["config_id"] == "cfg-123"
    assert built["meta"]["pushed_at"] == updated_at.isoformat()


def test_retry_fix_run_refuses_disconnected_installation_before_usage_or_tree():
    """Retrying a failed fix run refuses a disconnected GitHub installation with 422."""
    blocker = HostedHarnessError(
        "github_installation_not_connected",
        "GitHub installation is not connected.",
        status_code=422,
    )
    failed = SimpleNamespace(
        state="failed",
        source_run=SimpleNamespace(deleted=False),
        organization_id="org-1",
        request={},
        retried_from=None,
    )
    with (
        # A retryable failed fix: the guards before the launch check pass.
        patch("simulate.services.agent_fix_runs._is_verify_change", return_value=False),
        patch("simulate.services.agent_fix_runs.is_recheck", return_value=False),
        patch("simulate.services.agent_fix_runs.is_retryable", return_value=True),
        patch(
            "simulate.services.agent_fix_runs.launch_blocker", return_value=blocker
        ) as mock_blocker,
        patch("simulate.services.agent_fix_runs.require_agent_fix_usage") as mock_usage,
        patch(
            "simulate.services.agent_fix_runs.require_tree_within_limits"
        ) as mock_tree,
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            retry_fix_run(failed, user=SimpleNamespace(id="user-1"))

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "github_installation_not_connected"
    mock_blocker.assert_called_once()
    mock_usage.assert_not_called()
    mock_tree.assert_not_called()


def test_continue_fix_run_refuses_disconnected_installation_before_usage_or_tree():
    """Continuing a fix run refuses a disconnected GitHub installation with 422."""
    blocker = HostedHarnessError(
        "github_installation_not_connected",
        "GitHub installation is not connected.",
        status_code=422,
    )
    original = SimpleNamespace(
        id="run-1",
        state="completed",
        source_run=SimpleNamespace(deleted=False),
        organization_id="org-1",
        request={},
        budget_credits=100,
    )
    with (
        # A continuable fix asked for more minutes: the argument checks pass.
        patch("simulate.services.agent_fix_runs.is_continuable", return_value=True),
        patch(
            "simulate.services.agent_fix_runs.launch_blocker", return_value=blocker
        ) as mock_blocker,
        patch("simulate.services.agent_fix_runs.require_agent_fix_usage") as mock_usage,
        patch(
            "simulate.services.agent_fix_runs.require_tree_within_limits"
        ) as mock_tree,
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            continue_fix_run(
                original, user=SimpleNamespace(id="user-1"), extra_minutes=1
            )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "github_installation_not_connected"
    mock_blocker.assert_called_once()
    mock_usage.assert_not_called()
    mock_tree.assert_not_called()


@pytest.mark.django_db
def test_reactivate_filters_workspace_seats_by_removal_timestamp(
    auth_client, organization, user
):
    """Member reactivation restores only the seats deactivated with the removal."""
    from datetime import timedelta

    from django.utils import timezone

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    member = User.objects.create_user(
        email="removed-member@example.invalid",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_row = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    seats = {}
    for name in ("removed-with-member", "removed-earlier"):
        space = Workspace.objects.create(
            name=name, organization=organization, created_by=user
        )
        seats[name] = WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=space,
            organization_membership=org_row,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
    removal_ts = timezone.now() - timedelta(hours=1)
    OrganizationMembership.all_objects.filter(pk=org_row.pk).update(
        is_active=False, updated_at=removal_ts
    )
    WorkspaceMembership._base_manager.filter(pk=seats["removed-with-member"].pk).update(
        is_active=False, updated_at=removal_ts
    )
    WorkspaceMembership._base_manager.filter(pk=seats["removed-earlier"].pk).update(
        is_active=False, updated_at=removal_ts - timedelta(days=1)
    )

    response = auth_client.post(
        "/accounts/organization/members/reactivate/",
        {"user_id": str(member.id)},
        format="json",
    )

    assert response.status_code == 200, response.content
    for seat in seats.values():
        seat.refresh_from_db()
    assert seats["removed-with-member"].is_active is True
    assert seats["removed-earlier"].is_active is False
