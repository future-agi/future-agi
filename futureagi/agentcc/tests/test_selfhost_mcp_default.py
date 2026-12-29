from unittest.mock import MagicMock, patch

import pytest
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from accounts.models import User
from accounts.models.organization import Organization
from accounts.views.signup import account_activation_token
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import clear_last_bulk_sync
from agentcc.services.org_config_service import seed_selfhost_mcp_default
from tfc.licensing.types import DeploymentLocation

pytestmark = [pytest.mark.integration, pytest.mark.api]

CONFIG_URL = "/agentcc/gateways/default/config/"
BULK_URL = "/agentcc/org-configs/bulk/"
ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"


def _gateway_client():
    client = MagicMock()
    client.health_check.return_value = {"status": "ok"}
    client.get_config.return_value = {}
    return client


def test_seed_selfhost_mcp_default_creates_v1_for_bulk_sync_and_unblocks_connectors(
    auth_client, organization, settings, monkeypatch
):
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
    clear_last_bulk_sync()
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch("agentcc.services.config_push.push_org_config") as mock_push,
    ):
        seeded = seed_selfhost_mcp_default(organization)

    assert seeded is True
    mock_push.assert_not_called()
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    assert active.version == 1
    assert active.mcp == {"enabled": True}
    assert active.cost_tracking == {"enabled": True}

    with patch(
        "agentcc.views.gateway.get_gateway_client",
        return_value=_gateway_client(),
    ):
        response = auth_client.get(CONFIG_URL)
    assert response.status_code == 200, response.data
    assert response.data["result"]["mcp"]["enabled"] is True

    # Verify gateway bulk sync serves the persisted seeded config without a sync PUT.
    admin_client = APIClient()
    admin_client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    try:
        with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
            bulk_resp = admin_client.get(BULK_URL)
    finally:
        clear_last_bulk_sync()
    assert bulk_resp.status_code == 200, bulk_resp.content
    bulk_entry = bulk_resp.json()["result"][str(organization.id)]
    assert bulk_entry["mcp"]["enabled"] is True


def test_seed_selfhost_mcp_default_is_idempotent_and_preserves_operator_disable(
    organization, settings, monkeypatch
):
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch("agentcc.services.config_push.push_org_config") as mock_push,
    ):
        assert seed_selfhost_mcp_default(organization) is True
        assert seed_selfhost_mcp_default(organization) is False
        mock_push.assert_not_called()

        # Simulate operator turning MCP off in version 2.
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True
        ).update(is_active=False)
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=2,
            is_active=True,
            mcp={"enabled": False},
        )
        assert seed_selfhost_mcp_default(organization) is False

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    assert active.version == 2
    assert active.mcp == {"enabled": False}


def test_seed_selfhost_mcp_default_is_noop_on_cloud_deployment(
    auth_client, organization, settings, monkeypatch
):
    settings.CLOUD_DEPLOYMENT = "US"
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch("agentcc.services.config_push.push_org_config") as mock_push,
    ):
        assert seed_selfhost_mcp_default(organization) is False

    mock_push.assert_not_called()
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, deleted=False
    ).exists()

    with patch(
        "agentcc.views.gateway.get_gateway_client",
        return_value=_gateway_client(),
    ):
        response = auth_client.get(CONFIG_URL)
    assert response.status_code == 200
    assert response.data["result"].get("mcp") is None


def test_seed_selfhost_mcp_default_is_noop_on_cloud_location_and_hosted_profile(
    organization, settings, monkeypatch
):
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.CLOUD,
        ),
        patch("agentcc.services.config_push.push_org_config") as mock_push,
    ):
        assert seed_selfhost_mcp_default(organization) is False
    mock_push.assert_not_called()

    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch("agentcc.services.config_push.push_org_config") as mock_push,
    ):
        assert seed_selfhost_mcp_default(organization) is False
    mock_push.assert_not_called()
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, deleted=False
    ).exists()


def test_seed_selfhost_mcp_default_fails_closed_for_none_org(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
    with patch("agentcc.services.config_push.push_org_config") as mock_push:
        assert seed_selfhost_mcp_default(None) is False
    mock_push.assert_not_called()


@pytest.mark.django_db
def test_first_signup_seeds_mcp_only_on_selfhost(settings, monkeypatch):
    from accounts.utils import first_signup

    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
    monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch("agentcc.services.config_push.push_org_config") as mock_push,
    ):
        user = first_signup(
            {
                "email": "selfhost-mcp-owner@example.com",
                "full_name": "Selfhost Owner",
                "password": "StrongPassword!123",
                "company_name": "Selfhost MCP Co",
                "allow_email": True,
            }
        )

    org = user.organization
    assert org is not None
    cfg = AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )
    assert cfg.version == 1
    assert cfg.mcp == {"enabled": True}
    mock_push.assert_not_called()

    # Cloud signup must NOT seed an AgentccOrgConfig row.
    settings.CLOUD_DEPLOYMENT = "US"
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.CLOUD,
        ),
        patch("agentcc.services.config_push.push_org_config") as mock_cloud_push,
    ):
        cloud_user = first_signup(
            {
                "email": "cloud-mcp-owner@example.com",
                "full_name": "Cloud Owner",
                "password": "StrongPassword!123",
                "company_name": "Cloud MCP Co",
                "allow_email": True,
            }
        )

    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=cloud_user.organization, deleted=False
    ).exists()
    mock_cloud_push.assert_not_called()


