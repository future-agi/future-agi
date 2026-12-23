"""An organization that never chose a Gateway Log Storage mode stores nothing on
Cloud (stored logs are billed there), and keeps storing on a self-hosted
install, where storage is never billed. One that is older than the price of
stored logs keeps storing on Cloud too, and is not charged for it.
An explicit choice always wins, and a lookup error fails closed.
"""

import builtins
import importlib
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.db.migrations.recorder import MigrationRecorder

from accounts.models import Organization
from agentcc.models import AgentccRequestLog
from agentcc.services import log_ingestion
from agentcc.services.config_push import resolve_org_log_storage_mode
from agentcc.services.log_ingestion import (
    _default_log_storage_mode,
    _gateway_log_storage_mode,
    _ingest_org_logs,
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


@pytest.fixture
def older_org(monkeypatch):
    """An organization that existed before stored logs had a price."""
    org = Organization.objects.create(name="Synthetic Existing Org")
    monkeypatch.setattr(
        log_ingestion,
        "_stored_log_pricing_since",
        datetime.now(UTC) + timedelta(minutes=1),
    )
    return org


def _set_plan_mode(org, value):
    from ee.usage.models.usage import PlanEntitlement

    PlanEntitlement.all_objects.create(
        organization=org,
        feature="gateway_log_storage_mode",
        plan="custom",
        value_int=value,
    )


@pytest.mark.integration
@pytest.mark.django_db
@patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False)
@patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True)
@patch("ee.usage.services.emitter.emit")
class TestOrgFromBeforeStoredLogPricing:
    def test_it_keeps_storing_and_the_gateway_is_told_the_same(
        self, _emit, _is_cloud, _is_oss, older_org
    ):
        assert _gateway_log_storage_mode(older_org) == "raw_050"
        assert resolve_org_log_storage_mode(str(older_org.id)) == "raw_050"
        assert _ingest_org_logs(older_org, [_entry("req-older-1")]) == 1
        row = AgentccRequestLog.no_workspace_objects.get(organization=older_org)
        assert row.request_body == SYNTHETIC_BODY

    def test_its_stored_bytes_are_metered_only_once_it_chooses_a_mode(
        self, emit, _is_cloud, _is_oss, older_org
    ):
        def metered():
            return [call.args[0].event_type for call in emit.call_args_list]

        _ingest_org_logs(older_org, [_entry("req-older-free")])
        assert metered() == ["gateway_request"]

        emit.reset_mock()
        _set_plan_mode(older_org, 1)
        _ingest_org_logs(older_org, [_entry("req-older-paid")])
        assert metered() == ["gateway_request", "gateway_log_bytes"]

    def test_its_choice_to_turn_storage_off_wins(
        self, _emit, _is_cloud, _is_oss, older_org
    ):
        _set_plan_mode(older_org, 0)
        assert _gateway_log_storage_mode(older_org) == "off"
        assert resolve_org_log_storage_mode(str(older_org.id)) == "off"
        assert _ingest_org_logs(older_org, [_entry("req-older-off")]) == 0

    def test_the_date_is_when_the_pricing_migration_was_applied(
        self, _emit, _is_cloud, _is_oss, older_org, monkeypatch
    ):
        app, name = log_ingestion._STORED_LOG_PRICING_MIGRATION
        importlib.import_module(f"ee.usage.migrations.{name}")
        org = older_org
        applied = MigrationRecorder.Migration.objects.filter(app=app, name=name)
        assert applied.count() == 1

        monkeypatch.setattr(log_ingestion, "_stored_log_pricing_since", None)
        applied.update(applied=org.created_at - timedelta(days=1))
        assert _gateway_log_storage_mode(org) == "off"

        monkeypatch.setattr(log_ingestion, "_stored_log_pricing_since", None)
        applied.update(applied=org.created_at + timedelta(days=1))
        assert _gateway_log_storage_mode(org) == "raw_050"

        # Not applied yet: every organization is older than it.
        monkeypatch.setattr(log_ingestion, "_stored_log_pricing_since", None)
        applied.delete()
        assert _gateway_log_storage_mode(org) == "raw_050"
