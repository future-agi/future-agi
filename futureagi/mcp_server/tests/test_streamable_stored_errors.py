"""Error text stored in usage records for calls made over the streamable transport."""

from unittest.mock import AsyncMock

import pytest
from asgiref.sync import sync_to_async
from structlog.testing import capture_logs

from mcp_server import mcp_app
from mcp_server.api_executor import APIExecutionError, MCPRequestContext
from mcp_server.models.usage import MCPUsageRecord

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def bound_context(user, workspace):
    context = MCPRequestContext(
        user=user, organization=user.organization, workspace=workspace
    )
    token = mcp_app._request_context.set(context)
    yield context
    mcp_app._request_context.reset(token)


def _stored_records(user):
    return list(MCPUsageRecord.objects.filter(session__user=user))


@pytest.mark.parametrize(
    "error, expected",
    [
        (APIExecutionError("PRIVATE-DETAIL", status_code=500), "Tool execution failed"),
        (RuntimeError("PRIVATE-DETAIL"), "Tool execution failed"),
        (
            APIExecutionError("Name is required", status_code=400),
            "Name is required",
        ),
    ],
    ids=["api-5xx", "unexpected", "api-4xx"],
)
async def test_stored_error_message_for_a_failed_call(
    bound_context, user, monkeypatch, error, expected
):
    monkeypatch.setattr(mcp_app.executor, "execute", AsyncMock(side_effect=error))

    result = await mcp_app.call_generated_tool("whoami", {})

    assert result.isError is True
    records = await sync_to_async(_stored_records)(user)
    assert len(records) == 1
    assert records[0].response_status == "error"
    assert records[0].error_message == expected
    assert "PRIVATE-DETAIL" not in records[0].error_message


@pytest.mark.parametrize("status", [500, 400], ids=["api-5xx", "api-4xx"])
async def test_a_server_error_logs_only_the_tool_and_status(
    bound_context, monkeypatch, status
):
    error = APIExecutionError("PRIVATE-DETAIL", status_code=status)
    monkeypatch.setattr(mcp_app.executor, "execute", AsyncMock(side_effect=error))

    with capture_logs() as logs:
        await mcp_app.call_generated_tool("whoami", {})

    warnings = [e for e in logs if e["event"] == "mcp_generated_tool_server_error"]
    expected = {
        "event": "mcp_generated_tool_server_error",
        "tool": "whoami",
        "status": 500,
        "log_level": "warning",
    }
    assert warnings == ([expected] if status >= 500 else [])
    assert "PRIVATE-DETAIL" not in repr(logs)
