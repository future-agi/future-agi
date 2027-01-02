"""Unit tests for built-in RBAC role gating, Security Pack CTAs, retention
data-type normalization, and additional-org subscription provisioning."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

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

    with (
        patch.object(Entitlements, "get_limit", return_value=90) as mock_limit,
        patch(
            "ee.usage.services.retention_policy.contract_retention_days",
            return_value=0,
        ),
    ):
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


def test_create_additional_org_sets_skip_signup_credit_and_enforces_cap_and_rate_limit(
    settings,
):
    """Anti-farming guard: additional org skips signup credit and enforces per-user cap & hourly rate limit."""
    from contextlib import nullcontext

    from accounts.views import organization_views

    settings.MAX_ORGANIZATIONS_PER_USER = 5
    settings.ORG_CREATE_RATE_LIMIT_PER_HOUR = 2

    view = organization_views.CreateAdditionalOrganizationView()
    user = SimpleNamespace(
        pk="user-1",
        id="user-1",
        is_superuser=False,
        organization_id="existing-org",
    )

    def _make_req(name="Second Org"):
        return SimpleNamespace(
            user=user,
            validated_data={"name": name, "display_name": name},
            auth=None,
        )

    # 1. Rate-limit hit -> 429
    with (
        patch.object(
            organization_views, "credential_organization_id", return_value=None
        ),
        patch.object(organization_views.cache, "get", return_value=2),
    ):
        resp = view.post.__wrapped__(view, _make_req())
        assert resp.status_code == 429

    # 2. Per-user org cap hit -> 403
    with (
        patch.object(
            organization_views, "credential_organization_id", return_value=None
        ),
        patch.object(organization_views.cache, "get", return_value=0),
        patch.object(
            organization_views.transaction, "atomic", return_value=nullcontext()
        ),
        patch.object(
            organization_views.OrganizationMembership.no_workspace_objects,
            "filter",
        ) as mock_filter,
    ):
        mock_filter.return_value.count.return_value = 5
        resp = view.post.__wrapped__(view, _make_req())
        assert resp.status_code == 403

    # 3. Normal creation -> _skip_signup_credit=True passed into _provision_default_subscription
    captured_orgs = []

    def _fake_provision(org):
        captured_orgs.append(org)

    fake_ws = SimpleNamespace(
        id="ws-2",
        name="Default Workspace",
        display_name="Default Workspace",
        is_default=True,
    )

    with (
        patch.object(
            organization_views, "credential_organization_id", return_value=None
        ),
        patch.object(organization_views.cache, "get", return_value=0),
        patch.object(organization_views.cache, "add", return_value=True),
        patch.object(
            organization_views.transaction, "atomic", return_value=nullcontext()
        ),
        patch.object(
            organization_views.OrganizationMembership.no_workspace_objects,
            "filter",
        ) as mock_filter,
        patch.object(
            organization_views.OrganizationMembership.no_workspace_objects,
            "create",
            return_value=MagicMock(),
        ),
        patch.object(organization_views.Organization, "save", autospec=True),
        patch.object(
            organization_views.Workspace.objects, "create", return_value=fake_ws
        ),
        patch.object(organization_views, "create_workspace_membership"),
        patch.object(organization_views.OrgApiKey.no_workspace_objects, "create"),
        patch.object(
            organization_views,
            "_provision_default_subscription",
            side_effect=_fake_provision,
        ),
        patch.object(organization_views, "_seed_selfhost_mcp_default"),
    ):
        mock_filter.return_value.count.return_value = 1
        resp = view.post.__wrapped__(view, _make_req("Second Org"))
        assert resp.status_code == 201
        assert len(captured_orgs) == 1
        assert getattr(captured_orgs[0], "_skip_signup_credit", False) is True
        assert getattr(captured_orgs[0], "_created_by_user_id", None) == "user-1"


@pytest.mark.django_db
def test_create_additional_org_provisions_real_subscription_in_db():
    """Real ORM test: creating an additional org provisions an OrganizationSubscription
    row without mocking _provision_default_subscription and sets _skip_signup_credit."""
    from rest_framework.test import APIRequestFactory, force_authenticate

    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.views.organization_views import CreateAdditionalOrganizationView
    from ee.usage.models.usage import OrganizationSubscription
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    primary_org = Organization.objects.create(name="Primary Org Real DB")
    user = User.objects.create(
        email="multi-org-owner@example.com",
        organization=primary_org,
        organization_role=OrganizationRoles.OWNER.value,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=primary_org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )

    factory = APIRequestFactory()
    request = factory.post(
        "/accounts/organizations/new/",
        {"name": "Second Real DB Org", "display_name": "Second Real DB Org"},
        format="json",
    )
    force_authenticate(request, user=user)

    response = CreateAdditionalOrganizationView.as_view()(request)
    assert response.status_code == 201
    new_org_id = response.data["result"]["organization"]["id"]
    sub = OrganizationSubscription.objects.filter(organization_id=new_org_id).first()
    assert sub is not None
