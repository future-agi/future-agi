"""Regression test verifying new organizations default to storing gateway logs."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agentcc.services.log_ingestion import _gateway_log_storage_mode


def test_new_org_without_policy_defaults_to_raw_050():
    org = SimpleNamespace(id="00000000-0000-0000-0000-000000000001")

    empty_qs = MagicMock()
    empty_qs.values_list.return_value.first.return_value = None
    empty_qs.only.return_value.first.return_value = None

    with (
        patch(
            "ee.usage.models.retention_policy.OrganizationRetentionPolicy.objects.filter",
            return_value=empty_qs,
        ),
        patch(
            "ee.usage.models.usage.PlanEntitlement.objects.filter",
            return_value=empty_qs,
        ),
        patch(
            "agentcc.models.org_config.AgentccOrgConfig.no_workspace_objects.filter",
            return_value=empty_qs,
        ),
    ):
        assert _gateway_log_storage_mode(org) == "raw_050"
