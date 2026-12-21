"""Unit tests for per-tool timeout budgets and timeout error reporting."""

import asyncio
from types import SimpleNamespace

import pytest

from ai_tools.base import BaseTool, EmptyInput, ToolContext, ToolResult
from ee.falcon_ai.agent import (
    BUILTIN_TOOL_TIMEOUT_SECONDS,
    MCP_TOOL_TIMEOUT_SECONDS,
    AgentLoop,
    tool_timeout_seconds,
)


class _DefaultBudgetTool(BaseTool):
    name = "default_budget_tool"
    description = "Tool using the default timeout budget."
    category = "context"
    input_model = EmptyInput

    def execute(self, params, context: ToolContext) -> ToolResult:
        return ToolResult.ok("ok")


class _CustomBudgetTool(BaseTool):
    name = "custom_budget_tool"
    description = "Tool declaring its own timeout budget."
    category = "context"
    input_model = EmptyInput
    timeout_seconds = 0.05

    def execute(self, params, context: ToolContext) -> ToolResult:
        return ToolResult.ok("ok")


class _SlowMCPTool:
    name = "slow_mcp_tool"
    description = "Async MCP tool that exceeds its timeout budget."
    category = "mcp"
    input_model = EmptyInput
    timeout_seconds: float | None = None

    async def async_execute(self, params, context: ToolContext) -> ToolResult:
        await asyncio.sleep(5)
        return ToolResult.ok("unreachable")


class _CustomBudgetMCPTool(_SlowMCPTool):
    name = "custom_mcp_tool"
    timeout_seconds = 0.05


def _make_agent() -> AgentLoop:
    context = ToolContext(
        user=SimpleNamespace(id="user-1"),
        organization=SimpleNamespace(id="org-1"),
        workspace=SimpleNamespace(id="ws-1"),
    )
    return AgentLoop(context, conversation=SimpleNamespace(id="conv-1"))


def test_base_tool_timeout_seconds_default_and_override():
    assert BaseTool.timeout_seconds is None
    assert _DefaultBudgetTool().timeout_seconds is None
    assert _CustomBudgetTool().timeout_seconds == 0.05


def test_tool_timeout_seconds_resolution():
    assert (
        tool_timeout_seconds(_DefaultBudgetTool(), BUILTIN_TOOL_TIMEOUT_SECONDS)
        == BUILTIN_TOOL_TIMEOUT_SECONDS
    )
    assert (
        tool_timeout_seconds(_CustomBudgetTool(), BUILTIN_TOOL_TIMEOUT_SECONDS) == 0.05
    )
    assert (
        tool_timeout_seconds(SimpleNamespace(), MCP_TOOL_TIMEOUT_SECONDS)
        == MCP_TOOL_TIMEOUT_SECONDS
    )


@pytest.mark.asyncio
async def test_builtin_tool_timeout_uses_declared_budget_and_reports_it():
    agent = _make_agent()
    tool = _CustomBudgetTool()

    async def _hang(_tool, _args):
        await asyncio.sleep(5)
        return ToolResult.ok("unreachable")

    agent._execute_tool = _hang  # type: ignore[method-assign]
    content, is_error, _ = await agent._dispatch_builtin_tool(tool, tool.name, {})
    assert is_error is True
    assert content == "Tool 'custom_budget_tool' timed out after 0.05s"


@pytest.mark.asyncio
async def test_mcp_tool_timeout_reports_mcp_default_not_hardcoded_30s():
    agent = _make_agent()
    agent.MCP_TOOL_TIMEOUT_SECONDS = 0.05
    tool = _SlowMCPTool()

    content, is_error, _ = await agent._dispatch_mcp_tool(tool, tool.name, {})
    assert is_error is True
    assert content == "Tool 'slow_mcp_tool' timed out after 0.05s"
    assert "30s" not in content


@pytest.mark.asyncio
async def test_mcp_tool_timeout_honors_per_tool_declared_budget():
    agent = _make_agent()
    tool = _CustomBudgetMCPTool()

    content, is_error, _ = await agent._dispatch_mcp_tool(tool, tool.name, {})
    assert is_error is True
    assert content == "Tool 'custom_mcp_tool' timed out after 0.05s"
