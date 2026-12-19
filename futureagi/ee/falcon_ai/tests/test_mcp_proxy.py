
import asyncio
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import httpx

import ee.falcon_ai.mcp_proxy as mcp_proxy_module
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy


class FakeSpan:
    def __init__(self, span_id):
        self.span_id = span_id
        self.status = None

    def get_span_context(self):
        return SimpleNamespace(
            is_valid=True,
            span_id=self.span_id,
        )

    def set_status(self, status):
        self.status = status


class FakeTracer:
    def start_as_current_span(self, name, **kwargs):
        assert kwargs == {
            'record_exception': False,
            'set_status_on_exception': False,
        }
        return nullcontext()


def install_fake_telemetry(monkeypatch, span_ids=(101, 202, 303)):
    tracer = FakeTracer()
    created_spans = []
    next_span = iter(span_ids)

    @contextmanager
    def fake_span_context(span):
        yield span

    def fake_create_tool_span(tracer_arg, name, *, tool_name=None, **attributes):
        assert attributes.pop('record_exception') is False
        assert attributes.pop('set_status_on_exception') is False
        span = FakeSpan(next(next_span))
        created_spans.append((span, attributes))
        return fake_span_context(span)

    monkeypatch.setattr(
        MCPConnectorProxy,
        "_get_telemetry_tracer",
        lambda self: tracer,
    )
    monkeypatch.setattr(
        mcp_proxy_module,
        "create_tool_span",
        fake_create_tool_span,
    )
    return created_spans


def make_connector():
    return SimpleNamespace(
        name="test-connector",
        discovered_tools=[
            {"name": "search", "annotations": {"readOnlyHint": True}},
        ],
    )


def make_success_response():
    return {
        "result": {
            "content": [
                {"type": "text", "text": "tool succeeded"}
            ]
        }
    }


def make_http_error(status_code):
    request = httpx.Request("POST", "https://example.com/mcp")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError(
        f"HTTP {status_code}",
        request=request,
        response=response,
    )


def test_async_retry_links_failed_attempt_and_records_status(monkeypatch):
    created_spans = install_fake_telemetry(monkeypatch)
    proxy = MCPConnectorProxy()
    connector = make_connector()
    calls = []

    monkeypatch.setattr(proxy, "_build_headers", lambda connector, **kwargs: {})

    async def fake_post(connector, payload, headers, **kwargs):
        calls.append(payload)
        if len(calls) == 1:
            raise httpx.TimeoutException("first attempt timed out")
        return "https://example.com/mcp", make_success_response()

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(proxy, "_async_post_with_fallback_attempt", fake_post)
    monkeypatch.setattr(mcp_proxy_module.asyncio, "sleep", no_sleep)

    result = asyncio.run(
        proxy.execute_tool(connector, "search", {"query": "test"})
    )

    assert result == {
        "content": "tool succeeded",
        "is_error": False,
    }
    assert len(calls) == 2
    assert len(created_spans) == 2

    failed_span, failed_attributes = created_spans[0]
    retry_span, retry_attributes = created_spans[1]

    assert failed_attributes == {}
    assert retry_attributes["fi.tool.retry_of"] == format(
        failed_span.span_id, "016x"
    )
    assert failed_span.status.status_code == mcp_proxy_module.StatusCode.ERROR
    assert retry_span.status.status_code == mcp_proxy_module.StatusCode.OK


def test_sync_retry_links_failed_attempt_and_records_status(monkeypatch):
    created_spans = install_fake_telemetry(monkeypatch)
    proxy = MCPConnectorProxy()
    connector = make_connector()
    calls = []

    monkeypatch.setattr(proxy, "_build_headers", lambda connector, **kwargs: {})
    monkeypatch.setattr(mcp_proxy_module.time, "sleep", lambda seconds: None)

    def fake_post(connector, payload, headers, **kwargs):
        calls.append(payload)
        if len(calls) == 1:
            raise httpx.TimeoutException("first attempt timed out")
        return "https://example.com/mcp", make_success_response()

    monkeypatch.setattr(proxy, "_post_with_fallback_attempt", fake_post)

    result = proxy.execute_tool_sync(
        connector, "search", {"query": "test"}
    )

    assert result == {
        "content": "tool succeeded",
        "is_error": False,
    }
    assert len(calls) == 2
    assert len(created_spans) == 2

    failed_span, _ = created_spans[0]
    retry_span, retry_attributes = created_spans[1]

    assert retry_attributes["fi.tool.retry_of"] == format(
        failed_span.span_id, "016x"
    )
    assert failed_span.status.status_code == mcp_proxy_module.StatusCode.ERROR
    assert retry_span.status.status_code == mcp_proxy_module.StatusCode.OK


def test_async_does_not_retry_http_4xx(monkeypatch):
    created_spans = install_fake_telemetry(monkeypatch)
    proxy = MCPConnectorProxy()
    connector = make_connector()
    calls = []

    monkeypatch.setattr(proxy, "_build_headers", lambda connector, **kwargs: {})

    async def fake_post(connector, payload, headers, **kwargs):
        calls.append(payload)
        raise make_http_error(400)

    monkeypatch.setattr(proxy, "_async_post_with_fallback_attempt", fake_post)

    result = asyncio.run(
        proxy.execute_tool(connector, "search", {"query": "test"})
    )

    assert result["is_error"] is True
    assert result["content"] == "MCP tool call failed"
    assert len(calls) == 1
    assert len(created_spans) == 1
    assert (
        created_spans[0][0].status.status_code
        == mcp_proxy_module.StatusCode.ERROR
    )


