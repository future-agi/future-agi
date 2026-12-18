"""Unit tests for OME-177: Falcon AI raw tool error masking.

Asserts that raw SQL/database/traceback exception text never appears in
ToolResult.error returned by AgentLoop._execute_tool / _sanitize_tool_exception,
while user-facing validation and schema-hint errors remain actionable and full
exception details are still logged server-side.
"""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError, OperationalError

pytestmark = pytest.mark.unit


def _make_agent():
    from ee.falcon_ai.agent import AgentLoop

    agent = AgentLoop.__new__(AgentLoop)
    agent.tool_context = SimpleNamespace(
        background_analysis=None,
        interactive_falcon_socket=False,
        user=None,
        organization=None,
        workspace=None,
    )
    return agent


def test_operational_error_masks_raw_sql():
    agent = _make_agent()
    exc = OperationalError(
        "FATAL: password authentication failed; SELECT * FROM accounts_user WHERE org_id = 42"
    )
    result = agent._sanitize_tool_exception(exc)

    assert result.is_error is True
    assert result.error_code == "DATABASE_ERROR"
    assert "SELECT" not in result.content
    assert "accounts_user" not in result.content
    assert "password authentication" not in result.content


def test_database_error_masks_relation_details():
    agent = _make_agent()
    exc = DatabaseError(
        'relation "secret_billing_ledger" does not exist\nLINE 1: SELECT * FROM secret_billing_ledger'
    )
    result = agent._sanitize_tool_exception(exc)

    assert result.is_error is True
    assert result.error_code == "DATABASE_ERROR"
    assert "secret_billing_ledger" not in result.content
    assert "LINE 1" not in result.content


def test_unexpected_exception_masks_traceback_and_internals():
    agent = _make_agent()
    exc = RuntimeError(
        'Traceback (most recent call last):\n  File "/srv/futureagi/secret.py", line 99, in boom\nKeyError: "internal_token"'
    )
    result = agent._sanitize_tool_exception(exc)

    assert result.is_error is True
    assert result.error_code == "TOOL_EXECUTION_ERROR"
    assert "Traceback" not in result.content
    assert "/srv/futureagi/secret.py" not in result.content
    assert "internal_token" not in result.content


def test_schema_hint_error_remains_actionable():
    agent = _make_agent()
    exc = ValueError(
        'dataset_id Field required\n\nExpected schema: {"dataset_id": "string"}'
    )
    result = agent._sanitize_tool_exception(exc)

    assert result.is_error is True
    assert result.error_code == "VALIDATION_ERROR"
    assert "Expected schema:" in result.content
    assert "dataset_id" in result.content


def test_plain_value_error_remains_actionable():
    agent = _make_agent()
    exc = ValueError("dataset_id must be a valid UUID")
    result = agent._sanitize_tool_exception(exc)

    assert result.is_error is True
    assert result.error_code == "VALIDATION_ERROR"
    assert "dataset_id must be a valid UUID" in result.content


def test_value_error_with_raw_sql_is_still_masked():
    agent = _make_agent()
    exc = ValueError("Failed query: SELECT * FROM accounts_user WHERE id = 1")
    result = agent._sanitize_tool_exception(exc)

    assert result.is_error is True
    assert result.error_code == "TOOL_EXECUTION_ERROR"
    assert "SELECT" not in result.content
    assert "accounts_user" not in result.content


def test_execute_tool_logs_full_error_and_returns_masked_result():
    from ee.falcon_ai import agent as agent_mod

    agent = _make_agent()
    raw_sql_err = "OperationalError: SELECT secret_col FROM private_table"

    class _BoomTool:
        name = "query_metrics"

        def run(self, params, context):
            raise OperationalError(raw_sql_err)

    mock_logger = MagicMock()
    # Call the underlying sync function wrapped by @database_sync_to_async
    sync_fn = (
        agent._execute_db_tool.__wrapped__
        if hasattr(agent._execute_db_tool, "__wrapped__")
        else agent._execute_db_tool.func
    )

    with (
        patch.object(agent_mod, "authenticated_tool_scope", return_value=nullcontext()),
        patch.object(agent_mod, "logger", mock_logger),
        patch("ee.falcon_ai._compat.background_tool_denial", return_value=None),
    ):
        result = sync_fn(agent, _BoomTool(), {})

    assert result.is_error is True
    assert result.error_code == "DATABASE_ERROR"
    assert "secret_col" not in result.content
    assert "private_table" not in result.content
    mock_logger.error.assert_called_once()
    assert raw_sql_err in mock_logger.error.call_args.kwargs["error"]


