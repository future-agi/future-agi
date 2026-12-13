"""OME-1608: Startup preset must not touch paid Stripe subscriptions; self-hosted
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
