"""Tests for removal-scoped seat reactivation, config push metadata, and agent-fix launch guards."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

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
        retried_from=None,
        source_run=SimpleNamespace(deleted=False),
        organization_id="org-1",
        request={},
    )
    with (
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
                original, budget_credits=100, user=SimpleNamespace(id="user-1")
            )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "github_installation_not_connected"
    mock_blocker.assert_called_once()
    mock_usage.assert_not_called()
    mock_tree.assert_not_called()


def test_reactivate_filters_workspace_seats_by_removal_timestamp():
    """Member reactivation filters restored seats to those deactivated at removal_ts."""
    from accounts.views import rbac_views

    removal_ts = datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC)
    target_membership = SimpleNamespace(
        user_id="user-2",
        is_active=False,
        deleted=False,
        removed_at=removal_ts,
        created_at=removal_ts,
        updated_at=removal_ts,
        role="member",
        level=3,
        level_or_legacy=3,
        save=MagicMock(),
    )
    actor_membership = SimpleNamespace(
        user_id="admin-1",
        is_active=True,
        deleted=False,
        created_at=removal_ts,
        level_or_legacy=8,
    )
    lookup = MagicMock()
    lookup.filter.return_value.order_by.return_value.first.return_value = (
        target_membership
    )
    lookup.exists.return_value = False
    ws_qs = MagicMock()
    ws_qs.filter.return_value = ws_qs
    ws_qs.update.return_value = 1

    request = SimpleNamespace(
        validated_data={"user_id": "user-2"},
        user=SimpleNamespace(id="admin-1"),
    )
    org = SimpleNamespace(id="org-1")

    with (
        patch.object(rbac_views, "resolve_org", return_value=org),
        patch.object(rbac_views, "_revocable_workspace_ids", return_value=None),
        patch.object(
            rbac_views.OrganizationMembership.all_objects,
            "filter",
            return_value=lookup,
        ),
        patch.object(
            rbac_views.OrganizationMembership.all_objects,
            "select_for_update",
        ) as mock_org_lock,
        patch.object(
            rbac_views,
            "get_org_membership",
            return_value=actor_membership,
        ),
        patch.object(rbac_views.transaction, "atomic") as mock_atomic,
        patch.object(rbac_views.User.objects, "select_for_update") as mock_user_lock,
        patch.object(
            rbac_views.WorkspaceMembership._base_manager,
            "filter",
            return_value=ws_qs,
        ),
        patch.object(rbac_views, "log_audit"),
    ):
        mock_atomic.return_value.__enter__.return_value = None
        mock_atomic.return_value.__exit__.return_value = False
        mock_user_lock.return_value.filter.return_value.order_by.return_value = [
            SimpleNamespace(pk="admin-1", is_active=True),
        ]
        mock_org_lock.return_value.filter.return_value.order_by.return_value = [
            actor_membership,
            target_membership,
        ]

        view = rbac_views.MemberReactivateAPIView()
        resp = view.post.__wrapped__(view, request)

    assert resp.status_code == 200
    ws_qs.filter.assert_called_once_with(updated_at=removal_ts)
    ws_qs.update.assert_called_once()
