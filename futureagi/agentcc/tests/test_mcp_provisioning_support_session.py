"""Support sessions can inspect provisioning state without changing it."""

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.services.sos_service import start_sos_session
from agentcc.models import AgentccEEWorkspacePolicy
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.tests.test_mcp_service_provisioning import (
    FakeGateway,
    _bearer,
    _client,
    _mint,
    _org,
    _seed,
)

pytestmark = [pytest.mark.django_db, pytest.mark.api]


@pytest.fixture
def gateway(settings, monkeypatch):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    settings.AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED = True
    monkeypatch.setattr(provisioning, "agent_key_minting_enabled", lambda: True)
    fake = FakeGateway()
    for target in (
        "agentcc.services.auth_bridge.get_gateway_client",
        "agentcc.services.config_push.get_gateway_client",
        "agentcc.services.mcp_service_provisioning.get_gateway_client",
    ):
        monkeypatch.setattr(target, lambda fake=fake: fake)
    return fake


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


def test_support_session_reads_credential_status_and_rejects_provisioning_writes(
    settings,
):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    org, owner, workspace = _org("Provisioning support reads")
    support = _support_client(owner, workspace)
    credential_url = "/agentcc/mcp/service/credential/"

    assert support.get(credential_url).status_code == status.HTTP_200_OK
    assert provisioning.current_credential(org) is None

    refused_issue = support.post(credential_url, {}, format="json")
    _assert_support_refused(refused_issue)
    assert provisioning.current_credential(org) is None

    issued = provisioning.issue_credential(org, owner)
    credential = issued.credential
    assert support.get(credential_url).status_code == status.HTTP_200_OK

    refused_rotate = support.post(
        f"{credential_url}rotate/", {"overlap_seconds": 0}, format="json"
    )
    refused_revoke = support.post(f"{credential_url}revoke/", {}, format="json")
    _assert_support_refused(refused_rotate)
    _assert_support_refused(refused_revoke)
    credential.refresh_from_db()
    assert credential.status == credential.Status.ACTIVE


def test_support_session_rejects_parent_adoption_and_policy_write(gateway):
    org, owner, workspace = _org("Provisioning support writes")
    _seed(org)

    issued = provisioning.issue_credential(org, owner)
    ee = _client(issued.credential.api_key, issued.secret)
    parent_id = _mint(ee, workspace)["agent_key_id"]
    parent = AgentccEEAgentKey.objects.get(api_key__gateway_key_id=parent_id)
    support = _support_client(owner, workspace)

    refused_adopt = support.post(
        f"/agentcc/agent-keys/{parent_id}/adopt/", {}, format="json"
    )
    _assert_support_refused(refused_adopt)
    parent.refresh_from_db()
    assert parent.adopted_by_id is None

    policy_url = f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-key-policy/"
    assert support.get(policy_url).status_code == status.HTTP_200_OK
    refused_policy = support.put(
        policy_url, {"budget_usd": "42.50", "budget_period": "weekly"}, format="json"
    )
    _assert_support_refused(refused_policy)
    assert not AgentccEEWorkspacePolicy.objects.filter(workspace=workspace).exists()


def test_signed_in_owner_can_write_provisioning_settings(gateway):
    org, owner, workspace = _org("Provisioning owner writes")
    _seed(org)
    admin = _bearer(owner)
    credential_url = "/agentcc/mcp/service/credential/"

    assert admin.post(credential_url, {}, format="json").status_code == 201
    assert admin.post(f"{credential_url}rotate/", {}, format="json").status_code == 201
    assert admin.post(f"{credential_url}revoke/", {}, format="json").status_code == 200

    policy_url = f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-key-policy/"
    policy_response = admin.put(
        policy_url, {"budget_usd": "42.50", "budget_period": "weekly"}, format="json"
    )
    assert policy_response.status_code == status.HTTP_200_OK

    issued = provisioning.issue_credential(org, owner)
    ee = _client(issued.credential.api_key, issued.secret)
    parent_id = _mint(ee, workspace)["agent_key_id"]
    adopted = admin.post(f"/agentcc/agent-keys/{parent_id}/adopt/", {}, format="json")
    assert adopted.status_code == status.HTTP_200_OK
