"""An organization that never chose a Gateway Log Storage mode stores nothing on
Cloud (stored logs are billed there), and keeps storing on a self-hosted
install, where storage is never billed and no screen can change the mode.
An explicit choice always wins, and a lookup error fails closed.
"""

import builtins
from decimal import Decimal
from unittest.mock import patch

import pytest

from accounts.models import Organization
from agentcc.models import AgentccRequestLog
from agentcc.services.config_push import resolve_org_log_storage_mode
from agentcc.services.log_ingestion import (
    _default_log_storage_mode,
    _gateway_log_storage_mode,
    _ingest_org_logs,
    _resolve_gateway_log_storage,
    _stores_without_a_choice,
)

SYNTHETIC_BODY = {"messages": [{"role": "user", "content": "synthetic-body-zdr"}]}


def _entry(request_id):
    return {
        "request_id": request_id,
        "model": "gpt-4o-mini",
        "provider": "openai",
        "status_code": 200,
        "request_body": SYNTHETIC_BODY,
        "response_body": {"choices": [{"message": {"content": "synthetic"}}]},
    }


def test_cloud_default_is_off():
    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        assert _default_log_storage_mode() == "off"


def test_self_hosted_default_keeps_storing():
    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False):
        assert _default_log_storage_mode() == "raw_050"


def test_open_app_without_ee_usage_keeps_storing():
    real_import = builtins.__import__

    def no_deployment(name, *args, **kwargs):
        if name == "ee.usage.deployment":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    with patch.object(builtins, "__import__", side_effect=no_deployment):
        assert _default_log_storage_mode() == "raw_050"


def test_detection_error_fails_closed():
    with patch(
        "ee.usage.deployment.DeploymentMode.is_cloud",
        side_effect=RuntimeError("settings unreadable"),
    ):
        assert _default_log_storage_mode() == "off"