def test_base_tool_run_masks_integrity_error_and_maps_internal_error():
    from django.db import IntegrityError
    from pydantic import BaseModel

    from ai_tools.base import BaseTool, ToolContext

    class _EmptyInput(BaseModel):
        pass

    class _FailingTool(BaseTool):
        name = "failing_native_tool"
        description = "Synthetic failing native tool."
        category = "test"
        input_model = _EmptyInput

        def execute(self, params, context):
            raise IntegrityError(
                'duplicate key value violates unique constraint "uniq_ws_key"\n'
                "DETAIL: Key (workspace_id, key)=(ws-diagnostic-123, primary_model) already exists."
            )

    ctx = ToolContext(user=MagicMock(), organization=MagicMock(), workspace=MagicMock())
    with patch(
        "tfc.middleware.workspace_context.workspace_context", return_value=nullcontext()
    ):
        result = _FailingTool().run({}, ctx)

    assert result.is_error is True
    assert result.error_code == "INTERNAL_ERROR"
    assert "INTERNAL_ERROR" in result.content
    for forbidden in (
        "duplicate key",
        "unique constraint",
        "DETAIL",
        "ws-diagnostic-123",
    ):
        assert forbidden not in result.content


def test_base_tool_run_preserves_clean_permission_and_validation_errors():
    from django.core.exceptions import PermissionDenied
    from pydantic import BaseModel

    from ai_tools.base import BaseTool, ToolContext

    class _EmptyInput(BaseModel):
        pass

    class _DeniedTool(BaseTool):
        name = "denied_native_tool"
        description = "Synthetic permission-denied tool."
        category = "test"
        input_model = _EmptyInput

        def execute(self, params, context):
            raise PermissionDenied("Workspace write access is required.")

    class _InvalidTool(BaseTool):
        name = "invalid_native_tool"
        description = "Synthetic validation-error tool."
        category = "test"
        input_model = _EmptyInput

        def execute(self, params, context):
            raise ValueError("key must not be empty")

    ctx = ToolContext(user=MagicMock(), organization=MagicMock(), workspace=MagicMock())
    with patch(
        "tfc.middleware.workspace_context.workspace_context", return_value=nullcontext()
    ):
        denied = _DeniedTool().run({}, ctx)
        invalid = _InvalidTool().run({}, ctx)

    assert denied.is_error is True
    assert denied.error_code == "PERMISSION_DENIED"
    assert "Workspace write access is required." in denied.content

    assert invalid.is_error is True
    assert invalid.error_code == "VALIDATION_ERROR"
    assert "key must not be empty" in invalid.content


def test_generated_tool_invoke_masks_unexpected_exception():
    from django.db import IntegrityError

    from ai_tools.base import ToolContext
    from ai_tools.generated import GeneratedAPITool

    fake_executor = MagicMock()
    fake_executor.execute_sync.side_effect = IntegrityError(
        'duplicate key value violates unique constraint "uniq_gen_diag"\n'
        "DETAIL: Key (org_id)=(org-secret-999) already exists."
    )
    generated_spec = SimpleNamespace(
        name="synthetic_generated_tool",
        description="Synthetic generated tool",
        group="datasets",
        parameters={},
        required=[],
        input_schema={"type": "object", "properties": {}},
    )
    tool = GeneratedAPITool(generated_spec, executor=fake_executor)
    ctx = ToolContext(user=MagicMock(), organization=MagicMock(), workspace=MagicMock())

    with patch("ai_tools.generated._ensure_urlconf_loaded_once"):
        result = tool._invoke({}, ctx)

    assert result.is_error is True
    assert result.error_code == "INTERNAL_ERROR"
    for forbidden in ("duplicate key", "uniq_gen_diag", "DETAIL", "org-secret-999"):
        assert forbidden not in result.content


