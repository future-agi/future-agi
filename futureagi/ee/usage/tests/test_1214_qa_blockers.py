"""Regression tests for 12-14 QA blockers & majors on future-agi#10222."""

from __future__ import annotations

import hashlib
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization, User, Workspace
from ee.usage.models.billing_ledger import (
    LedgerCredentialBinding,
    LedgerServiceCredential,
)
from ee.usage.models.managed_credits import ManagedCreditAccount
from ee.usage.models.usage import (
    OrganizationSubscription,
    PlanChoices,
    SubscriptionTier,
)
from ee.usage.services import metering
from simulate.models import SimulationRunPolicy
from simulate.services import harness_usage
from simulate.services.credit_cap_migration import (
    effective_dollar_cap,
    migrate_stored_simulate_credit_caps,
)


@pytest.mark.django_db
def test_blocker6_sandbox_entitlement_route_auth_bindings_and_balances():
    org = Organization.objects.create(name="Sandbox Ent Org")
    other_org = Organization.objects.create(name="Other Sandbox Org")
    tier, _ = SubscriptionTier.objects.get_or_create(name="free")
    OrganizationSubscription.objects.create(
        organization=org, subscription_tier=tier, plan=PlanChoices.FREE, status="active"
    )
    acct = ManagedCreditAccount.objects.create(
        organization=org,
        granted_total_micros=5_000_000,  # $5.00
        settled_spend_micros=0,
    )

    raw_bound = "fa_ledger_bound_sandbox_test_tok"
    cred_bound = LedgerServiceCredential.objects.create(
        name="sandbox-daemon",
        token_sha256=hashlib.sha256(raw_bound.encode()).hexdigest(),
        systems=["ee_daemon"],
        products=["sandboxes"],
        enabled=True,
    )
    LedgerCredentialBinding.objects.create(
        credential=cred_bound, organization=org, workspace_id=None
    )

    raw_unbound = "fa_ledger_unbound_sandbox_test_tok"
    LedgerServiceCredential.objects.create(
        name="unbound-daemon",
        token_sha256=hashlib.sha256(raw_unbound.encode()).hexdigest(),
        systems=["ee_daemon"],
        products=["sandboxes"],
        enabled=True,
    )

    client = APIClient()
    url = "/usage/v2/sandbox-entitlement/"

    # Missing auth -> 401
    assert client.get(f"{url}?org_id={org.id}").status_code == 401
    # Unbound token -> 403 fail-closed
    assert (
        client.get(
            f"{url}?org_id={org.id}", HTTP_AUTHORIZATION=f"Bearer {raw_unbound}"
        ).status_code
        == 403
    )
    # Bound token querying foreign org -> 403
    assert (
        client.get(
            f"{url}?org_id={other_org.id}", HTTP_AUTHORIZATION=f"Bearer {raw_bound}"
        ).status_code
        == 403
    )

    # Bound token querying funded org -> 200 allowed
    r_ok = client.get(
        f"{url}?org_id={org.id}", HTTP_AUTHORIZATION=f"Bearer {raw_bound}"
    )
    assert r_ok.status_code == 200, r_ok.data
    data = r_ok.data.get("result", r_ok.data)
    assert data["allowed"] is True
    assert data["can_run_sandboxes"] is True
    assert data["balance_cents"] == 500

    # Zero balance on free plan -> 200 depleted (allowed=False)
    acct.granted_total_micros = 0
    acct.save(update_fields=["granted_total_micros"])
    r_dep = client.get(
        f"{url}?org_id={org.id}", HTTP_AUTHORIZATION=f"Bearer {raw_bound}"
    )
    assert r_dep.status_code == 200
    dep = r_dep.data.get("result", r_dep.data)
    assert dep["allowed"] is False
    assert dep["status"] == "depleted"


