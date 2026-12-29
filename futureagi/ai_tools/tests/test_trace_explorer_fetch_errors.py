"""Span fetch failures name the error type in logs and omit its text from results."""

from dataclasses import asdict
from unittest.mock import patch

import structlog
from structlog.testing import capture_logs

from ai_tools.base import ToolContext, ToolResult
from ai_tools.tools.web import trace_explorer as explorer
from tfc.middleware import workspace_context
from tracer.models.project import Project

MARKER = "explorer-marker-7d1c"


def _execute(root, data, action, query, expected_event):
    eval_id = "span-fetch-errors"
    explorer.load_context_data(eval_id, root, data)
    try:
        params = explorer.TraceExploreInput(
            eval_id=eval_id, root=root, action=action, query=query
        )
        context = ToolContext(user=None, organization=None, workspace=None)
        with (
            patch.object(explorer, "logger", structlog.get_logger(__name__)),
            capture_logs() as logs,
        ):
            result = explorer.TraceExplorerTool().execute(params, context)
    finally:
        explorer.clear_context_data(eval_id)

    assert MARKER not in repr(asdict(result))
    assert MARKER not in repr(logs)
    assert query not in repr(logs)
    assert {
        "event": expected_event,
        "error_type": "RuntimeError",
        "log_level": "warning",
    } in logs
    return result


def test_span_detail_fetch_failure_returns_a_fixed_error():
    with (
        patch.object(
            workspace_context, "get_current_organization", return_value=object()
        ),
        patch.object(explorer, "_fetch_full_span", side_effect=RuntimeError(MARKER)),
    ):
        result = _execute(
            "session", {}, "span_detail", "span-17", "explorer_span_detail_unavailable"
        )

    assert result == ToolResult.error("Failed to fetch span detail.")


def test_span_detail_project_lookup_failure_returns_a_fixed_error():
    # A lookup that fails is not a span that is not there: the span detail
    # answers unavailable, not "not found".
    org = object()
    span_id = "span-19"
    with (
        patch.object(workspace_context, "get_current_organization", return_value=org),
        patch.object(
            Project.objects, "filter", side_effect=RuntimeError(MARKER)
        ) as lookup,
    ):
        result = _execute(
            "session", {}, "span_detail", span_id, "explorer_full_span_unavailable"
        )

    lookup.assert_called_once_with(organization=org)
    assert result == ToolResult.error("Failed to fetch span detail.")


def test_span_detail_of_a_span_that_is_not_there_returns_not_found():
    eval_id = "span-not-there"
    span_id = "span-29"
    explorer.load_context_data(eval_id, "session", {})
    try:
        params = explorer.TraceExploreInput(
            eval_id=eval_id, root="session", action="span_detail", query=span_id
        )
        context = ToolContext(user=None, organization=None, workspace=None)
        with (
            patch.object(
                workspace_context, "get_current_organization", return_value=object()
            ),
            patch.object(explorer, "_fetch_full_span", return_value=None) as fetch,
        ):
            result = explorer.TraceExplorerTool().execute(params, context)
    finally:
        explorer.clear_context_data(eval_id)

    fetch.assert_called_once_with(span_id, raise_unavailable=True)
    assert result == ToolResult.error(f"Span '{span_id}' not found")


def test_full_span_fetch_failure_serves_the_loaded_summary():
    span = {"id": "span-23", "name": "Loaded summary"}
    with patch.object(explorer, "_fetch_full_span", side_effect=RuntimeError(MARKER)):
        result = _execute(
            "trace",
            {"spans": [span]},
            "span_detail",
            span["id"],
            "explorer_span_summary_used",
        )

    assert not result.is_error
    assert span["name"] in result.content
    assert result.data == {"span_id": span["id"]}


def test_list_trace_spans_fetch_failure_returns_a_fixed_error():
    with (
        patch.object(
            workspace_context, "get_current_organization", return_value=object()
        ),
        patch.object(Project.objects, "filter", side_effect=RuntimeError(MARKER)),
    ):
        result = _execute(
            "session",
            {},
            "list_trace_spans",
            "trace-29",
            "explorer_trace_spans_unavailable",
        )

    assert result == ToolResult.error("Failed to fetch spans for this trace.")
