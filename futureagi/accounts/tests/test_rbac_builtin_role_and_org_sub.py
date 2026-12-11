"""Unit tests for built-in RBAC role gating, Security Pack CTAs, retention
data-type normalization, and additional-org subscription provisioning."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from accounts.views.rbac_views import _is_custom_role_assignment
from tfc.constants.levels import Level


def test_is_custom_role_assignment_allows_builtin_org_and_workspace_levels():
    assert _is_custom_role_assignment({"org_level": Level.ADMIN}) is False
    assert _is_custom_role_assignment({"org_level": Level.MEMBER}) is False
    assert _is_custom_role_assignment({"org_level": Level.VIEWER}) is False
    assert _is_custom_role_assignment({"ws_level": Level.WORKSPACE_ADMIN}) is False
    assert _is_custom_role_assignment({"ws_level": Level.WORKSPACE_MEMBER}) is False
    assert _is_custom_role_assignment({"ws_level": Level.WORKSPACE_VIEWER}) is False
    assert (
        _is_custom_role_assignment(
            {
                "workspace_access": [
                    {"workspace_id": "w1", "level": Level.WORKSPACE_MEMBER}
                ]
            }
        )
        is False
    )


def test_is_custom_role_assignment_flags_custom_roles():
    assert _is_custom_role_assignment({"custom_role_id": "role-123"}) is True
    assert _is_custom_role_assignment({}, {"role_id": "role-456"}) is True
    assert _is_custom_role_assignment({"org_level": 99}) is True
    assert _is_custom_role_assignment({"ws_level": 99}) is True
    assert (
        _is_custom_role_assignment(
            {"workspace_access": [{"workspace_id": "w1", "custom_role_id": "r1"}]}
        )
        is True
    )
    assert _is_custom_role_assignment({}, {"role": "Security Auditor"}) is True


def test_security_pack_upgrade_cta_targets_business():
    from ee.usage.services.entitlements import _find_upgrade_cta

    for feature in (
        "has_custom_roles",
        "custom_roles",
        "has_saml_sso",
        "has_audit_logs",
    ):
        cta = _find_upgrade_cta("org-1", feature)
        assert cta is not None
        assert cta.plan == "business"
        assert "Security Pack" in cta.text


def test_get_retention_days_normalizes_simulation_recordings_alias():
    from ee.usage.services.entitlements import Entitlements

    with patch.object(Entitlements, "get_limit", return_value=90) as mock_limit:
        days = Entitlements.get_retention_days("org-1", "simulation_recordings")
        assert days == 90
        mock_limit.assert_called_once_with("org-1", "retention_sim_recordings_days")


def test_create_organization_subscription_respects_skip_signup_credit():
    from ee.usage.utils import usage_entries

    org_with_skip = SimpleNamespace(id="org-extra", _skip_signup_credit=True)
    org_default = SimpleNamespace(id="org-primary")
    fake_tier = SimpleNamespace(wallet_refill_amount=5)

    with (
        patch.object(usage_entries, "OrganizationSubscription") as mock_sub_cls,
        patch.object(usage_entries, "SubscriptionTier") as mock_tier_cls,
    ):
        mock_sub_cls.objects.filter.return_value.first.return_value = None
        mock_tier_cls.objects.get_or_create.return_value = (fake_tier, False)
        mock_sub_cls.all_objects.update_or_create.return_value = (MagicMock(), True)

        usage_entries.create_organization_subscription_if_not_exists(org_with_skip)
        _, kwargs_skip = mock_sub_cls.all_objects.update_or_create.call_args
        assert kwargs_skip["defaults"]["wallet_balance"] == 0
        assert kwargs_skip["defaults"]["wallet_refill_amount"] == 5

        usage_entries.create_organization_subscription_if_not_exists(org_default)
        _, kwargs_default = mock_sub_cls.all_objects.update_or_create.call_args
        assert kwargs_default["defaults"]["wallet_balance"] == 5