@pytest.mark.django_db
def test_blocker1_simulate_credit_cap_auto_migration_and_fractional_cap():
    org = Organization.objects.create(name="Sim Cap Mig Org")
    user = User.objects.create(
        email="simcap-mig@example.com", name="Sim Cap Mig", organization=org
    )
    ws = Workspace.objects.create(organization=org, name="WS Cap", created_by=user)

    # Simulate a pre-upgrade legacy $0.01-unit row (credit_unit_migrated=False, 500 = $5.00)
    pol = SimulationRunPolicy.objects.create(
        organization=org,
        workspace=ws,
        max_run_credits=Decimal("500.00"),
        credit_unit_migrated=False,
    )

    # Mid-rollout read normalization MUST already enforce $5.00 (never 100x looser!)
    assert harness_usage.workspace_max_run_credits(ws.id) == Decimal("5.00")
    assert effective_dollar_cap(Decimal("50"), migrated=False) == Decimal("0.50")

    # Batched upgrade migration rescales stored rows in-place and marks migrated=True
    stats = migrate_stored_simulate_credit_caps()
    assert stats["policies"] >= 1
    pol.refresh_from_db()
    assert pol.max_run_credits == Decimal("5.00")
    assert pol.credit_unit_migrated is True

    # Re-running is strictly idempotent (never double-divides!)
    stats2 = migrate_stored_simulate_credit_caps()
    assert stats2["policies"] == 0
    pol.refresh_from_db()
    assert pol.max_run_credits == Decimal("5.00")

    # Fractional sub-$1 cap ($0.50) persists cleanly on DecimalField
    pol.max_run_credits = Decimal("0.50")
    pol.save(update_fields=["max_run_credits"])
    pol.refresh_from_db()
    assert pol.max_run_credits == Decimal("0.50")
    assert harness_usage.workspace_max_run_credits(ws.id) == Decimal("0.50")


def test_major_cloud_v2_allowed_does_not_fall_through_to_legacy_zero_cap():
    """When Cloud V2 admission explicitly allows, check_usage MUST return allowed
    even if legacy free_allowance is 0."""
    v2_ok = metering.CheckResult(allowed=True, current_usage=0, limit=-1)
    fake_cfg = SimpleNamespace(
        get_plan=lambda _p: SimpleNamespace(usage_caps="hard"),
        get_entitlement=lambda _feat, _plan: 0,
        resolve_event_mapping=lambda _ev: ("ai_credits", 1, "free_ai_credits"),
        get_call_type=lambda _ev: SimpleNamespace(dimension="ai_credits", per_call=1),
        api_call_types={
            "turing_flash_evaluator": SimpleNamespace(
                dimension="ai_credits", per_call=1
            )
        },
        dimensions={"ai_credits": SimpleNamespace(free_entitlement="free_ai_credits")},
    )
    with (
        patch("ee.usage.services.metering.BillingConfig.get", return_value=fake_cfg),
        patch("ee.usage.services.metering.get_cached_plan", return_value="free"),
        patch(
            "ee.usage.services.metering._get_cached_billing_status",
            return_value="active",
        ),
        patch("ee.usage.services.balance_cache.admission_refusal", return_value=None),
        patch(
            "ee.usage.services.metering._is_billing_suspended",
            return_value=False,
            create=True,
        ),
        patch(
            "ee.usage.services.metering.get_redis",
            return_value=SimpleNamespace(get=lambda _k: None),
        ),
        patch(
            "ee.usage.services.metering._check_cloud_v2_usage_admission",
            return_value=v2_ok,
        ),
        patch(
            "ee.usage.services.metering._kept_monthly_amounts",
            return_value={},
        ),
        patch(
            "ee.usage.services.metering._existing_free_allowances",
            return_value={},
        ),
    ):
        res = metering.check_usage(str(uuid4()), "turing_flash_evaluator", amount=1)
    assert res.allowed is True


def test_major_retention_admin_readonly_on_self_hosted():
    from django.contrib.admin.sites import AdminSite

    from ee.usage.admin import OrganizationRetentionPolicyAdmin
    from ee.usage.models.retention_policy import OrganizationRetentionPolicy

    adm = OrganizationRetentionPolicyAdmin(OrganizationRetentionPolicy, AdminSite())
    req = SimpleNamespace(user=SimpleNamespace(is_superuser=True, is_staff=True))
    with patch(
        "ee.usage.services.retention_policy._retention_deletion_worker_available",
        return_value=False,
    ):
        assert adm.has_add_permission(req) is False
        assert adm.has_change_permission(req) is False
        assert adm.has_delete_permission(req) is False