@pytest.mark.asyncio
async def test_consumer_run_agent_masks_unhandled_turn_exception():
    from unittest.mock import AsyncMock

    from ee.falcon_ai.consumers import FalconAIConsumer

    consumer = FalconAIConsumer()
    consumer.user = SimpleNamespace(id="user-1", email="test@example.com")
    consumer.organization = SimpleNamespace(id="org-1")
    consumer.organization_id = "org-1"
    consumer.workspace = SimpleNamespace(id="ws-1")
    consumer.workspace_id = "ws-1"
    consumer.channel_layer = None
    consumer.send_json = AsyncMock()
    consumer.close = AsyncMock()

    diagnostic_marker = "FATAL_DB_HOST_10_99_88_77_DIAGNOSTIC"

    with (
        patch(
            "ee.falcon_ai.consumers.database_sync_to_async",
            side_effect=lambda fn: AsyncMock(return_value=None),
        ),
        patch(
            "ee.falcon_ai.consumers.ToolContext",
            side_effect=RuntimeError(diagnostic_marker),
        ),
        patch("ee.falcon_ai.consumers.StreamBuffer") as mock_buffers,
        patch(
            "ee.falcon_ai.consumers.check_usage",
            return_value=SimpleNamespace(allowed=True, reason=""),
        ),
    ):
        mock_buffers.return_value.is_stop_requested.return_value = False
        mock_buffers.return_value.append_event.return_value = 1
        mock_buffers.return_value.set_status = MagicMock()
        await consumer._run_agent("00000000-0000-0000-0000-000000000001", "hello", "")

    error_frames = [
        call.args[0]
        for call in consumer.send_json.await_args_list
        if call.args and call.args[0].get("type") == "error"
    ]
    assert error_frames, "expected an error websocket frame"
    assert diagnostic_marker not in error_frames[-1]["data"]["error"]
    assert "internal error" in error_frames[-1]["data"]["error"].lower()


def test_non_database_tool_error_is_masked_like_a_database_tool_error():
    """Non-DB tool failures return the same sanitized ToolResult as DB tools."""
    from django.core.exceptions import ValidationError
    from django.db import OperationalError

    from ee.falcon_ai import agent as agent_mod

    agent = _make_agent()
    raw = 'Traceback (most recent call last):\n  File "/srv/futureagi/secret.py"'

    class _BoomDocsTool:
        name = "search_docs"
        uses_database = False

        def __init__(self, exc):
            self._exc = exc

        def run(self, params, context):
            raise self._exc

    mock_logger = MagicMock()
    with (
        patch.object(agent_mod, "authenticated_tool_scope", return_value=nullcontext()),
        patch.object(agent_mod, "logger", mock_logger),
    ):
        result = agent._run_non_db_tool(
            _BoomDocsTool(RuntimeError(raw)), {}, agent.tool_context
        )

    assert result.is_error is True
    assert result.error_code == "TOOL_EXECUTION_ERROR"
    assert "Traceback" not in result.content
    assert "/srv/futureagi/secret.py" not in result.content
    mock_logger.exception.assert_called_once()
    assert raw in mock_logger.exception.call_args.kwargs["error"]
    assert mock_logger.exception.call_args.kwargs["error_type"] == "RuntimeError"

    # DatabaseError and ValidationError map through the same sanitizer contract.
    with (
        patch.object(agent_mod, "authenticated_tool_scope", return_value=nullcontext()),
        patch.object(agent_mod, "logger", MagicMock()),
    ):
        db_res = agent._run_non_db_tool(
            _BoomDocsTool(OperationalError('relation "secret_tbl" missing')),
            {},
            agent.tool_context,
        )
        val_res = agent._run_non_db_tool(
            _BoomDocsTool(ValidationError("field 'limit' must be positive")),
            {},
            agent.tool_context,
        )

    assert db_res.is_error is True
    assert db_res.error_code == "DATABASE_ERROR"
    assert "secret_tbl" not in db_res.content
    assert val_res.is_error is True
    assert val_res.error_code == "VALIDATION_ERROR"
    assert "limit" in val_res.content
