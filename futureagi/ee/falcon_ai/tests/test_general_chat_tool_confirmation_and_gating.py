"""Tests for general-chat confirmation gating, entitlement fail-closed, and flags."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import registry
from ee.falcon_ai.agent import (
    _CONFIRM_BEFORE_RUN_TOOLS,
    AgentLoop,
    _requires_turn_confirmation,
)
from ee.falcon_ai.modes import (
    _OUTSIDE_ATTEMPT_TOOLS,
    drop_unentitled_tools,
    load_tools_for_mode,
)
from ee.falcon_ai.tests.test_destructive_confirmation_gate import (
    _text_stream,
    _tool_call_stream,
)


class _EmptyInput(BaseModel):
    item_id: str = "item-1"


class _StubActionTool(BaseTool):
    category = "epoch"
    input_model = _EmptyInput
    annotations = {"readOnlyHint": False, "destructiveHint": False}

    def __init__(self, name: str):
        self.name = name
        self.description = f"Stub tool {name}"
        self.executed: list[str] = []

    def execute(self, params, context) -> ToolResult:
        self.executed.append(params.item_id)
        return ToolResult.ok(f"ran {self.name}")


@pytest.mark.parametrize("tool_name", sorted(_CONFIRM_BEFORE_RUN_TOOLS))
def test_high_impact_general_chat_tools_require_confirmation(tool_name):
    stub = _StubActionTool(tool_name)
    assert _requires_turn_confirmation(stub, outside_content=False) is True
    assert _requires_turn_confirmation(stub, outside_content=True) is True


def test_read_only_epoch_and_skill_tools_do_not_require_confirmation():
    for name in ("list_epochs", "get_epoch", "list_skills", "get_skill"):
        stub = _StubActionTool(name)
        stub.annotations = {"readOnlyHint": True, "destructiveHint": False}
        assert _requires_turn_confirmation(stub, outside_content=False) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name",
    [
        "discard_evidence_import",
        "open_epoch_candidate_pull_request",
        "publish_skill",
        "set_skill_label",
        "launch_epoch",
    ],
)
async def test_agent_loop_suspends_then_executes_after_confirmation(tool_name):
    tool = _StubActionTool(tool_name)
    conversation = SimpleNamespace(id="conv-1", metadata={})
    llm = SimpleNamespace(
        stream_chat=AsyncMock(
            side_effect=[
                _tool_call_stream("call-1", tool_name, {"item_id": "abc"})(),
                _text_stream("Please confirm.")(),
                _tool_call_stream("call-2", tool_name, {"item_id": "abc"})(),
                _text_stream("Done.")(),
            ]
        )
    )
    loop = AgentLoop(
        llm_client=llm,
        tool_context=ToolContext(
            user=SimpleNamespace(id="user-1"),
            organization=SimpleNamespace(id=uuid.uuid4()),
            workspace=SimpleNamespace(id=uuid.uuid4()),
            support_session=False,
        ),
        conversation=conversation,
    )

    # First turn: suspended for confirmation, never executed.
    await loop.run(
        messages=[{"role": "user", "content": f"Run {tool_name}"}],
        tools_override=[tool],
    )
    assert tool.executed == []

    # Second turn: explicit confirmation executes the tool.
    await loop.run(
        messages=[{"role": "user", "content": "Yes, confirm and proceed"}],
        tools_override=[tool],
    )
    assert tool.executed == ["abc"]


def test_drop_unentitled_tools_hides_all_entitled_tools_on_service_failure(
    monkeypatch, settings
):
    settings.AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED = True

    def _boom(*_args, **_kwargs):
        raise RuntimeError("entitlement service unavailable")

    monkeypatch.setattr("ee.falcon_ai.modes.check_ee_feature", _boom)
    all_general = load_tools_for_mode("general")
    entitled_names = {
        t.name
        for t in all_general
        if getattr(getattr(t, "generated", None), "entitlement", None) is not None
    }
    assert entitled_names

    kept_names = {
        t.name
        for t in drop_unentitled_tools(
            all_general, SimpleNamespace(id=uuid.uuid4())
        )
    }
    assert entitled_names.isdisjoint(kept_names)
    assert {"list_evidence_imports", "list_skills"} <= kept_names


@pytest.mark.parametrize("enabled", [False, True])
def test_outside_attempt_tools_follow_feature_flag(monkeypatch, settings, enabled):
    settings.AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED = enabled
    monkeypatch.setattr(
        "ee.falcon_ai.modes.check_ee_feature", lambda *_args, **_kwargs: None
    )
    all_general = load_tools_for_mode("general")
    kept_names = {
        t.name
        for t in drop_unentitled_tools(
            all_general, SimpleNamespace(id=uuid.uuid4())
        )
    }
    for name in _OUTSIDE_ATTEMPT_TOOLS:
        if registry.get(name) is not None:
            assert (name in kept_names) is enabled


@pytest.mark.parametrize(
    "tool_name",
    [
        "discard_evidence_import",
        "launch_epoch",
        "open_epoch_candidate_pull_request",
        "publish_skill",
    ],
)
def test_support_session_refuses_mutating_epoch_and_skill_tools(tool_name):
    tool = registry.get(tool_name)
    assert tool is not None
    ctx = ToolContext(
        user=SimpleNamespace(id="user-1"),
        organization=SimpleNamespace(id=uuid.uuid4()),
        workspace=SimpleNamespace(id=uuid.uuid4()),
        support_session=True,
    )
    result = tool.execute({}, ctx)
    assert result.is_error
    assert result.error_code == "PERMISSION_DENIED"
    assert result.data == {"code": "support_session"}
