"""Docs tools report upstream failures as errors, not as successful results.

The real docs proxy runs against a mocked HTTP transport. Falcon marks a tool
call ``status=error`` exactly when the returned ToolResult has ``is_error``.
"""

import json
from types import SimpleNamespace

import httpx
import pytest

from ai_tools.base import ToolContext
from ai_tools.tools.docs import _proxy
from ai_tools.tools.docs.get_page import GetPageInput, GetPageTool
from ai_tools.tools.docs.search_docs import SearchDocsInput, SearchDocsTool

NO_MATCHES = "No documentation pages found for this query."
# A real context: every tool's execute checks it for foreground execution.
CONTEXT = ToolContext(user=None, organization=None, workspace=None)


def _text_result(text, is_error=False):
    result = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return {"jsonrpc": "2.0", "id": 2, "result": result}


@pytest.fixture
def docs_agent(monkeypatch):
    """Serve ``tools/call`` with whatever response the test sets."""
    reply = {}

    def handler(request):
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "result": {}},
                headers={"mcp-session-id": "sid-1"},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        return reply["response"]

    real_client = httpx.Client
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        _proxy.httpx,
        "Client",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    monkeypatch.setattr(_proxy, "_pool", _proxy.MCPSessionPool())
    monkeypatch.setattr(_proxy, "DOCS_AGENT_URL", "http://docs-agent:3002/mcp")

    def set_reply(response):
        reply["response"] = response

    return set_reply


def _sse(*messages):
    body = "".join(f"event: message\ndata: {json.dumps(m)}\n\n" for m in messages)
    return httpx.Response(
        200, content=body, headers={"content-type": "text/event-stream"}
    )


def _get_page():
    return GetPageTool().execute(GetPageInput(path="cookbook/no-such-guide"), CONTEXT)


def _search():
    return SearchDocsTool().execute(SearchDocsInput(query="tracing"), CONTEXT)


def test_page_tool_error_json_is_reported_as_error(docs_agent):
    docs_agent(httpx.Response(200, json=_text_result("Page not found", True)))

    result = _get_page()

    assert result.is_error is True
    assert "Page not found" in result.content


def test_page_tool_error_sse_is_reported_as_error(docs_agent):
    docs_agent(_sse(_text_result("Page not found", True)))

    result = _get_page()

    assert result.is_error is True
    assert "Page not found" in result.content


def test_search_jsonrpc_error_is_not_reported_as_no_matches(docs_agent):
    docs_agent(
        httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "error": {"code": -32603, "message": "Search index unavailable"},
            },
        )
    )

    result = _search()

    assert result.is_error is True
    assert NO_MATCHES not in result.content
    assert "Search index unavailable" in result.content


def test_search_reply_without_results_list_is_error(docs_agent):
    docs_agent(httpx.Response(200, json=_text_result(json.dumps({"total": 0}))))

    result = _search()

    assert result.is_error is True
    assert NO_MATCHES not in result.content


def test_search_with_empty_results_reports_no_matches(docs_agent):
    docs_agent(httpx.Response(200, json=_text_result(json.dumps({"results": []}))))

    result = _search()

    assert result.is_error is False
    assert result.content == NO_MATCHES


@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
def test_falcon_emits_error_status_for_failed_page_lookup(docs_agent, tool_context):
    from asgiref.sync import async_to_sync

    from ai_tools.registry import registry
    from ee.falcon_ai.agent import AgentLoop
    from tracer.tests._falcon_analysis import scripted_tool_stream

    docs_agent(httpx.Response(200, json=_text_result("Page not found", True)))
    tool = registry.get("get_docs_page")
    agent = AgentLoop(
        tool_context, SimpleNamespace(title="Docs request", context_summary="")
    )
    agent.llm_client.stream_completion = scripted_tool_stream(
        (tool.name, {"path": "cookbook/no-such-guide"})
    )
    events = []

    async def callback(event):
        events.append(event)

    async_to_sync(agent.run)(
        "Open the guide",
        [],
        callback,
        tools_override=[tool],
        system_prompt_override="Use the docs tool.",
        raise_on_stream_error=True,
    )
    [event] = [e["data"] for e in events if e["type"] == "tool_call_result"]
    assert event["tool_name"] == "get_docs_page"
    assert event["status"] == "error"


def test_sse_notification_before_reply_is_skipped(docs_agent):
    notification = {"jsonrpc": "2.0", "method": "notifications/progress"}
    docs_agent(_sse(notification, _text_result("# Tracing overview")))

    result = _get_page()

    assert result.is_error is False
    assert result.content == "# Tracing overview"
