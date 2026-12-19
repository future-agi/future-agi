"""Regression tests for LedgerCredentialBinding auto-bind on newly provisioned and funded orgs."""

from __future__ import annotations

import uuid

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization
from ee.usage.models.billing_ledger import (
    LedgerCredentialBinding,
    LedgerServiceCredential,
)
from ee.usage.models.usage import (
    OrganizationSubscription,
    PlanChoices,
    SubscriptionTier,
)
from ee.usage.services import managed_credits, usage_ingest
from ee.usage.services.managed_credits import StripeMode, TopupPayment, TopupSource

ENTITLEMENT_URL = "/usage/v2/sandbox-entitlement/"


def _free_subscription(org: Organization) -> None:
    tier, _ = SubscriptionTier.objects.get_or_create(name="free")
    OrganizationSubscription.objects.create(
        organization=org,
        subscription_tier=tier,
        plan=PlanChoices.FREE,
        status="active",
    )


@pytest.mark.django_db
class TestSandboxEntitlementAutoBind:
    def test_newly_provisioned_org_is_auto_bound_to_platform_credential(self):
        credential, token = usage_ingest.create_service_credential(
            "omega-ee-hosted-sandbox",
            systems=["omega_ee"],
            products=["sandboxes"],
            bindings=[],
            auto_bind_orgs=True,
        )

        new_org = Organization.objects.create(name="Newly Provisioned Org")
        _free_subscription(new_org)

        assert (
            LedgerCredentialBinding.objects.filter(
                credential=credential,
                organization=new_org,
                workspace_id__isnull=True,
            ).count()
            == 1
        )

        client = APIClient()
        resp = client.get(
            f"{ENTITLEMENT_URL}?org_id={new_org.id}",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert resp.status_code == 200, resp.data
        assert resp.data["allowed"] is False
        assert resp.data["status"] == "depleted"

        managed_credits.grant(
            new_org,
            5_000_000,
            idempotency_key="auto-bind-grant-1",
            actor=None,
            note="initial credit",
            staff_authorized=True,
        )
        resp_funded = client.get(
            f"{ENTITLEMENT_URL}?org_id={new_org.id}",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert resp_funded.status_code == 200, resp_funded.data
        assert resp_funded.data["allowed"] is True
        assert resp_funded.data["status"] == "allowed"
        assert resp_funded.data["balance_cents"] == 500
        # Repeated funding must not duplicate the org-wide NULL-workspace binding.
        assert (
            LedgerCredentialBinding.objects.filter(
                credential=credential,
                organization=new_org,
                workspace_id__isnull=True,
            ).count()
            == 1
        )

    def test_preexisting_org_is_bound_idempotently_on_credit_grant(self):
        preexisting_org = Organization.objects.create(name="Preexisting Org")
        _free_subscription(preexisting_org)

        credential, token = usage_ingest.create_service_credential(
            "omega-ee-hosted-sandbox-post",
            systems=["omega_ee"],
            products=["sandboxes"],
            bindings=[],
            auto_bind_orgs=True,
        )

        client = APIClient()
        # Before funding, the pre-existing org is not yet bound -> 403 fail-closed.
        before = client.get(
            f"{ENTITLEMENT_URL}?org_id={preexisting_org.id}",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert before.status_code == 403

        managed_credits.grant(
            preexisting_org,
            10_000_000,
            idempotency_key="fund-existing-1",
            actor=None,
            note="promo funding",
            staff_authorized=True,
        )
        managed_credits.grant(
            preexisting_org,
            2_500_000,
            idempotency_key="fund-existing-2",
            actor=None,
            note="second grant",
            staff_authorized=True,
        )

        assert (
            LedgerCredentialBinding.objects.filter(
                credential=credential,
                organization=preexisting_org,
                workspace_id__isnull=True,
            ).count()
            == 1
        )
        after = client.get(
            f"{ENTITLEMENT_URL}?org_id={preexisting_org.id}",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert after.status_code == 200, after.data
        assert after.data["allowed"] is True
        assert after.data["balance_cents"] == 1250

    def test_preexisting_org_is_bound_idempotently_on_topup_fulfilment(self):
        preexisting_org = Organization.objects.create(name="Topup Funded Org")
        _free_subscription(preexisting_org)

        credential, token = usage_ingest.create_service_credential(
            "omega-ee-hosted-sandbox-topup",
            systems=["omega_ee"],
            products=["sandboxes"],
            bindings=[],
            auto_bind_orgs=True,
        )

        managed_credits.fulfil_topup(
            preexisting_org,
            payment=TopupPayment(
                source=TopupSource.PAYMENT_INTENT,
                object_id="pi_autobind_test_001",
                amount_micros=7_500_000,
                mode=StripeMode.TEST,
            ),
        )

        assert (
            LedgerCredentialBinding.objects.filter(
                credential=credential,
                organization=preexisting_org,
                workspace_id__isnull=True,
            ).count()
            == 1
        )
        client = APIClient()
        resp = client.get(
            f"{ENTITLEMENT_URL}?org_id={preexisting_org.id}",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert resp.status_code == 200, resp.data
        assert resp.data["allowed"] is True
        assert resp.data["balance_cents"] == 750

    def test_tenant_scoped_and_disabled_credentials_remain_fail_closed(self):
        scoped_org = Organization.objects.create(name="Scoped Org A")
        _, scoped_token = usage_ingest.create_service_credential(
            "tenant-scoped-cred",
            systems=["omega_ee"],
            products=["sandboxes"],
            bindings=[(scoped_org, None)],
            auto_bind_orgs=False,
        )
        disabled_cred, disabled_token = usage_ingest.create_service_credential(
            "disabled-platform-cred",
            systems=["omega_ee"],
            products=["sandboxes"],
            bindings=[],
            auto_bind_orgs=True,
        )
        disabled_cred.enabled = False
        disabled_cred.save(update_fields=["enabled"])

        other_org = Organization.objects.create(name="Unrelated Org B")
        managed_credits.grant(
            other_org,
            5_000_000,
            idempotency_key="other-org-grant",
            actor=None,
            note="funding",
            staff_authorized=True,
        )

        client = APIClient()
        # Tenant-scoped credential still refused for other org with 403 org_not_permitted.
        r_wrong_org = client.get(
            f"{ENTITLEMENT_URL}?org_id={other_org.id}",
            HTTP_AUTHORIZATION=f"Bearer {scoped_token}",
        )
        assert r_wrong_org.status_code == 403
        assert "org_not_permitted" in str(r_wrong_org.data)

        # Disabled auto_bind_orgs credential is never bound and returns 403.
        assert not LedgerCredentialBinding.objects.filter(
            credential=disabled_cred, organization=other_org
        ).exists()
        r_disabled = client.get(
            f"{ENTITLEMENT_URL}?org_id={other_org.id}",
            HTTP_AUTHORIZATION=f"Bearer {disabled_token}",
        )
        assert r_disabled.status_code == 403

        # Unknown token -> 401; nonexistent org on platform cred -> 403 org_not_permitted.
        r_invalid = client.get(
            f"{ENTITLEMENT_URL}?org_id={other_org.id}",
            HTTP_AUTHORIZATION="Bearer fa_ledger_unknown_token",
        )
        assert r_invalid.status_code == 401

        _, platform_token = usage_ingest.create_service_credential(
            "platform-check-missing",
            systems=["omega_ee"],
            products=["sandboxes"],
            bindings=[],
            auto_bind_orgs=True,
        )
        r_missing_org = client.get(
            f"{ENTITLEMENT_URL}?org_id={uuid.uuid4()}",
            HTTP_AUTHORIZATION=f"Bearer {platform_token}",
        )
        assert r_missing_org.status_code == 403
        assert "org_not_permitted" in str(r_missing_org.data)

    def test_ee_daemon_credential_refuses_auto_bind_orgs(self):
        with pytest.raises(ValueError, match="ee_daemon"):
            usage_ingest.create_service_credential(
                "bad-daemon-autobind",
                systems=["ee_daemon"],
                products=["sandboxes"],
                bindings=[],
                auto_bind_orgs=True,
            )

        # Defense in depth: even a direct DB row with ee_daemon is skipped.
        direct = LedgerServiceCredential.objects.create(
            name="direct-daemon",
            token_sha256="a" * 64,
            systems=["ee_daemon"],
            products=["sandboxes"],
            enabled=True,
            auto_bind_orgs=True,
        )
        org = Organization.objects.create(name="Daemon Guard Org")
        assert not LedgerCredentialBinding.objects.filter(
            credential=direct, organization=org
        ).exists()
