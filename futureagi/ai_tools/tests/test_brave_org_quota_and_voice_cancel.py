"""Tests for per-org Brave Search quota isolation and voice workflow cancellation propagation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from ai_tools.base import ToolContext
from ai_tools.tools.web import brave_search
from ai_tools.tools.web.brave_search import BraveSearchInput, BraveSearchTool


def test_brave_search_enforces_per_org_quota_without_starving_other_orgs(monkeypatch):
    """Org A exhausting its 1-request allowance cannot starve Org B's search."""
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "test-brave-key")
    monkeypatch.setenv("BRAVE_SEARCH_ORG_QUOTA_LIMIT", "1")
    monkeypatch.setenv("BRAVE_SEARCH_ORG_QUOTA_WINDOW_SECONDS", "60")
    monkeypatch.setenv("BRAVE_SEARCH_USE_LLM_CONTEXT", "false")

    store: dict[str, int] = {}

    class _FakeCache:
        def add(self, key, value, timeout=None):
            if key not in store:
                store[key] = value
                return True
            return False

        def incr(self, key):
            store[key] = store.get(key, 0) + 1
            return store[key]

    http_calls: list[str] = []

    def _fake_request_json(self, url, headers, query_params):
        http_calls.append(query_params["q"])
        return {
            "web": {
                "results": [
                    {
                        "title": f"Result for {query_params['q']}",
                        "url": "https://example.com/result",
                        "description": "Snippet",
                    }
                ]
            }
        }

    tool = BraveSearchTool()
    ctx_a = ToolContext(
        user=SimpleNamespace(id="user-a"),
        organization=SimpleNamespace(id="org-a"),
        workspace=None,
    )
    ctx_b = ToolContext(
        user=SimpleNamespace(id="user-b"),
        organization=SimpleNamespace(id="org-b"),
        workspace=None,
    )

    with (
        patch("django.core.cache.cache", _FakeCache()),
        patch.object(BraveSearchTool, "_request_json", _fake_request_json),
    ):
        first_a = tool.execute(BraveSearchInput(query="claim one"), ctx_a)
        second_a = tool.execute(BraveSearchInput(query="claim two"), ctx_a)
        first_b = tool.execute(BraveSearchInput(query="org b claim"), ctx_b)

    assert first_a.is_error is False
    assert second_a.is_error is True
    assert second_a.error_code == "RATE_LIMITED"
    assert first_b.is_error is False
    assert http_calls == ["claim one", "org b claim"]


def test_brave_search_llm_context_rate_limit_does_not_fall_back_to_web_search(
    monkeypatch,
):
    """When LLM Context quota is exhausted, no fallback web search HTTP call is made."""
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "test-brave-key")
    monkeypatch.setenv("BRAVE_SEARCH_USE_LLM_CONTEXT", "true")

    tool = BraveSearchTool()
    ctx = ToolContext(
        user=SimpleNamespace(id="user-1"),
        organization=SimpleNamespace(id="org-limited"),
        workspace=None,
    )

    with (
        patch.object(brave_search, "_consume_org_brave_quota", return_value=False),
        patch.object(BraveSearchTool, "_request_json") as mock_req,
    ):
        result = tool.execute(BraveSearchInput(query="test query"), ctx)

    assert result.is_error is True
    assert result.error_code == "RATE_LIMITED"
    mock_req.assert_not_called()


def test_voice_workflow_fail_propagates_cancellation_during_cleanup():
    """Cancellation arriving during _fail() cleanup routes to _handle_cancellation (CANCELLED)."""
    from ee.voice.temporal.workflows.call_execution_workflow import (
        CallExecutionWorkflow,
    )

    wf = CallExecutionWorkflow()
    wf._call_id = "call-1"
    wf._provider_call_id = "prov-1"
    wf._slot_granted = False
    wf._slot_requested = False
    wf._slot_released = True
    wf._phone_requested = False
    wf._phone_number_id = None
    wf._phone_released = True
    wf._provider = "vapi"
    wf._client_provider = None
    wf._is_outbound = True
    wf._initiate_provider_data = {}
    wf._result_provider_config = {}

    cancelled_output = SimpleNamespace(status="CANCELLED", call_id="call-1")
    wf._handle_cancellation = AsyncMock(return_value=cancelled_output)

    wf_input = SimpleNamespace(
        call_id="call-1",
        test_execution_id="exec-1",
        test_workflow_id="wf-parent-1",
    )

    async def _fake_execute_activity(name, *args, **kwargs):
        if name == "update_call_status":
            raise asyncio.CancelledError()
        return None

    with (
        patch(
            "ee.voice.temporal.workflows.call_execution_workflow.workflow.execute_activity",
            side_effect=_fake_execute_activity,
        ),
        patch(
            "ee.voice.temporal.workflows.call_execution_workflow.workflow.patched",
            return_value=False,
        ),
        patch(
            "ee.voice.temporal.workflows.call_execution_workflow.workflow.logger",
            MagicMock(),
        ),
    ):
        outcome = asyncio.run(wf._fail(wf_input, "boom", result_storage_failed=True))

    assert outcome is cancelled_output
    wf._handle_cancellation.assert_awaited_once_with(wf_input)
