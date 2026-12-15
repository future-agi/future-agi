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
