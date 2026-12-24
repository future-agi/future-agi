"""Unit tests for the shared ee.agent_runtime surface and ToolContext sentinel."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

import ee.agent_runtime as agent_runtime
from ai_tools.base import ToolContext
from ee.agent_runtime import unauthenticated_tool_context
from ee.falcon_ai.agent import AgentLoop as FalconAgentLoop


@pytest.mark.unit
def test_agent_runtime_exports_falcon_agent_loop():
    from ee.agent_runtime import AgentLoop

    assert AgentLoop is FalconAgentLoop


@pytest.mark.unit
def test_agent_runtime_reflects_backwards_compatible_falcon_agent_patches():
    sentinel = object()
    with patch("ee.falcon_ai.agent.AgentLoop", sentinel):
        from ee.agent_runtime import AgentLoop

        assert AgentLoop is sentinel


@pytest.mark.unit
def test_agent_runtime_unknown_attribute_raises():
    with pytest.raises(AttributeError):
        _ = agent_runtime.DoesNotExist


@pytest.mark.unit
def test_unauthenticated_tool_context_sentinel():
    ctx = ToolContext.unauthenticated()
    assert ctx.user is None
    assert ctx.organization is None
    assert ctx.workspace is None
    assert ctx.is_authenticated is False
    assert unauthenticated_tool_context() == ctx

    authed = ToolContext(
        user=SimpleNamespace(id="u-1"),
        organization=SimpleNamespace(id="o-1"),
        workspace=None,
    )
    assert authed.is_authenticated is True