def test_create_organization_endpoint_seeds_mcp_for_new_org_only(
    auth_client, organization, settings, monkeypatch
):
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch("agentcc.services.config_push.push_org_config") as mock_push,
    ):
        resp = auth_client.post(
            "/accounts/organizations/new/",
            {"name": "Fresh Selfhost Org"},
            format="json",
        )

    assert resp.status_code == 201, resp.data
    new_org_id = resp.data["result"]["organization"]["id"]
    new_org = Organization.objects.get(id=new_org_id)
    cfg = AgentccOrgConfig.no_workspace_objects.get(
        organization=new_org, is_active=True, deleted=False
    )
    assert cfg.version == 1
    assert cfg.mcp == {"enabled": True}
    mock_push.assert_not_called()
    # Existing unrelated org must remain untouched.
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, deleted=False
    ).exists()


@pytest.mark.django_db
def test_org_config_rejected_does_not_block_signup_org_create_or_activation(
    auth_client, settings, monkeypatch
):
    from accounts.utils import first_signup

    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
    monkeypatch.setenv("ALLOW_ANY_EMAIL", "true")

    # 1. first_signup succeeds without rolling back and logs a warning.
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch(
            "agentcc.services.config_push.bulk_budget_error",
            return_value="Bulk org config budget exceeded",
        ),
        patch("accounts.utils.logger.warning") as mock_signup_warn,
    ):
        user = first_signup(
            {
                "email": "selfhost-budget-full@example.com",
                "full_name": "Budget Full Owner",
                "password": "StrongPassword!123",
                "company_name": "Budget Full Co",
                "allow_email": True,
            }
        )

    assert User.objects.filter(email="selfhost-budget-full@example.com").exists()
    assert user.organization is not None
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=user.organization, deleted=False
    ).exists()
    assert any(
        call.args and call.args[0] == "agentcc_selfhost_mcp_seed_failed"
        for call in mock_signup_warn.call_args_list
    )

    # 2. POST /accounts/organizations/new/ returns 201 and logs a warning.
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch(
            "agentcc.services.config_push.bulk_budget_error",
            return_value="Bulk org config budget exceeded",
        ),
        patch("accounts.views.organization_views.logger.warning") as mock_org_warn,
    ):
        resp = auth_client.post(
            "/accounts/organizations/new/",
            {"name": "Budget Full Extra Org"},
            format="json",
        )

    assert resp.status_code == 201, resp.data
    new_org_id = resp.data["result"]["organization"]["id"]
    new_org = Organization.objects.get(id=new_org_id)
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=new_org, deleted=False
    ).exists()
    assert any(
        call.args and call.args[0] == "agentcc_selfhost_mcp_seed_failed"
        for call in mock_org_warn.call_args_list
    )

    # 3. activate_account returns 200 and logs a warning.
    pending = User.objects.create_user(
        email="pending-budget-full@example.com",
        password="StrongPassword!123",
        name="Pending Owner",
        is_active=False,
    )
    uidb64 = urlsafe_base64_encode(force_bytes(pending.pk))
    token = account_activation_token.make_token(pending)
    anon_client = APIClient()
    with (
        patch(
            "agentcc.services.org_config_service.capability_service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch(
            "agentcc.services.config_push.bulk_budget_error",
            return_value="Bulk org config budget exceeded",
        ),
        patch("accounts.views.signup.logger.warning") as mock_activate_warn,
    ):
        act_resp = anon_client.get(f"/accounts/activate/{uidb64}/{token}/")

    assert act_resp.status_code == 200, act_resp.data
    pending.refresh_from_db()
    assert pending.is_active is True
    assert pending.organization is not None
    assert not AgentccOrgConfig.no_workspace_objects.filter(
        organization=pending.organization, deleted=False
    ).exists()
    assert any(
        call.args and call.args[0] == "agentcc_selfhost_mcp_seed_failed"
        for call in mock_activate_warn.call_args_list
    )