def test_sync_does_not_retry_http_4xx(monkeypatch):
    created_spans = install_fake_telemetry(monkeypatch)
    proxy = MCPConnectorProxy()
    connector = make_connector()
    calls = []

    monkeypatch.setattr(proxy, "_build_headers", lambda connector, **kwargs: {})

    def fake_post(connector, payload, headers, **kwargs):
        calls.append(payload)
        raise make_http_error(400)

    monkeypatch.setattr(proxy, "_post_with_fallback_attempt", fake_post)

    result = proxy.execute_tool_sync(
        connector, "search", {"query": "test"}
    )

    assert result["is_error"] is True
    assert result["content"] == "MCP tool call failed"
    assert len(calls) == 1
    assert len(created_spans) == 1
    assert (
        created_spans[0][0].status.status_code
        == mcp_proxy_module.StatusCode.ERROR
    )
def test_async_tool_call_survives_telemetry_context_failure(monkeypatch):
    proxy = MCPConnectorProxy()
    connector = make_connector()
    calls = []

    class BrokenContext:
        def __enter__(self):
            raise RuntimeError("telemetry unavailable")

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        MCPConnectorProxy,
        "_get_telemetry_tracer",
        lambda self: FakeTracer(),
    )
    monkeypatch.setattr(
        mcp_proxy_module,
        "create_tool_span",
        lambda *args, **kwargs: BrokenContext(),
    )
    monkeypatch.setattr(proxy, "_build_headers", lambda connector, **kwargs: {})

    async def fake_post(connector, payload, headers, **kwargs):
        calls.append(payload)
        return "https://example.com/mcp", make_success_response()

    monkeypatch.setattr(proxy, "_async_post_with_fallback_attempt", fake_post)

    result = asyncio.run(
        proxy.execute_tool(connector, "search", {"query": "test"})
    )

    assert result == {"content": "tool succeeded", "is_error": False}
    assert len(calls) == 1


def test_sync_tool_call_survives_telemetry_context_failure(monkeypatch):
    proxy = MCPConnectorProxy()
    connector = make_connector()
    calls = []

    class BrokenContext:
        def __enter__(self):
            raise RuntimeError("telemetry unavailable")

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        MCPConnectorProxy,
        "_get_telemetry_tracer",
        lambda self: FakeTracer(),
    )
    monkeypatch.setattr(
        mcp_proxy_module,
        "create_tool_span",
        lambda *args, **kwargs: BrokenContext(),
    )
    monkeypatch.setattr(proxy, "_build_headers", lambda connector, **kwargs: {})

    def fake_post(connector, payload, headers, **kwargs):
        calls.append(payload)
        return "https://example.com/mcp", make_success_response()

    monkeypatch.setattr(proxy, "_post_with_fallback_attempt", fake_post)

    result = proxy.execute_tool_sync(
        connector, "search", {"query": "test"}
    )

    assert result == {"content": "tool succeeded", "is_error": False}
    assert len(calls) == 1

def test_async_stops_after_three_failed_attempts(monkeypatch):
    created_spans = install_fake_telemetry(monkeypatch)
    proxy = MCPConnectorProxy()
    connector = make_connector()
    calls = []

    monkeypatch.setattr(proxy, "_build_headers", lambda connector, **kwargs: {})

    async def fake_post(connector, payload, headers, **kwargs):
        calls.append(payload)
        raise httpx.TimeoutException("request timed out")

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(proxy, "_async_post_with_fallback_attempt", fake_post)
    monkeypatch.setattr(mcp_proxy_module.asyncio, "sleep", no_sleep)

    result = asyncio.run(
        proxy.execute_tool(connector, "search", {"query": "test"})
    )

    assert result["is_error"] is True
    assert mcp_proxy_module.AMBIGUOUS_OUTCOME_ERROR in result["content"]
    assert len(calls) == 3
    assert len(created_spans) == 3

    first_span, first_attributes = created_spans[0]
    second_span, second_attributes = created_spans[1]
    third_span, third_attributes = created_spans[2]

    assert first_attributes == {}
    assert second_attributes["fi.tool.retry_of"] == format(
        first_span.span_id, "016x"
    )
    assert third_attributes["fi.tool.retry_of"] == format(
        second_span.span_id, "016x"
    )

    for span, _ in created_spans:
        assert span.status.status_code == mcp_proxy_module.StatusCode.ERROR


def test_sync_stops_after_three_failed_attempts(monkeypatch):
    created_spans = install_fake_telemetry(monkeypatch)
    proxy = MCPConnectorProxy()
    connector = make_connector()
    calls = []

    monkeypatch.setattr(proxy, "_build_headers", lambda connector, **kwargs: {})
    monkeypatch.setattr(mcp_proxy_module.time, "sleep", lambda seconds: None)

    def fake_post(connector, payload, headers, **kwargs):
        calls.append(payload)
        raise httpx.TimeoutException("request timed out")

    monkeypatch.setattr(proxy, "_post_with_fallback_attempt", fake_post)

    result = proxy.execute_tool_sync(
        connector, "search", {"query": "test"}
    )

    assert result["is_error"] is True
    assert mcp_proxy_module.AMBIGUOUS_OUTCOME_ERROR in result["content"]
    assert len(calls) == 3
    assert len(created_spans) == 3

    first_span, first_attributes = created_spans[0]
    second_span, second_attributes = created_spans[1]
    third_span, third_attributes = created_spans[2]

    assert first_attributes == {}
    assert second_attributes["fi.tool.retry_of"] == format(
        first_span.span_id, "016x"
    )
    assert third_attributes["fi.tool.retry_of"] == format(
        second_span.span_id, "016x"
    )

    for span, _ in created_spans:
        assert span.status.status_code == mcp_proxy_module.StatusCode.ERROR
