"""An organization that never chose a Gateway Log Storage mode stores nothing on
Cloud (stored logs are billed there), and keeps storing on a self-hosted
install, where storage is never billed and no screen can change the mode.
An explicit choice always wins, and a lookup error fails closed.
"""

import builtins
from unittest.mock import patch

import pytest

from accounts.models import Organization
from agentcc.models import AgentccRequestLog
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