@pytest.mark.integration
@pytest.mark.django_db
class TestOrgWithoutAChoice:
    def test_cloud_org_without_a_row_resolves_off(self):
        org = Organization.objects.create(name="Synthetic ZDR Default Org")
        with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
            assert _gateway_log_storage_mode(org) == "off"

    @pytest.mark.requires_ee
    @pytest.mark.parametrize("before", [True, False])
    def test_an_org_from_before_storage_had_a_price_goes_on(self, before):
        """It stored them without a choice. What it chooses still counts."""
        existing_companies = pytest.importorskip("ee.cloud.billing.existing_companies")
        from ee.usage.models.retention_policy import OrganizationRetentionPolicy
        from ee.usage.models.usage import PlanEntitlement
        from ee.usage.services.retention_policy import get_org_retention_summary

        org = Organization.objects.create(name="Synthetic Older Org")
        PlanEntitlement.objects.update_or_create(
            organization=org,
            feature=existing_companies.MARKER_FEATURE,
            plan=existing_companies.MARKER_PLAN,
            defaults={"value_bool": before},
        )
        mode = "raw_050" if before else "off"
        with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
            assert _gateway_log_storage_mode(org) == mode
            assert resolve_org_log_storage_mode(str(org.id)) == mode
            _ingest_org_logs(org, [_entry(f"req-older-{before}")])
            shown = get_org_retention_summary(org, stored_gb_map={"gateway_logs": 100})
            assert shown["gateway_log_storage_mode"] == mode
            assert Decimal(str(shown["gateway_log_storage"]["monthly_cost_usd"])) == 0

            assert (
                AgentccRequestLog.no_workspace_objects.filter(organization=org).count()
                == before
            )
            OrganizationRetentionPolicy.objects.create(
                organization=org,
                data_type="gateway_logs",
                retention_days=30,
                gateway_log_storage_mode="off",
            )
            assert _gateway_log_storage_mode(org) == "off"
            assert resolve_org_log_storage_mode(str(org.id)) == "off"

    @pytest.mark.requires_ee
    @pytest.mark.parametrize(
        "chosen", [None, "gateway config", "policy", "entitlement", "older name"]
    )
    def test_only_logs_that_it_chose_to_store_are_paid_storage(self, chosen):
        """Two requests are stored, and the mode is chosen between them."""
        existing_companies = pytest.importorskip("ee.cloud.billing.existing_companies")
        from agentcc.models import AgentccOrgConfig
        from ee.usage.models.retention_policy import OrganizationRetentionPolicy
        from ee.usage.models.usage import PlanEntitlement

        org = Organization.objects.create(name="Synthetic Paying Org")
        PlanEntitlement.objects.update_or_create(
            organization=org,
            feature=existing_companies.MARKER_FEATURE,
            plan=existing_companies.MARKER_PLAN,
            defaults={"value_bool": True},
        )
        reported = []
        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch("ee.usage.services.emitter.emit", side_effect=reported.append),
        ):
            _ingest_org_logs(org, [_entry(f"req-before-{chosen}")])
            if chosen == "gateway config":
                AgentccOrgConfig.no_workspace_objects.create(
                    organization=org,
                    version=1,
                    is_active=True,
                    privacy={"gateway_log_storage_mode": "raw_050"},
                )
            elif chosen == "policy":
                OrganizationRetentionPolicy.objects.create(
                    organization=org,
                    data_type="gateway_logs",
                    retention_days=30,
                    gateway_log_storage_mode="raw_050",
                )
            elif chosen:
                PlanEntitlement.objects.create(
                    organization=org,
                    feature="gateway_log_storage_mode"
                    if chosen == "entitlement"
                    else "gateway_log_storage_enabled",
                    plan="custom",
                    value_int=1 if chosen == "entitlement" else None,
                    value_bool=None if chosen == "entitlement" else True,
                )
            before = len([e for e in reported if e.event_type == "gateway_log_bytes"])
            _ingest_org_logs(org, [_entry(f"req-after-{chosen}")])

        stored = AgentccRequestLog.no_workspace_objects.filter(organization=org)
        assert stored.count() == 2
        paid = [e for e in reported if e.event_type == "gateway_log_bytes"]
        assert (before, len(paid)) == (0, 1 if chosen else 0)
        # The requests themselves are counted as before.
        assert len([e for e in reported if e.event_type == "gateway_request"]) == 2

    @pytest.mark.requires_ee
    def test_nothing_is_stored_when_that_cannot_be_read(self):
        pytest.importorskip("ee.cloud.billing.existing_companies")
        org = Organization.objects.create(name="Synthetic Unread Org")
        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch(
                "ee.cloud.billing.existing_companies.is_from_before",
                side_effect=RuntimeError,
            ),
        ):
            assert _gateway_log_storage_mode(org) == "off"

    def test_cloud_org_without_a_row_stores_no_payload(self):
        org = Organization.objects.create(name="Synthetic ZDR Ingest Org")
        with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
            _ingest_org_logs(org, [_entry("req-zdr-default-1")])
        assert not AgentccRequestLog.no_workspace_objects.filter(
            organization=org
        ).exists()

    def test_explicit_retention_row_still_wins_on_cloud(self):
        from ee.usage.models.retention_policy import OrganizationRetentionPolicy

        org = Organization.objects.create(name="Synthetic Explicit Store Org")
        OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type="gateway_logs",
            retention_days=30,
            gateway_log_storage_mode="raw_050",
        )
        with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
            assert _gateway_log_storage_mode(org) == "raw_050"


def test_stores_without_a_choice_fails_closed_on_lookup_error():
    org = Organization(name="Synthetic Paying V2 Org")
    with patch(
        "agentcc.services.log_ingestion._resolve_gateway_log_storage",
        side_effect=RuntimeError("db unreachable"),
    ):
        assert _stores_without_a_choice(org) is False


@pytest.mark.integration
@pytest.mark.django_db
def test_explicit_storage_bills_even_when_legacy_lookup_fails_and_resolves_once():
    from ee.usage.models.retention_policy import OrganizationRetentionPolicy

    org = Organization.objects.create(name="Synthetic Explicit Cloud Org")
    OrganizationRetentionPolicy.objects.create(
        organization=org,
        data_type="gateway_logs",
        retention_days=30,
        gateway_log_storage_mode="raw_050",
    )
    reported = []
    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch(
            "tfc.ee_gating.org_stores_logs_as_before",
            side_effect=RuntimeError("legacy lookup failed"),
        ),
        patch("ee.usage.services.emitter.emit", side_effect=reported.append),
        patch(
            "agentcc.services.log_ingestion._resolve_gateway_log_storage",
            wraps=_resolve_gateway_log_storage,
        ) as resolve_spy,
    ):
        _ingest_org_logs(org, [_entry("req-explicit-cloud-billing-1")])

    assert resolve_spy.call_count == 1
    assert any(event.event_type == "gateway_log_bytes" for event in reported)
