"""Tests for _MCP_SERVER_ID validation on new MCP server IDs across write routes."""

import re
from pathlib import Path
from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import (
    _MCP_SERVER_ID,
    AgentccOrgConfigWriteSerializer,
    mcp_server_id_error,
)

REPO = Path(__file__).resolve().parents[3]
CFG = {"url": "https://mcp.example.test/mcp", "transport": "http"}
LEGACY = {"servers": {"Legacy_Server": CFG}}


def srv(sid, cfg=CFG):
    return {"servers": {sid: cfg}}


@pytest.mark.unit
def test_mcp_server_id_matches_go_gateway_copies():
    exp = "^[a-z0-9][a-z0-9_-]{0,47}$"
    assert _MCP_SERVER_ID.pattern == exp
    for rel, var in [
        ("agentcc-gateway/internal/config/config.go", "mcpServerIDPattern"),
        ("agentcc-gateway/internal/mcp/tenancy/spec.go", "serverIDPattern"),
    ]:
        m = re.search(
            rf"var {var} = regexp\.MustCompile\(`([^`]+)`\)", (REPO / rel).read_text()
        )
        assert m is not None and m.group(1) == exp


@pytest.mark.unit
@pytest.mark.parametrize("sid", ["a", "github", "acme_docs-2", "b" * 48])
def test_serializer_accepts_valid_server_id(sid):
    assert AgentccOrgConfigWriteSerializer(data={"mcp": srv(sid)}).is_valid()


@pytest.mark.unit
@pytest.mark.parametrize(
    "sid", ["", "a" * 49, "My-Server", "-lead", "_lead", "a b", "café", "a\nb", "abc\n"]
)
def test_serializer_rejects_invalid_new_server_id(sid):
    ser = AgentccOrgConfigWriteSerializer(data={"mcp": srv(sid)})
    assert not ser.is_valid()
    assert (
        str(ser.errors["mcp"][0])
        == f"mcp.servers.{sid}: a server id must match {_MCP_SERVER_ID.pattern}"
    )


@pytest.mark.unit
def test_allows_existing_legacy_id_while_rejecting_invalid_sibling():
    assert (
        mcp_server_id_error(
            srv("Legacy_Server", {**CFG, "enabled": False}), stored_mcp=LEGACY
        )
        is None
    )
    err = mcp_server_id_error(
        {"servers": {"Legacy_Server": CFG, "Bad_New": CFG}}, stored_mcp=LEGACY
    )
    assert (
        err == f"mcp.servers.Bad_New: a server id must match {_MCP_SERVER_ID.pattern}"
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("kind", ["update-mcp-server", "update-config", "org-configs"])
def test_endpoints_reject_invalid_new_id_and_allow_legacy_or_valid(
    auth_client, user, kind
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True, mcp=LEGACY
    )
    upd = "agentcc.views.gateway.push_org_config"
    org = "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
    s2 = {**CFG, "url": "https://u.example.test/mcp"}
    if kind == "update-mcp-server":
        url, tgt, bad_id = "/agentcc/gateways/default/update-mcp-server/", upd, "Bad-A"
        bad_b, leg_b, ok_b = (
            {"server_id": bad_id, "config": CFG},
            {"server_id": "Legacy_Server", "config": s2},
            {"server_id": "acme_docs-2", "config": CFG},
        )
    elif kind == "update-config":
        url, tgt, bad_id = "/agentcc/gateways/default/update-config/", upd, "Bad_B"
        bad_b, leg_b, ok_b = (
            {"mcp": srv(bad_id)},
            {"mcp": {"enabled": True, **srv("Legacy_Server", s2)}},
            {"mcp": srv("docs-1")},
        )
    else:
        url, tgt, bad_id = "/agentcc/org-configs/", org, "Bad-C"
        bad_b, leg_b, ok_b = (
            {"mcp": srv(bad_id)},
            {"mcp": LEGACY},
            {"mcp": {"servers": {**LEGACY["servers"], "docs-2": CFG}}},
        )
    with patch(tgt, return_value=True) as mock_push:
        bad = auth_client.post(url, bad_b, format="json")
        assert (
            bad.status_code == 400
            and f"mcp.servers.{bad_id}: a server id must match {_MCP_SERVER_ID.pattern}"
            in bad.content.decode()
        )
        mock_push.assert_not_called()
        assert auth_client.post(url, leg_b, format="json").status_code == 200
        assert auth_client.post(url, ok_b, format="json").status_code == 200
