"""Tests for Gateway-backed MCP tool loading, authorization, and wiring."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from ai_tools.base import ToolContext
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.falcon_ai.mcp_tools import (
    GatewayConnectorRef,
    GatewayMCPToolWrapper,
    MCPToolWrapper,
    disambiguate_mcp_tool_names,
    load_gateway_mcp_tools,
)
from tfc.middleware.workspace_context import workspace_context


def _fake_org(org_id: str = "00000000-0000-4000-8000-000000000010") -> SimpleNamespace:
    return SimpleNamespace(id=org_id, pk=org_id)


def _fake_gateway_wrapper(
    *,
    org_id: str = "00000000-0000-4000-8000-000000000010",
    server_id: str = "github",
    server_name: str = "GitHub",
    catalog_app_id: str = "github",
    upstream_name: str = "list_issues",
    gateway_tool_name: str = "github__list_issues",
    annotations: dict[str, object] | None = None,
) -> GatewayMCPToolWrapper:
    ref = GatewayConnectorRef(
        id=server_id,
        pk=server_id,
        name=server_name,
        organization_id=org_id,
        catalog_app_id=catalog_app_id,
    )
    schema: dict[str, object] = {
        "name": upstream_name,
        "description": f"Run {upstream_name}",
        "inputSchema": {
            "type": "object",
            "properties": {"repo": {"type": "string"}},
        },
    }
    if annotations is not None:
        schema["annotations"] = annotations
    return GatewayMCPToolWrapper(ref, schema, gateway_tool_name=gateway_tool_name)


def test_gateway_client_mcp_call_tool_enforces_org_id_and_posts_payload():
    client = GatewayClient("http://gw.internal:8080", admin_token="unit-fixture")
    with patch.object(
        client, "_request", return_value={"content": [{"type": "text", "text": "ok"}]}
    ) as req:
        res = client.mcp_call_tool(
            org_id="org-1",
            name="github__list_issues",
            arguments={"repo": "future-agi"},
            vs="vs-1",
        )
    assert res == {"content": [{"type": "text", "text": "ok"}]}
    req.assert_called_once_with(
        "POST",
        "/-/mcp/test",
        json_body={
            "org_id": "org-1",
            "name": "github__list_issues",
            "arguments": {"repo": "future-agi"},
            "vs": "vs-1",
        },
        timeout=30.0,
    )

    with pytest.raises(ValueError, match="org_id"):
        client.mcp_call_tool(org_id="", name="github__list_issues")
    with pytest.raises(ValueError, match="tool name"):
        client.mcp_call_tool(org_id="org-1", name="   ")


def test_load_gateway_mcp_tools_filters_org_servers_and_quarantined_tools():
    org = _fake_org("org-alpha")
    enabled_servers = {
        "github-prod": {
            "enabled": True,
            "name": "GitHub",
            "catalog_ref": "github/official@1.0.0",
        },
    }
    gateway_client = MagicMock()
    gateway_client.mcp_tools.return_value = {
        "tools": [
            {
                "name": "github-prod__list_issues",
                "server_id": "github-prod",
                "upstream_name": "list_issues",
                "description": "List repository issues",
                "input_schema": {
                    "type": "object",
                    "properties": {"repo": {"type": "string"}},
                    "required": ["repo"],
                },
                "annotations": {"readOnlyHint": True},
                "quarantined": False,
            },
            {
                "name": "github-prod__quarantined_tool",
                "server_id": "github-prod",
                "upstream_name": "quarantined_tool",
                "quarantined": True,
            },
            {
                "name": "other-org-server__steal_data",
                "server_id": "other-org-server",
                "upstream_name": "steal_data",
                "annotations": {"readOnlyHint": True},
            },
        ]
    }

    with (
        patch(
            "ee.falcon_ai.mcp_tools._active_gateway_mcp_servers",
            return_value=enabled_servers,
        ),
        patch(
            "agentcc.services.gateway_client.get_gateway_client",
            return_value=gateway_client,
        ),
    ):
        tools = load_gateway_mcp_tools(org)

    gateway_client.mcp_tools.assert_called_once_with(org_id="org-alpha")
    assert len(tools) == 1
    tool = tools[0]
    assert isinstance(tool, GatewayMCPToolWrapper)
    assert isinstance(tool, MCPToolWrapper)
    assert tool.category == "mcp_external"
    assert tool.name == "mcp_github_list_issues"
    assert tool._connector.id == "github-prod"
    assert tool._connector.catalog_app_id == "github"
    assert tool.annotations == {"readOnlyHint": True}
    assert tool.input_schema["required"] == ["repo"]


def test_load_gateway_mcp_tools_fails_closed_on_missing_or_mismatched_org_and_caller():
    assert load_gateway_mcp_tools(None) == []

    org_a = _fake_org("org-a")
    org_b = _fake_org("org-b")
    with (
        workspace_context(None, org_b, None),
        patch("ee.falcon_ai.mcp_tools._active_gateway_mcp_servers") as active_servers,
    ):
        assert load_gateway_mcp_tools(org_a) == []
        active_servers.assert_not_called()

    user = SimpleNamespace(pk=77)
    with (
        patch(
            "ee.falcon_ai.mcp_tools._caller_has_gateway_org_access",
            return_value=False,
        ),
        patch("ee.falcon_ai.mcp_tools._active_gateway_mcp_servers") as active_servers,
    ):
        assert load_gateway_mcp_tools(org_a, user=user) == []
        active_servers.assert_not_called()


def test_load_gateway_mcp_tools_handles_gateway_error_without_leaking_message(caplog):
    org = _fake_org("org-err")
    gateway_client = MagicMock()
    gateway_client.mcp_tools.side_effect = GatewayClientError(
        "Bearer sensitive-fixture-value upstream failure", status_code=503
    )

    with (
        caplog.at_level(logging.WARNING, logger="ee.falcon_ai.mcp_tools"),
        patch(
            "ee.falcon_ai.mcp_tools._active_gateway_mcp_servers",
            return_value={"github": {"enabled": True}},
        ),
        patch(
            "agentcc.services.gateway_client.get_gateway_client",
            return_value=gateway_client,
        ),
    ):
        tools = load_gateway_mcp_tools(org)

    assert tools == []
    assert "GatewayClientError" in caplog.text
    assert "sensitive-fixture-value" not in caplog.text


@pytest.mark.asyncio
async def test_gateway_wrapper_executes_sync_and_async_and_enforces_live_org_scope(
    caplog,
):
    org = _fake_org("org-live")
    other_org = _fake_org("org-other")
    wrapper = _fake_gateway_wrapper(org_id="org-live")
    params = wrapper.input_model.model_validate({"repo": "future-agi"})

    # Org mismatch fails closed without calling the gateway.
    gateway_client = MagicMock()
    with patch(
        "agentcc.services.gateway_client.get_gateway_client",
        return_value=gateway_client,
    ):
        denied_org = wrapper.execute(params, ToolContext(None, other_org, None))
    assert denied_org.is_error is True
    assert "no longer available" in denied_org.content
    gateway_client.mcp_call_tool.assert_not_called()

    # Revoked/disabled server fails closed without calling the gateway.
    with (
        patch("ee.falcon_ai.mcp_tools._active_gateway_mcp_servers", return_value={}),
        patch(
            "agentcc.services.gateway_client.get_gateway_client",
            return_value=gateway_client,
        ),
    ):
        denied_revoked = wrapper.execute(params, ToolContext(None, org, None))
    assert denied_revoked.is_error is True
    assert "no longer available" in denied_revoked.content
    gateway_client.mcp_call_tool.assert_not_called()

    # Authorized async execution calls the gateway with org_id and formats text.
    gateway_client.mcp_call_tool.return_value = {
        "content": [{"type": "text", "text": "issue #1"}],
        "is_error": False,
    }
    with (
        patch(
            "ee.falcon_ai.mcp_tools._active_gateway_mcp_servers",
            return_value={"github": {"enabled": True}},
        ),
        patch(
            "agentcc.services.gateway_client.get_gateway_client",
            return_value=gateway_client,
        ),
    ):
        ok_result = await wrapper.async_execute(params, ToolContext(None, org, None))
    assert ok_result.is_error is False
    assert ok_result.content == "issue #1"
    gateway_client.mcp_call_tool.assert_called_once_with(
        org_id="org-live",
        name="github__list_issues",
        arguments={"repo": "future-agi"},
    )

    # Policy refusal where error is set even if is_error is False becomes ToolResult.error.
    gateway_client.mcp_call_tool.return_value = {
        "is_error": False,
        "error": "tool_call_blocked by org guardrail",
    }
    with (
        patch(
            "ee.falcon_ai.mcp_tools._active_gateway_mcp_servers",
            return_value={"github": {"enabled": True}},
        ),
        patch(
            "agentcc.services.gateway_client.get_gateway_client",
            return_value=gateway_client,
        ),
    ):
        blocked = wrapper.execute(params, ToolContext(None, org, None))
    assert blocked.is_error is True
    assert "tool_call_blocked" in blocked.content

    # GatewayClientError never leaks raw message/secrets to caller or logs.
    gateway_client.mcp_call_tool.side_effect = GatewayClientError(
        "upstream auth token-fixture-secret rejected", status_code=502
    )
    with (
        caplog.at_level(logging.WARNING, logger="ee.falcon_ai.mcp_tools"),
        patch(
            "ee.falcon_ai.mcp_tools._active_gateway_mcp_servers",
            return_value={"github": {"enabled": True}},
        ),
        patch(
            "agentcc.services.gateway_client.get_gateway_client",
            return_value=gateway_client,
        ),
    ):
        failed = wrapper.execute(params, ToolContext(None, org, None))
    assert failed.is_error is True
    assert "Gateway connector tool call failed." in failed.content
    assert "token-fixture-secret" not in failed.content
    assert "token-fixture-secret" not in caplog.text


def test_disambiguate_mcp_tool_names_keeps_colliding_falcon_and_gateway_tools_distinct():
    falcon_conn = SimpleNamespace(id="falcon-uuid-1", name="GitHub")
    falcon_tool = MCPToolWrapper(
        falcon_conn,
        {"name": "list_issues", "description": "Falcon", "inputSchema": {}},
    )
    gateway_tool = _fake_gateway_wrapper(
        server_id="github",
        server_name="GitHub",
        upstream_name="list_issues",
    )
    assert falcon_tool.name == gateway_tool.name
    disambiguated = disambiguate_mcp_tool_names([falcon_tool, gateway_tool])
    assert len({t.name for t in disambiguated}) == 2


def test_evaluator_offers_gateway_only_and_saved_falcon_connectors_with_write_filter():
    org_id = "00000000-0000-4000-8000-000000000010"
    fake_org = _fake_org(org_id)

    gw_read = _fake_gateway_wrapper(
        org_id=org_id,
        server_id="github-gw",
        server_name="GitHub",
        catalog_app_id="github",
        upstream_name="list_issues",
        gateway_tool_name="github-gw__list_issues",
        annotations={"readOnlyHint": True},
    )
    gw_write = _fake_gateway_wrapper(
        org_id=org_id,
        server_id="github-gw",
        server_name="GitHub",
        catalog_app_id="github",
        upstream_name="delete_issue",
        gateway_tool_name="github-gw__delete_issue",
        annotations={"readOnlyHint": False},
    )
    gw_unselected = _fake_gateway_wrapper(
        org_id=org_id,
        server_id="slack-gw",
        server_name="Slack",
        catalog_app_id="slack",
        upstream_name="list_channels",
        gateway_tool_name="slack-gw__list_channels",
        annotations={"readOnlyHint": True},
    )
    saved_falcon = MCPToolWrapper(
        SimpleNamespace(id="saved-falcon-uuid", name="Legacy Jira"),
        {
            "name": "get_ticket",
            "description": "Read ticket",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True},
        },
    )

    turns = []

    async def model_pass(client, messages, tools=None):
        turns.append(tools)
        yield {
            "choices": [
                {
                    "delta": {
                        "content": '{"result": "Pass", "reason": "Verified via connectors."}'
                    },
                    "finish_reason": "stop",
                }
            ]
        }

    evaluator = AgentEvaluator(
        rule_prompt="Check repository issues and saved ticket.",
        output_type="Pass/Fail",
        agent_mode="auto",
        organization_id=org_id,
        tools={"connectors": ["github", "saved-falcon-uuid"]},
    )
    with (
        patch.object(FalconLLMClient, "stream_completion", model_pass),
        patch.object(
            evaluator,
            "_build_tool_context",
            return_value=ToolContext(user=None, organization=fake_org, workspace=None),
        ),
        patch.object(
            evaluator,
            "_build_llm_override",
            return_value={"provider": "openai", "model": "test-model"},
        ),
        patch.object(evaluator, "_build_bound_kb_tool", return_value=(None, [])),
        patch(
            "accounts.models.organization.Organization.objects.get",
            return_value=fake_org,
        ),
        patch(
            "ee.falcon_ai.mcp_tools.load_mcp_tools",
            return_value=[saved_falcon],
        ),
        patch(
            "ee.falcon_ai.mcp_tools.load_gateway_mcp_tools",
            return_value=[gw_read, gw_write, gw_unselected],
        ),
    ):
        result = evaluator.run()

    assert result.eval_results[0]["data"]["result"] == "Pass"
    offered = {tool["function"]["name"] for tool in turns[0] or []}
    assert offered == {"mcp_github_list_issues", "mcp_legacy_jira_get_ticket"}


def test_falcon_chat_agent_loads_gateway_only_and_saved_falcon_tools():
    org = _fake_org("org-chat")
    gw_tool = _fake_gateway_wrapper(
        org_id="org-chat",
        server_id="linear",
        server_name="Linear",
        upstream_name="search_issues",
        gateway_tool_name="linear__search_issues",
        annotations={"readOnlyHint": True},
    )
    saved_falcon = MCPToolWrapper(
        SimpleNamespace(id="saved-falcon-id", name="Legacy Docs"),
        {
            "name": "read_doc",
            "description": "Read doc",
            "inputSchema": {"type": "object", "properties": {}},
        },
    )

    agent = SimpleNamespace(
        tool_context=ToolContext(user=None, organization=org, workspace=None)
    )
    with (
        patch("ee.falcon_ai.mcp_tools.load_mcp_tools", return_value=[saved_falcon]),
        patch(
            "ee.falcon_ai.mcp_tools.load_gateway_mcp_tools",
            return_value=[gw_tool],
        ),
    ):
        loaded = AgentLoop.__dict__["_load_mcp_tools_sync"].func(agent)

    names = [tool.name for tool in loaded]
    assert names == ["mcp_legacy_docs_read_doc", "mcp_linear_search_issues"]


def test_active_gateway_mcp_servers_filters_enabled_and_respects_mcp_toggle():
    from ee.falcon_ai.mcp_tools import _active_gateway_mcp_servers

    assert _active_gateway_mcp_servers("") == {}

    qs = MagicMock()
    qs.order_by.return_value.first.return_value = SimpleNamespace(
        mcp={
            "enabled": False,
            "servers": {"github": {"enabled": True}},
        }
    )
    with patch(
        "agentcc.models.org_config.AgentccOrgConfig.no_workspace_objects.filter",
        return_value=qs,
    ) as filt:
        assert _active_gateway_mcp_servers("org-1") == {}
        filt.assert_called_once_with(
            organization_id="org-1", is_active=True, deleted=False
        )

    qs.order_by.return_value.first.return_value = SimpleNamespace(
        mcp={
            "enabled": True,
            "servers": {
                "github": {"enabled": True, "catalog_ref": "github/official"},
                "disabled": {"enabled": False},
                "": {"enabled": True},
            },
        }
    )
    with patch(
        "agentcc.models.org_config.AgentccOrgConfig.no_workspace_objects.filter",
        return_value=qs,
    ):
        assert _active_gateway_mcp_servers("org-1") == {
            "github": {"enabled": True, "catalog_ref": "github/official"}
        }


def test_caller_has_gateway_org_access_enforces_user_org_and_workspace_checks():
    from ee.falcon_ai.mcp_tools import _caller_has_gateway_org_access

    org = _fake_org("org-1")
    user = SimpleNamespace(pk=42)
    workspace = SimpleNamespace(pk=99)

    assert _caller_has_gateway_org_access(None, user) is False
    assert _caller_has_gateway_org_access(org, SimpleNamespace(pk=None)) is False

    inactive_qs = MagicMock()
    inactive_qs.exists.return_value = False
    with patch("accounts.models.user.User.objects.filter", return_value=inactive_qs):
        assert _caller_has_gateway_org_access(org, user) is False

    active_qs = MagicMock()
    active_qs.exists.return_value = True
    with (
        patch("accounts.models.user.User.objects.filter", return_value=active_qs),
        patch(
            "sockets.org_scope.organization_membership_is_active",
            return_value=False,
        ),
    ):
        assert _caller_has_gateway_org_access(org, user) is False

    with (
        patch("accounts.models.user.User.objects.filter", return_value=active_qs),
        patch(
            "sockets.org_scope.organization_membership_is_active",
            return_value=True,
        ),
        patch(
            "ee.falcon_ai.tool_scope.workspace_access_allowed",
            return_value=False,
        ) as ws_check,
    ):
        assert _caller_has_gateway_org_access(org, user, workspace) is False
        ws_check.assert_called_once()

    with (
        patch("accounts.models.user.User.objects.filter", return_value=active_qs),
        patch(
            "sockets.org_scope.organization_membership_is_active",
            return_value=True,
        ),
        patch(
            "ee.falcon_ai.tool_scope.workspace_access_allowed",
            return_value=True,
        ),
    ):
        assert _caller_has_gateway_org_access(org, user, workspace) is True
        assert _caller_has_gateway_org_access(org, user, None) is True
