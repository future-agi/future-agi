"""Session ``list_trace_spans`` reports trace-wide totals, not display-capped ones.

The tool shows at most ``limit * 10`` spans. The span and error counts it gives
the judge must still cover the whole trace, and a capped reply must say how
many spans it left out. Runs on the real database; the span store is a stub.
"""

import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from ai_tools.tests.fixtures import make_project
from ai_tools.tools.web.trace_explorer import (
    TraceExploreInput,
    TraceExplorerTool,
    clear_context_data,
    load_context_data,
)
from model_hub.tests.test_eval_playground_call_recording_gate import (
    evidence_execute_for,
)
from tracer.services import simulation_recordings
from tracer.services.clickhouse.v2.span_reader import CHSpan

SPAN_TOTAL = 51


def _spans(project_id):
    """51 root spans in start-time order; only the last one is an error."""
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    return [
        CHSpan(
            id=f"span-{i:02d}",
            project_id=project_id,
            trace_id="trace-1",
            parent_span_id="",
            name=f"step-{i:02d}",
            observation_type="llm",
            operation_name="chat",
            start_time=now,
            end_time=now,
            latency_ms=1,
            model="test-model",
            provider="openai",
            prompt_tokens=1,
            completion_tokens=0,
            total_tokens=1,
            cost=0.0,
            status="ERROR" if i == SPAN_TOTAL - 1 else "OK",
            status_message="boom" if i == SPAN_TOTAL - 1 else "",
            org_id=None,
            project_version_id=None,
            end_user_id=None,
            trace_session_id=None,
            prompt_version_id=None,
            prompt_label_id=None,
            custom_eval_config_id=None,
            input="",
            output="",
            tags="[]",
            span_events="[]",
            metadata="{}",
            resource_attrs="{}",
            attributes_extra="{}",
        )
        for i in range(SPAN_TOTAL)
    ]


@pytest.fixture
def session_trace(tool_context, monkeypatch):
    project = make_project(tool_context)
    reader = MagicMock()
    spans = _spans(str(project.id))
    reader.newest_trace_project.return_value = str(project.id)
    reader.list_by_trace.side_effect = lambda *_args, limit, **_kwargs: spans[:limit]
    reader.scalar_metrics_by_trace_ids.return_value = spans
    cm = MagicMock()
    cm.__enter__.return_value = reader
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: cm)
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({"trace-1": [({}, {}, {})]}),
    )
    eval_id = str(uuid.uuid4())
    load_context_data(eval_id, "session", {"traces": [{"id": "trace-1"}]})
    yield eval_id, reader, project
    clear_context_data(eval_id)


def _list_spans(eval_id, tool_context, **extra):
    params = TraceExploreInput(
        eval_id=eval_id,
        root="session",
        action="list_trace_spans",
        query="trace-1",
        **extra,
    )
    return TraceExplorerTool().execute(params, tool_context)


def test_default_limit_reports_whole_trace_counts_and_omitted_error(
    tool_context, session_trace
):
    eval_id, reader, project = session_trace

    result = _list_spans(eval_id, tool_context)  # default limit (5 -> 50 shown)

    assert not result.is_error, result.content
    heading = result.content.splitlines()[0]
    assert "(51 spans, 1 errors in the whole trace)" in heading
    assert "Showing the first 50 spans; 1 omitted." in result.content
    assert "1 of the errors are in omitted spans (ids: `span-50`)" in result.content
    assert "`span-50`" in result.content
    assert "id=`span-50`" not in result.content  # not rendered, only named
    assert result.data == {
        "span_count": 51,
        "error_count": 1,
        "displayed_count": 50,
        "omitted_count": 1,
        "trace_id": "trace-1",
    }
    # Only the spans shown are read with their content; the totals come from a
    # read of the whole trace without it.
    reader.list_by_trace.assert_called_once_with(
        "trace-1", project_id=str(project.id), limit=50
    )
    reader.scalar_metrics_by_trace_ids.assert_called_once_with(
        ["trace-1"], project_id=str(project.id)
    )


def test_totals_count_a_twice_stored_span_once(tool_context, session_trace):
    """The read behind the totals gives one row per stored row, and a span
    stored under two sort keys has two. It is still one span."""
    eval_id, reader, project = session_trace
    reader.scalar_metrics_by_trace_ids.return_value = [
        span for span in _spans(str(project.id)) for _ in range(2)
    ]

    result = _list_spans(eval_id, tool_context)

    assert not result.is_error, result.content
    assert result.data["span_count"] == 51
    assert result.data["error_count"] == 1
    assert result.data["displayed_count"] == 50
    assert result.data["omitted_count"] == 1


def test_a_trace_two_projects_hold_is_listed_from_the_sessions_project(
    tool_context, session_trace
):
    eval_id, reader, project = session_trace
    session_project = make_project(tool_context, name="Session Project")
    held = {str(project.id), str(session_project.id)}
    copies = {pid: _spans(pid)[:2] for pid in held}
    reader.newest_trace_project.side_effect = lambda _trace_id, project_ids: next(
        (pid for pid in (str(project.id), *held) if pid in project_ids), None
    )
    reader.list_by_trace.side_effect = lambda *_args, project_id, **_kwargs: copies[
        project_id
    ]

    # The context names no project: the newest copy, as the trace page opens.
    unnamed = _list_spans(eval_id, tool_context)
    assert not unnamed.is_error, unnamed.content
    assert unnamed.data["span_count"] == 2
    assert reader.list_by_trace.call_args.kwargs["project_id"] == str(project.id)

    load_context_data(
        eval_id,
        "session",
        {"project_id": str(session_project.id), "traces": [{"id": "trace-1"}]},
    )
    named = _list_spans(eval_id, tool_context)
    assert not named.is_error, named.content
    assert named.data["span_count"] == 2
    assert reader.list_by_trace.call_args.kwargs["project_id"] == str(
        session_project.id
    )
    # Two spans, all shown: no second read for the totals.
    reader.scalar_metrics_by_trace_ids.assert_not_called()


def test_larger_limit_agrees_on_trace_counts_and_omits_nothing(
    tool_context, session_trace
):
    eval_id, _reader, _project = session_trace

    capped = _list_spans(eval_id, tool_context, limit=5)
    full = _list_spans(eval_id, tool_context, limit=6)

    assert not capped.is_error, capped.content
    assert not full.is_error, full.content
    for result in (capped, full):
        assert (
            "(51 spans, 1 errors in the whole trace)" in result.content.splitlines()[0]
        )
        assert result.data["span_count"] == 51
        assert result.data["error_count"] == 1
    assert capped.data["omitted_count"] == 1
    assert full.data["omitted_count"] == 0
    assert full.data["displayed_count"] == 51
    assert "omitted" not in full.content
    assert "id=`span-50`" in full.content
    assert "[ERR]" in full.content
