"""Tests for Item #1 admin classes, credential retirement command, and scheduled tasks."""

from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib import admin
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from agentcc.admin import (
    AgentccEEAgentKeyAdmin,
    AgentccEEServiceCredentialAdmin,
    AgentccEEVirtualServerAdmin,
)
from agentcc.models import (
    AgentccAPIKey,
    AgentccEEAgentKey,
    AgentccEEServiceCredential,
    AgentccEEVirtualServer,
)
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.tasks import revoke_lapsed_ee_credentials, revoke_rotated_ee_agent_keys
from agentcc.tests.test_mcp_service_provisioning import (
    FakeGateway,
    _ee,
    _mint,
    _org,
    _seed,
)
from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
from tfc.temporal.schedules import ALL_SCHEDULES

pytestmark = [pytest.mark.django_db]


def test_ee_mcp_provisioning_models_registered_in_admin_safely():
    assert isinstance(
        admin.site._registry.get(AgentccEEServiceCredential),
        AgentccEEServiceCredentialAdmin,
    )
    assert isinstance(
        admin.site._registry.get(AgentccEEAgentKey), AgentccEEAgentKeyAdmin
    )
    assert isinstance(
        admin.site._registry.get(AgentccEEVirtualServer), AgentccEEVirtualServerAdmin
    )
    cred_admin = admin.site._registry[AgentccEEServiceCredential]
    assert "secret_hash" in (cred_admin.exclude or ())
    assert "secret_hash" not in (cred_admin.list_display or ())


def test_retire_ee_credentials_command_and_tasks(monkeypatch, settings):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    settings.AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED = True
    monkeypatch.setattr(provisioning, "agent_key_minting_enabled", lambda: True)

    class _ReadbackGateway(FakeGateway):
        def get_key(self, key_id):
            if key_id not in self.keys:
                from agentcc.services.gateway_client import GatewayClientError

                raise GatewayClientError("not found", status_code=404)
            key_row = AgentccAPIKey._base_manager.get(gateway_key_id=key_id)
            return {
                "id": key_id,
                "status": "revoked" if key_id in self.revoked else "active",
                "metadata": {"org_id": str(key_row.organization_id)},
            }

    fake = _ReadbackGateway()
    for target in (
        "agentcc.services.auth_bridge.get_gateway_client",
        "agentcc.services.config_push.get_gateway_client",
        "agentcc.services.mcp_service_provisioning.get_gateway_client",
        "agentcc.services.ee_credential_retirement.get_gateway_client",
    ):
        monkeypatch.setattr(target, lambda: fake)

    org, owner, workspace = _org()
    _seed(org)
    ee, issued = _ee(org, owner)
    minted = _mint(ee, workspace)

    # Command refuses while provisioning is enabled.
    with pytest.raises(CommandError, match="Disable Enterprise provisioning"):
        call_command("retire_ee_credentials")

    # Disable provisioning and run retirement command.
    settings.EE_SERVICE_PROVISIONING_ENABLED = False
    out = StringIO()
    call_command("retire_ee_credentials", stdout=out)
    payload = json.loads(out.getvalue())
    assert payload["service_credentials_retired"] >= 1
    assert payload["agent_keys_retired"] >= 1
    assert payload["gateway_confirmed"] >= 1
    assert payload["gateway_pending"] == 0

    issued.credential.refresh_from_db()
    assert issued.credential.status == AgentccEEServiceCredential.Status.REVOKED
    key = AgentccAPIKey._base_manager.get(gateway_key_id=minted["agent_key_id"])
    assert key.status == AgentccAPIKey.REVOKED

    # Scheduled celery tasks execute cleanly.
    assert revoke_lapsed_ee_credentials() == 0
    assert revoke_rotated_ee_agent_keys() == 0


def test_the_schedule_revokes_a_rotated_agent_key_once_its_overlap_ended(
    monkeypatch, settings
):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    settings.AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED = True
    monkeypatch.setattr(provisioning, "agent_key_minting_enabled", lambda: True)
    fake = FakeGateway()
    for target in (
        "agentcc.services.auth_bridge.get_gateway_client",
        "agentcc.services.config_push.get_gateway_client",
        "agentcc.services.mcp_service_provisioning.get_gateway_client",
    ):
        monkeypatch.setattr(target, lambda: fake)

    org, owner, workspace = _org()
    _seed(org)
    ee, _issued = _ee(org, owner)
    ended = _mint(ee, workspace)["agent_key_id"]
    running = _mint(ee, workspace)["agent_key_id"]
    current = _mint(ee, workspace)["agent_key_id"]
    now = timezone.now()
    for key_id, until in (
        (ended, now - timedelta(seconds=1)),
        (running, now + timedelta(minutes=10)),
    ):
        AgentccEEAgentKey.objects.filter(api_key__gateway_key_id=key_id).update(
            rotation_overlap_until=until
        )

    [schedule] = [
        s for s in ALL_SCHEDULES if s.schedule_id == "agentcc-rotated-agent-key-revoke"
    ]
    # Well inside the 30-minute overlap, so the old key stops soon after it.
    assert schedule.interval_seconds == 300
    sweep = _ACTIVITY_REGISTRY[schedule.activity_name]["func"]
    assert sweep() == {"revoked": 1}

    assert fake.revoked == [ended]
    statuses = {
        key_id: AgentccAPIKey._base_manager.get(gateway_key_id=key_id).status
        for key_id in (ended, running, current)
    }
    assert statuses == {
        ended: AgentccAPIKey.REVOKED,
        running: AgentccAPIKey.ACTIVE,
        current: AgentccAPIKey.ACTIVE,
    }
    # A key already revoked is not swept again.
    assert sweep() == {"revoked": 0}
    assert fake.revoked == [ended]
