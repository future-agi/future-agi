"""Tests for project-scoped trace details enrichment on call executions."""

from unittest.mock import MagicMock, patch

import pytest

from simulate.views.run_test import add_trace_details_to_call_executions


def test_add_trace_details_passes_project_id_to_lookup_and_trace_query():
    project_id = "11111111-1111-4111-8111-111111111111"
    call_exec = {"id": "exec-1"}
    span_rows = {
        "exec-1": [
            {
                "id": "span-1",
                "trace_id": "trace-1",
                "eval_attributes": '{"fi.simulator.call_execution_id": "exec-1"}',
            }
        ]
    }
    trace_qs = MagicMock()
    trace_qs.values_list.return_value = [("trace-1", "session-1")]

    with (
        patch(
            "simulate.views.run_test.spans_by_eval_attribute_call_execution_ids",
            return_value=span_rows,
        ) as lookup_mock,
        patch(
            "simulate.views.run_test.Trace.objects.filter",
            return_value=trace_qs,
        ) as trace_filter_mock,
    ):
        result = add_trace_details_to_call_executions([call_exec], project_id)

    lookup_mock.assert_called_once_with(project_id, ["exec-1"])
    trace_filter_mock.assert_called_once_with(
        id__in={"trace-1"},
        project_id=project_id,
        session__isnull=False,
    )
    assert result[0]["trace_details"] == {
        "trace_id": "trace-1",
        "parent_span_id": "span-1",
        "attributes": {"fi.simulator.call_execution_id": "exec-1"},
        "simulated_sessions": ["session-1"],
    }


@pytest.mark.parametrize("missing", [None, "", "  "])
def test_add_trace_details_requires_project_id(missing):
    with (
        patch(
            "simulate.views.run_test.spans_by_eval_attribute_call_execution_ids"
        ) as lookup_mock,
        pytest.raises(ValueError, match="project_id is required"),
    ):
        add_trace_details_to_call_executions([{"id": "exec-1"}], missing)

    lookup_mock.assert_not_called()
