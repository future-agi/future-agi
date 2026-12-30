"""Exercise the restricted executor and bound tools independently of worker readiness."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from asgiref.sync import async_to_sync

from ai_tools.base import ToolContext
from ai_tools.registry import registry
from tracer.tests._falcon_analysis import (
    scripted_tool_stream,
)
from tracer.tests._falcon_hold import HOLD_MESSAGE

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]


def test_tools_override_skips_mcp_connector_loading_and_enforces_mixed_turn(
    observe_project, monkeypatch
):
    import ee.falcon_ai.agent as agent_mod
    from ee.falcon_ai.agent import AgentLoop

    monkeypatch.setattr(agent_mod, "workspace_access_allowed", lambda *a, **k: True)

    project = observe_project
    ctx = ToolContext(
        project.workspace.created_by, project.organization, project.workspace
    )
    allowed = registry.get("list_projects")
    disallowed = registry.get("analyze_project_traces")
    assert allowed is not None and disallowed is not None

    allowed_calls: list[dict] = []
    disallowed_calls: list[dict] = []

    def fake_allowed_run(params, tool_ctx):
        allowed_calls.append(dict(params))
        return SimpleNamespace(
            is_error=False,
            content='{"projects": []}',
            data={"projects": []},
            error_code=None,
            to_llm_message=lambda: '{"projects": []}',
        )

    def fake_disallowed_run(params, tool_ctx):
        disallowed_calls.append(dict(params))
        raise AssertionError("disallowed tool must not execute")

    monkeypatch.setattr(allowed, "run", fake_allowed_run)
    monkeypatch.setattr(allowed, "execute", fake_allowed_run)
    monkeypatch.setattr(disallowed, "run", fake_disallowed_run)
    monkeypatch.setattr(disallowed, "execute", fake_disallowed_run)

    agent = AgentLoop(
        ctx, SimpleNamespace(title="Restricted tool list", context_summary="")
    )
    load_mcp = AsyncMock(return_value=[])
    monkeypatch.setattr(agent, "_load_mcp_tools", load_mcp)
    monkeypatch.setattr(
        agent.llm_client,
        "stream_completion",
        Mock(
            side_effect=scripted_tool_stream(
                (allowed.name, {}),
                (disallowed.name, {"project_id": str(project.pk)}),
            )
        ),
    )

    async_to_sync(agent.run)(
        user_message="Run allowed and disallowed tools",
        history_messages=[],
        send_callback=AsyncMock(),
        system_prompt_override="Use only allowed tools.",
        tools_override=[allowed],
        raise_on_stream_error=True,
    )

    load_mcp.assert_not_awaited()
    assert len(allowed_calls) == 1
    assert disallowed_calls == []


@pytest.mark.django_db(transaction=True)
def test_interactive_tool_event_reports_refusal_without_promising_results(
    observe_project, user, monkeypatch
):
    from ee.falcon_ai.agent import AgentLoop

    project = observe_project
    tool = registry.get("analyze_project_traces")
    ctx = ToolContext(user, project.organization, project.workspace)
    agent = AgentLoop(ctx, SimpleNamespace(title="Trace request", context_summary=""))
    callback = AsyncMock()
    enqueue = Mock(side_effect=AssertionError("Held producer enqueued a job"))
    monkeypatch.setattr(
        "tracer.tasks.error_analysis.analyze_traces_on_demand.delay", enqueue
    )
    monkeypatch.setattr(
        agent.llm_client,
        "stream_completion",
        scripted_tool_stream((tool.name, {"project_id": str(project.pk)})),
    )
    async_to_sync(agent.run)(
        "Analyze the project",
        [],
        callback,
        tools_override=[tool],
        system_prompt_override="Use the analysis tool.",
        raise_on_stream_error=True,
    )
    [event] = [
        call.args[0]["data"]
        for call in callback.await_args_list
        if call.args[0]["type"] == "tool_call_result"
    ]
    assert event["tool_name"] == tool.name and event["status"] == "error"
    assert (
        HOLD_MESSAGE in event["result_summary"] and HOLD_MESSAGE in event["result_full"]
    )
    enqueue.assert_not_called()
