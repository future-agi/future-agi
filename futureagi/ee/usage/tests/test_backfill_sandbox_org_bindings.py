"""Tests for the idempotent backfill_sandbox_org_bindings management command."""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.models import Organization
from ee.usage.models.billing_ledger import (
    LedgerCredentialBinding,
    LedgerServiceCredential,
)
from ee.usage.services import managed_credits, usage_ingest


def _make_platform_cred(
    name: str = "omega-ee-hosted-sandbox",
) -> LedgerServiceCredential:
    cred, _ = usage_ingest.create_service_credential(
        name,
        systems=["omega_ee"],
        products=["sandboxes"],
        bindings=[],
    )
    if any(
        getattr(f, "name", None) == "auto_bind_orgs"
        for f in LedgerServiceCredential._meta.get_fields()
    ):
        cred.auto_bind_orgs = True
        cred.save(update_fields=["auto_bind_orgs"])
    return cred


def _fund_org(org: Organization, amount_micros: int = 5_000_000, key: str = "") -> None:
    managed_credits.grant(
        org,
        amount_micros,
        idempotency_key=key or f"backfill-test-grant-{org.id}",
        actor=None,
        note="backfill test funding",
        staff_authorized=True,
    )


@pytest.mark.django_db
class TestBackfillSandboxOrgBindings:
    def test_backfills_existing_funded_orgs_only_and_is_idempotent(self) -> None:
        funded_a = Organization.objects.create(name="Funded Org A")
        funded_b = Organization.objects.create(name="Funded Org B")
        unfunded = Organization.objects.create(name="Unfunded Org C")
        _fund_org(funded_a)
        _fund_org(funded_b)

        # Credential provisioned AFTER orgs were already funded.
        cred = _make_platform_cred("omega-ee-backfill-main")
        LedgerCredentialBinding.objects.filter(credential=cred).delete()

        # Dry run reports what would be created without writing to DB.
        dry_out = StringIO()
        call_command("backfill_sandbox_org_bindings", "--dry-run", stdout=dry_out)
        assert "would_create=2" in dry_out.getvalue()
        assert "created=0" in dry_out.getvalue()
        assert LedgerCredentialBinding.objects.filter(credential=cred).count() == 0

        # Real run with batch-size=1 binds both funded orgs and skips unfunded.
        out1 = StringIO()
        call_command(
            "backfill_sandbox_org_bindings",
            "--batch-size",
            "1",
            stdout=out1,
        )
        assert "created=2" in out1.getvalue()
        assert "skipped_existing=0" in out1.getvalue()

        for org in (funded_a, funded_b):
            assert (
                LedgerCredentialBinding.objects.filter(
                    credential=cred,
                    organization=org,
                    workspace_id__isnull=True,
                ).count()
                == 1
            )
        assert not LedgerCredentialBinding.objects.filter(
            credential=cred, organization=unfunded
        ).exists()

        # Re-running is strictly idempotent: 0 new rows, no duplicate NULL workspace_id rows.
        out2 = StringIO()
        call_command("backfill_sandbox_org_bindings", stdout=out2)
        assert "created=0" in out2.getvalue()
        assert "skipped_existing=2" in out2.getvalue()
        assert LedgerCredentialBinding.objects.filter(credential=cred).count() == 2

    def test_org_id_filter_limits_backfill_scope(self) -> None:
        funded_a = Organization.objects.create(name="Scoped Funded A")
        funded_b = Organization.objects.create(name="Scoped Funded B")
        _fund_org(funded_a)
        _fund_org(funded_b)

        cred = _make_platform_cred("omega-ee-backfill-scoped")
        LedgerCredentialBinding.objects.filter(credential=cred).delete()

        out = StringIO()
        call_command(
            "backfill_sandbox_org_bindings",
            "--org-id",
            str(funded_a.id),
            stdout=out,
        )
        assert "organizations=1" in out.getvalue()
        assert "created=1" in out.getvalue()
        assert LedgerCredentialBinding.objects.filter(
            credential=cred, organization=funded_a, workspace_id__isnull=True
        ).exists()
        assert not LedgerCredentialBinding.objects.filter(
            credential=cred, organization=funded_b
        ).exists()

    def test_skips_ee_daemon_and_disabled_credentials(self) -> None:
        funded = Organization.objects.create(name="Daemon Guard Funded Org")
        _fund_org(funded)

        daemon_cred, _ = usage_ingest.create_service_credential(
            "ee-daemon-should-skip",
            systems=["ee_daemon"],
            products=["sandboxes"],
            bindings=[],
        )
        disabled_cred = _make_platform_cred("disabled-platform-cred")
        disabled_cred.enabled = False
        disabled_cred.save(update_fields=["enabled"])

        out = StringIO()
        call_command(
            "backfill_sandbox_org_bindings",
            "--credential-name",
            daemon_cred.name,
            "--credential-name",
            disabled_cred.name,
            stdout=out,
        )
        assert "credentials=0" in out.getvalue()
        assert "skipped_ee_daemon=1" in out.getvalue()
        assert not LedgerCredentialBinding.objects.filter(
            credential=daemon_cred, organization=funded
        ).exists()
        assert not LedgerCredentialBinding.objects.filter(
            credential=disabled_cred, organization=funded
        ).exists()

    def test_rejects_invalid_arguments(self) -> None:
        with pytest.raises(CommandError, match="Invalid --org-id"):
            call_command("backfill_sandbox_org_bindings", "--org-id", "not-a-uuid")

        with pytest.raises(CommandError, match="--batch-size"):
            call_command("backfill_sandbox_org_bindings", "--batch-size", "0")
