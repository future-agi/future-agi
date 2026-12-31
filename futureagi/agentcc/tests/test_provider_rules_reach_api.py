"""How far an organization's provider rules reach
(routing.provider_rules_all_endpoints) is stored, read back and pushed as the
organization saves it."""

from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import _build_payload


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("reach", [None, True, False])
@patch(
    "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
    return_value=True,
)
def test_the_reach_of_provider_rules_is_kept(mock_push, auth_client, user, reach):
    routing = {"provider_lock": {"enabled": True, "allowed_providers": ["anthropic"]}}
    if reach is not None:
        routing["provider_rules_all_endpoints"] = reach

    response = auth_client.post(
        "/agentcc/org-configs/", {"routing": routing}, format="json"
    )
    assert response.status_code == 200, response.json()

    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )
    read = auth_client.get(f"/agentcc/org-configs/{config.id}/").json()["result"]
    pushed = _build_payload(str(user.organization.id), config)
    for saved in (config.routing, read["routing"], pushed["routing"]):
        assert saved["provider_lock"]["enabled"] is True
        # Not set and false are kept apart: only the first is left out.
        assert ("provider_rules_all_endpoints" in saved) is (reach is not None)
        assert saved.get("provider_rules_all_endpoints") is reach
