"""The retention settings show the gateway log storage mode that is used.

A self-hosted organization can have it in its gateway config, with none saved in the
retention settings. They answered with the default of the install then, so the page
said that logs are stored while none was.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig
from agentcc.services.config_push import resolve_org_log_storage_mode
from ee.usage.models.retention_policy import OrganizationRetentionPolicy
from ee.usage.services import retention_policy as rp

pytestmark = pytest.mark.django_db


@pytest.fixture
def org() -> Organization:
    return Organization.objects.create(name="Log Storage In Config Org")


def _config_says(org: Organization, mode: str) -> None:
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        privacy={"gateway_log_storage_mode": mode},
    )


def _shown(org: Organization) -> set[str]:
    summary = rp.get_org_retention_summary(org, self_hosted=True)
    row = next(r for r in summary["data_types"] if r["data_type"] == "gateway_logs")
    return {
        summary["gateway_log_storage_mode"],
        summary["gateway_log_storage"]["mode"],
        row["gateway_log_storage_mode"],
    }


@pytest.mark.parametrize("mode", ["off", "observe_100"])
def test_the_mode_of_the_gateway_config_is_shown(org, mode):
    assert _shown(org) == {"raw_050"}

    _config_says(org, mode)

    assert _shown(org) == {mode} == {resolve_org_log_storage_mode(org.pk)}


def test_a_mode_saved_in_the_retention_settings_comes_first(org):
    _config_says(org, "off")

    rp.apply_retention_change(
        org, {"gateway_log_storage_mode": "raw_050"}, self_hosted=True
    )

    assert _shown(org) == {"raw_050"} == {resolve_org_log_storage_mode(org.pk)}


def test_new_days_do_not_turn_storage_on(org):
    _config_says(org, "off")
    days = rp.resolve_org_plan_config(org).allowed_windows[-1]

    with patch.object(rp, "_retention_deletion_worker_available", return_value=True):
        rp.apply_retention_change(
            org,
            {"data_type": "gateway_logs", "days": days, "confirm_shortening": True},
            self_hosted=True,
        )

    row = OrganizationRetentionPolicy.objects.get(organization=org)
    assert (row.data_type, row.gateway_log_storage_mode) == ("gateway_logs", "off")
    assert resolve_org_log_storage_mode(org.pk) == "off"
