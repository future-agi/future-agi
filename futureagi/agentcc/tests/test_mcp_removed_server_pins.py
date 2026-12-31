# ruff: noqa: F811 - ``gateway`` is an imported fixture
"""Removing a tool server in the console removes its tool pins, and no others."""

import pytest

from agentcc.models import AgentccOrgConfig
from agentcc.tests.test_mcp_console_server_token import (
    GATEWAY,
    SERVER,
    _active,
    gateway,  # noqa: F401
)

pytestmark = [pytest.mark.integration, pytest.mark.api]

DOCS = {"docs/search": "1" * 64, "docs/write": "2" * 64}
# An ID that starts with the removed one, and a tool named like it.
OTHERS = {"docs-eu/search": "3" * 64, "wiki/docs": "4" * 64}


@pytest.fixture
def remove(auth_client, user, django_capture_on_commit_callbacks):
    def send(server_id, **mcp):
        servers = dict.fromkeys(("docs", "docs-eu", "wiki"), SERVER)
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            mcp={"enabled": True, "servers": servers, **mcp},
        )
        with django_capture_on_commit_callbacks(execute=True):
            return auth_client.post(
                f"{GATEWAY}/remove-mcp-server/", {"server_id": server_id}, format="json"
            )

    return send


def test_only_the_pins_of_the_removed_server_go(remove, gateway, user):
    pinning = {"mode": "warn", "new_tools": "allow", "auto_baseline": False}
    response = remove("docs", pinning={**pinning, "pins": {**DOCS, **OTHERS}})
    assert response.status_code == 200, response.content
    assert response.json()["result"]["gateway_synced"] is True
    saved = _active(user).mcp
    assert sorted(saved["servers"]) == ["docs-eu", "wiki"]
    assert saved["pinning"] == {**pinning, "pins": OTHERS}
    # The gateway is sent the same pins, once.
    assert [config["mcp"]["pinning"]["pins"] for config in gateway.configs] == [OTHERS]


def test_the_version_before_keeps_its_pins(remove, gateway, user):
    pins = {**DOCS, **OTHERS}
    assert remove("docs", pinning={"pins": pins}).status_code == 200
    before = AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, version=1
    )
    assert before.mcp["pinning"] == {"pins": pins}


def test_a_config_without_pins_gets_no_pinning_section(remove, gateway, user):
    assert remove("docs").status_code == 200
    assert "pinning" not in _active(user).mcp
