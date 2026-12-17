from unittest.mock import MagicMock, patch

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.org_config import AgentccOrgConfig
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.api]

URL = "/agentcc/gateways/default/config/"


@pytest.fixture
def secondary_org_client(user):
    org_b = Organization.objects.create(name="Gateway Log Storage Second Org")
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_b,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    workspace_b = Workspace.objects.create(
        name="Gateway Log Storage Second Workspace",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.objects.create(
        workspace=workspace_b,
        user=user,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=membership,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace_b)
    yield client
    client.stop_workspace_injection()


def _gateway(health=None, config=None):
    client = MagicMock()
    client.health_check.return_value = health if health is not None else {}
    client.get_config.return_value = config if config is not None else {}
    return patch("agentcc.views.gateway.get_gateway_client", return_value=client)


def test_config_read_reports_default_log_storage_mode(auth_client):
    with _gateway():
        response = auth_client.get(URL)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["gateway_log_storage_mode"] == "raw_050"
    assert result["logging"] == {
        "request_logging": True,
        "storage_mode": "raw_050",
    }


def test_config_read_reports_storage_off_from_privacy(auth_client, organization):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        privacy={"gateway_log_storage_mode": "off"},
    )
    with _gateway():
        response = auth_client.get(URL)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["gateway_log_storage_mode"] == "off"
    assert result["logging"] == {
        "request_logging": False,
        "storage_mode": "off",
    }


def test_config_read_uses_resolver_plan_override_over_privacy(
    auth_client, organization
):
    PlanEntitlement = pytest.importorskip("ee.usage.models.usage").PlanEntitlement

    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        privacy={"gateway_log_storage_mode": "raw_050"},
    )
    PlanEntitlement.all_objects.update_or_create(
        organization=organization,
        feature="gateway_log_storage_mode",
        plan="custom",
        defaults={"value_int": 0, "value_bool": None, "deleted": False},
    )
    with _gateway():
        response = auth_client.get(URL)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["privacy"]["gateway_log_storage_mode"] == "raw_050"
    assert result["logging"] == {
        "request_logging": False,
        "storage_mode": "off",
    }


def test_config_read_merges_gateway_node_logging_fields(auth_client, organization):
    node_logging = {
        "level": "info",
        "request_logging": True,
        "include_bodies": False,
        "content_mode": "metadata",
    }
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        privacy={"gateway_log_storage_mode": "off"},
    )
    with _gateway(config={"logging": node_logging}):
        response = auth_client.get(URL)
    assert response.status_code == 200, response.data
    assert response.data["result"]["logging"] == {
        "level": "info",
        "request_logging": False,
        "include_bodies": False,
        "content_mode": "metadata",
        "storage_mode": "off",
    }


def test_config_read_respects_node_request_logging_disabled(auth_client):
    node_logging = {
        "level": "warn",
        "request_logging": False,
        "include_bodies": False,
        "content_mode": "full",
    }
    with _gateway(config={"logging": node_logging}):
        response = auth_client.get(URL)
    assert response.status_code == 200, response.data
    assert response.data["result"]["logging"] == {
        "level": "warn",
        "request_logging": False,
        "include_bodies": False,
        "content_mode": "full",
        "storage_mode": "raw_050",
    }


def test_config_read_isolates_log_storage_mode_per_org(
    auth_client, organization, secondary_org_client
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        privacy={"gateway_log_storage_mode": "off"},
    )
    with _gateway():
        primary = auth_client.get(URL)
        secondary = secondary_org_client.get(URL)
    assert primary.status_code == 200
    assert secondary.status_code == 200
    assert primary.data["result"]["logging"] == {
        "request_logging": False,
        "storage_mode": "off",
    }
    assert secondary.data["result"]["logging"] == {
        "request_logging": True,
        "storage_mode": "raw_050",
    }


def test_config_read_lifts_the_gateway_section_report(auth_client):
    health = {
        "org_sections_enforced": ["routing", "budgets"],
        "org_sections_not_enforced": {"cache": "no cache backend"},
    }
    with _gateway(health):
        response = auth_client.get(URL)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["org_sections_enforced"] == ["routing", "budgets"]
    assert result["org_sections_not_enforced"] == {"cache": "no cache backend"}
    assert result["gateway"]["org_sections_not_enforced"] == {
        "cache": "no cache backend"
    }
