"""Startup preset must not touch paid Stripe subscriptions; self-hosted
retention reads must not report unenforced windows as effective."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory

from accounts.models.organization import Organization
from accounts.models.user import User
from ee.usage.admin import OrganizationSubscriptionAdmin
from ee.usage.models.custom_billing import (
    OrganizationBillingContract,
    ScopedCreditGrant,
)
from ee.usage.models.retention_policy import OrganizationRetentionPolicy
from ee.usage.models.usage import (
    OrganizationSubscription,
    PlanChoices,
    SubscriptionTier,
    SubscriptionTierChoices,
)
from ee.usage.services import retention_policy as retention_svc
from ee.usage.services.scoped_credits import apply_startup_plan_preset

pytestmark = pytest.mark.django_db


def _paid_sub(org, *, plan=PlanChoices.PAYG, stripe_id="sub_paid_123"):
    tier, _ = SubscriptionTier.objects.get_or_create(
        name=SubscriptionTierChoices.FREE, defaults={"description": "Free"}
    )
    return OrganizationSubscription.objects.create(
        organization=org,
        subscription_tier=tier,
        plan=plan,
        stripe_subscription_id=stripe_id,
    )


def _admin_request():
    user = User.objects.create(
        email="fin-ops@futureagi.com", is_staff=True, is_superuser=True
    )
    req = RequestFactory().post("/admin/")
    req.user = user
    req.session = {}
    req._messages = FallbackStorage(req)
    return req


class TestStartupPresetPreservesPaidSubscription:
    @pytest.fixture(autouse=True)
    def _enable_cloud_scoped_credit_netting(self):
        with patch(
            "ee.usage.services.scoped_credits.scoped_credit_netting_available",
            return_value=True,
        ):
            yield

    def test_paid_stripe_sub_is_not_canceled_or_overwritten(self):
        org = Organization.objects.create(name="PaidCo")
        sub = _paid_sub(org)

        with patch("stripe.Subscription.modify") as modify:
            res = apply_startup_plan_preset(org)

        modify.assert_not_called()
        assert res["applied"] is False
        assert res["skipped_reason"] == "active_paid_stripe_subscription"
        assert res["active_stripe_subscription_id"] == "sub_paid_123"
        assert res["stripe_cancel_scheduled"] is False
        sub.refresh_from_db()
        assert sub.plan == PlanChoices.PAYG
        assert sub.stripe_subscription_id == "sub_paid_123"
        # No comped contract / credits were granted either.
        assert not OrganizationBillingContract.objects.filter(organization=org).exists()
        assert not ScopedCreditGrant.objects.filter(organization=org).exists()

    def test_fee_subscription_id_is_also_treated_as_paid(self):
        org = Organization.objects.create(name="FeeSubCo")
        sub = _paid_sub(org, plan=PlanChoices.CUSTOM, stripe_id="")
        sub.stripe_fee_subscription_id = "sub_fee_9"
        sub.save(update_fields=["stripe_fee_subscription_id"])

        res = apply_startup_plan_preset(org)

        assert res["applied"] is False
        assert res["active_stripe_subscription_id"] == "sub_fee_9"
        sub.refresh_from_db()
        assert sub.plan == PlanChoices.CUSTOM

    def test_org_without_stripe_sub_still_gets_startup_plan(self):
        org = Organization.objects.create(name="FreeCo")
        sub = _paid_sub(org, plan=PlanChoices.FREE, stripe_id="")

        with patch("stripe.Subscription.modify") as modify:
            res = apply_startup_plan_preset(org)

        modify.assert_not_called()
        assert res["applied"] is True
        assert res["contract"].plan_key == "startup"
        assert res["grant"].remaining_balance_usd > 0
        sub.refresh_from_db()
        assert sub.plan == PlanChoices.STARTUP

    def test_reapplying_to_comped_startup_org_is_allowed(self):
        org = Organization.objects.create(name="StartupCo")
        _paid_sub(org, plan=PlanChoices.STARTUP, stripe_id="sub_leftover")

        res = apply_startup_plan_preset(org)

        assert res["applied"] is True

    def test_admin_grant_action_skips_paid_org_and_warns(self):
        paid_org = Organization.objects.create(name="PaidAdminCo")
        free_org = Organization.objects.create(name="FreeAdminCo")
        paid_sub = _paid_sub(paid_org)
        free_sub = _paid_sub(free_org, plan=PlanChoices.FREE, stripe_id="")
        req = _admin_request()

        with patch("stripe.Subscription.modify") as modify:
            OrganizationSubscriptionAdmin(
                OrganizationSubscription, admin.site
            ).action_grant_startup_plan(
                req,
                OrganizationSubscription.objects.filter(
                    pk__in=[paid_sub.pk, free_sub.pk]
                ),
            )

        modify.assert_not_called()
        paid_sub.refresh_from_db()
        assert paid_sub.plan == PlanChoices.PAYG
        assert not OrganizationBillingContract.objects.filter(
            organization=paid_org
        ).exists()
        assert OrganizationBillingContract.objects.filter(
            organization=free_org
        ).exists()
        rendered = [str(m) for m in req._messages]
        assert any("Skipped organization(s)" in m for m in rendered)
        assert any("not canceled" in m for m in rendered)


class TestSelfHostedRetentionEffectiveDays:
    def _policy(self, org):
        return OrganizationRetentionPolicy.objects.create(
            organization=org, data_type="traces", retention_days=90
        )

    def test_self_hosted_without_deletion_worker_reports_none(self):
        org = Organization.objects.create(name="SelfHostedNoWorker")
        self._policy(org)
        with (
            patch.object(
                retention_svc,
                "_retention_deletion_worker_available",
                return_value=False,
            ),
            patch.object(
                retention_svc, "_resolve_plan_config_for_org_id", return_value=None
            ),
        ):
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "traces")
                is None
            )

    def test_self_hosted_with_deletion_worker_reports_stored_days(self):
        org = Organization.objects.create(name="SelfHostedWorker")
        self._policy(org)
        with (
            patch.object(
                retention_svc, "_retention_deletion_worker_available", return_value=True
            ),
            patch.object(
                retention_svc, "_resolve_plan_config_for_org_id", return_value=None
            ),
        ):
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "traces") == 90
            )

    def test_cloud_reports_stored_days_even_if_worker_probe_false(self):
        org = Organization.objects.create(name="CloudOrg")
        self._policy(org)
        with (
            patch.object(retention_svc.apps, "is_installed", return_value=True),
            patch.object(
                retention_svc,
                "_retention_deletion_worker_available",
                return_value=False,
            ),
            patch.object(
                retention_svc, "_resolve_plan_config_for_org_id", return_value=None
            ),
        ):
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "traces") == 90
            )


class TestStartupPresetCloudOnlyGuard:
    def test_refuses_startup_preset_when_cloud_billing_absent(self):
        org = Organization.objects.create(name="SelfHostStartupBlocked")
        sub = _paid_sub(org, plan=PlanChoices.FREE, stripe_id="")

        with patch(
            "ee.usage.services.scoped_credits.scoped_credit_netting_available",
            return_value=False,
        ):
            res = apply_startup_plan_preset(org)

        assert res["applied"] is False
        assert res["skipped_reason"] == "cloud_billing_unavailable"
        assert res["contract"] is None
        assert res["grant"] is None
        sub.refresh_from_db()
        assert sub.plan == PlanChoices.FREE
        assert not OrganizationBillingContract.objects.filter(organization=org).exists()
        assert not ScopedCreditGrant.objects.filter(organization=org).exists()

    def test_admin_hides_and_refuses_startup_grant_without_cloud_billing(self):
        from ee.usage.admin import OrganizationBillingContractAdmin

        org = Organization.objects.create(name="SelfHostAdminBlocked")
        sub = _paid_sub(org, plan=PlanChoices.FREE, stripe_id="")
        req = _admin_request()
        sub_admin = OrganizationSubscriptionAdmin(OrganizationSubscription, admin.site)
        contract_admin = OrganizationBillingContractAdmin(
            OrganizationBillingContract, admin.site
        )

        with patch(
            "ee.usage.services.scoped_credits.scoped_credit_netting_available",
            return_value=False,
        ):
            assert "action_grant_startup_plan" not in sub_admin.get_actions(req)
            assert "action_apply_startup_preset" not in contract_admin.get_actions(req)
            sub_admin.action_grant_startup_plan(
                req, OrganizationSubscription.objects.filter(pk=sub.pk)
            )

        assert not OrganizationBillingContract.objects.filter(organization=org).exists()
        rendered = [str(m) for m in req._messages]
        assert any("Cloud deployments" in m for m in rendered)


class TestContractRetentionEffectiveDaysFallback:
    def test_active_contract_retention_used_when_no_policy_row_exists(self):
        from datetime import date, timedelta

        from ee.usage.models.custom_billing import ContractStatusChoices

        org = Organization.objects.create(name="EnterpriseContractRetentionOrg")
        contract = OrganizationBillingContract.objects.create(
            organization=org,
            plan_key="enterprise",
            status=ContractStatusChoices.ACTIVE,
            contract_start_date=date.today() - timedelta(days=5),
            contract_end_date=date.today() + timedelta(days=360),
            observe_retention_days=180,
        )
        with patch.object(
            retention_svc, "_retention_deletion_worker_available", return_value=True
        ):
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "traces") == 180
            )
            # observe_retention_days applies only to traces, not non-trace streams
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "gateway_logs")
                is None
            )
            # Per-stream extra_limits.retention_days overrides non-trace streams cleanly
            contract.extra_limits = {"retention_days": {"gateway_logs": 180}}
            contract.save(update_fields=["extra_limits"])
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "gateway_logs")
                == 180
            )

            # Expired or paused contracts must not grant extended retention.
            contract.status = ContractStatusChoices.PAUSED
            contract.save(update_fields=["status"])
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "traces")
                is None
            )

            contract.status = ContractStatusChoices.ACTIVE
            contract.contract_end_date = date.today() - timedelta(days=1)
            contract.save(update_fields=["status", "contract_end_date"])
            assert (
                retention_svc.get_effective_retention_days(str(org.pk), "traces")
                is None
            )
