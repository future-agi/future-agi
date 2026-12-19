"""Runtime enforcement refusing streaming HTTP responses in MCP tool execution."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.signals import request_finished
from django.db import close_old_connections
from django.http import HttpResponse, StreamingHttpResponse

from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
    _refuse_streaming_response,
)
from mcp_server.generated_registry import GeneratedTool


@pytest.fixture(autouse=True)
def _isolate_request_finished_db_signal():
    # StreamingHttpResponse.close() emits Django's request_finished signal,
    # which runs django.db.close_old_connections(). When an earlier django_db
    # test on the same pytest worker leaves a DB connection open, checking
    # autocommit trips pytest-django's active DB blocker in these unit tests.
    request_finished.disconnect(close_old_connections)
    try:
        yield
    finally:
        request_finished.connect(close_old_connections)


def _dummy_tool() -> GeneratedTool:
    return GeneratedTool(
        name="stream_test_tool",
        description="Test tool",
        group="test",
        input_schema={"type": "object", "properties": {}},
        annotations={"readOnlyHint": True},
        request={"method": "GET", "path": "/api/stream-test/", "parameters": {}},
        response={},
        source={},
    )


def test_refuse_streaming_response_closes_and_raises_406() -> None:
    closed = False

    class TrackedStream(StreamingHttpResponse):
        def close(self) -> None:
            nonlocal closed
            closed = True
            super().close()

    resp = TrackedStream(
        iter([b"chunk-1", b"chunk-2"]), content_type="text/event-stream"
    )
    with pytest.raises(APIExecutionError) as exc_info:
        _refuse_streaming_response(resp)

    assert exc_info.value.status_code == 406
    assert "Streaming responses are not supported" in str(exc_info.value)
    assert closed is True


def test_normalize_response_refuses_streaming_http_response() -> None:
    resp = StreamingHttpResponse(
        iter([b"data: hi\n\n"]), content_type="text/event-stream"
    )
    with pytest.raises(APIExecutionError) as exc_info:
        DjangoAPIExecutor._normalize_response(_dummy_tool(), resp, {})
    assert exc_info.value.status_code == 406


def test_normalize_response_still_handles_standard_http_response() -> None:
    resp = HttpResponse('{"ok": true}', content_type="application/json", status=200)
    assert DjangoAPIExecutor._normalize_response(_dummy_tool(), resp, {}) == {
        "ok": True
    }


def test_execute_sync_refuses_streaming_view_at_runtime() -> None:
    executor = DjangoAPIExecutor()
    tool = _dummy_tool()
    closed = False

    class TrackedStream(StreamingHttpResponse):
        def close(self) -> None:
            nonlocal closed
            closed = True
            super().close()

    def streaming_view(request, *args, **kwargs):
        return TrackedStream(iter([b"part"]), content_type="text/event-stream")

    context = MCPRequestContext(
        user=SimpleNamespace(id="u-1", is_authenticated=True),
        organization=SimpleNamespace(id="org-1"),
        workspace=SimpleNamespace(id="ws-1", organization_id="org-1"),
        api_key=SimpleNamespace(id="k-1"),
    )
    match = SimpleNamespace(func=streaming_view, args=(), kwargs={})

    def fake_set_workspace(self_auth, request, user):
        request.workspace = context.workspace
        request.organization = context.organization

    with (
        patch.object(executor, "_require_tenant_access"),
        patch.object(executor, "_require_authenticated_tenant"),
        patch(
            "mcp_server.api_executor.APIKeyAuthentication._set_workspace_context",
            fake_set_workspace,
        ),
        patch(
            "ee.usage.middleware.rate_limit.check_org_api_rate_limit",
            return_value=None,
        ),
        patch("mcp_server.api_executor.resolve", return_value=match),
        patch("accounts.middleware.require_2fa.enforce_org_2fa_for_request"),
        patch("mcp_server.api_executor.force_authenticate"),
    ):
        with pytest.raises(APIExecutionError) as exc_info:
            executor.execute_sync(tool, {}, context)

    assert exc_info.value.status_code == 406
    assert closed is True
